import json
import logging
import re
import time
from abc import ABC, abstractmethod
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Any

from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    BadRequestError,
    NotFoundError,
    OpenAI,
    RateLimitError,
)
from pydantic import ValidationError

from app.core.config import provider_for, settings
from app.schemas.ai import AIModelProfileRead, AnswerEvaluation, GeneratedQuestion

logger = logging.getLogger("app.ai")

# Output ceilings. Gateways that meter credits (OpenRouter) reserve the model's full
# output window when max_tokens is omitted, so an unbounded request fails on a small
# balance even though the actual reply is a few sentences. Reasoning models spend part
# of this budget thinking before they answer (~200-300 tokens per turn at low effort on
# the free Nemotron models), so the ceilings leave room for that on top of the reply.
MAX_REPLY_TOKENS = 1200  # spoken interview turn: 2-4 sentences + reasoning
MAX_JSON_TOKENS = 3000   # evaluation / generated question set + reasoning

# Fail fast so a stalled free model hands over to the next profile instead of hanging
# the live interview for the SDK's 10-minute default.
REQUEST_TIMEOUT_SECONDS = 60
# The end-of-interview evaluation reasons over the whole transcript and regularly needs
# ~60s. At the conversational timeout it was cut off and retried, doubling the wait.
EVAL_TIMEOUT_SECONDS = 150
# Groq and Gemini finish the same evaluation in ~6-9s. Under free-tier load a Gemini model
# can hang instead (seen: two in a row each running out a 45s cap, a 124s report), so the
# next model gets its turn much sooner.
FAST_EVAL_TIMEOUT_SECONDS = 25
# Scoring wants the same answer for the same transcript, not variety.
EVAL_TEMPERATURE = 0.0
FAST_TURN_TIMEOUT_SECONDS = 15

# Put in front of the candidate's words when they shared something this turn but no model
# could look at it (vision models overloaded or timing out). Without it the text-only model
# sees no image and tells the candidate they "forgot to share", which is false.
IMAGE_UNSEEN_NOTE = (
    "[The candidate shared their screen with you this turn, but a technical problem kept you from "
    "seeing it. Do not suggest they forgot to share or that nothing was shared. In one short "
    "sentence say you couldn't see their screen just now, then ask them to read out or describe "
    "the relevant part, or to keep it shared and ask again in a moment.]"
)


def with_unseen_image_note(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy of the messages with IMAGE_UNSEEN_NOTE before the candidate's last words."""
    if not messages or messages[-1].get("role") != "user":
        return list(messages)
    last = messages[-1]
    return [*messages[:-1], {**last, "content": f"{IMAGE_UNSEEN_NOTE}\n{last['content']}"}]


IMAGE_CAPTION_SCREEN = (
    "[Attached: a screenshot of the candidate's shared screen, taken as they finished speaking. "
    "This reply is spoken aloud: at most 3 short sentences - name the single most important issue "
    "you see, then ask one question. Do not walk through every problem at once.]"
)


def openrouter_reasoning(effort: str) -> dict[str, Any]:
    """OpenRouter's reasoning control, kept out of the reply text. Models without reasoning ignore it."""
    return {"reasoning": {"effort": effort, "exclude": True}}


def groq_reasoning(effort: str, model: str) -> dict[str, Any] | None:
    """Groq's reasoning controls differ per model family and reject options they don't know."""
    quick = effort in ("none", "minimal")
    if "gpt-oss" in model:
        # gpt-oss always thinks a little; "low" is its floor. Keep the thinking out of the reply.
        return {"reasoning_effort": "low" if quick else effort, "include_reasoning": False}
    if "qwen" in model:
        return {"reasoning_effort": "none" if quick else "default", "reasoning_format": "hidden"}
    return None


def gemini_reasoning(effort: str) -> dict[str, Any]:
    # Current Gemini models can't switch thinking off, and gemini-flash-latest also rejects
    # "minimal" with a 400 (measured Dec 2026). "low" is the fastest level every one accepts.
    return {"reasoning_effort": "low" if effort in ("none", "minimal") else effort}


# Audio container by magic bytes. Chrome/Firefox record WebM, Safari MP4; Whisper endpoints
# pick the decoder from the file name, so a Safari clip labelled .webm fails to decode.
_AUDIO_SIGNATURES: tuple[tuple[int, bytes, str], ...] = (
    (0, b"\x1a\x45\xdf\xa3", "turn.webm"),
    (4, b"ftyp", "turn.mp4"),
    (0, b"OggS", "turn.ogg"),
    (0, b"RIFF", "turn.wav"),
    (0, b"ID3", "turn.mp3"),
)


def audio_filename(audio_bytes: bytes) -> str:
    for offset, signature, name in _AUDIO_SIGNATURES:
        if audio_bytes[offset : offset + len(signature)] == signature:
            return name
    return "turn.webm"


class EmptyCompletionError(RuntimeError):
    """The model returned no usable content (e.g. a reasoning model spent the whole budget thinking)."""


class AIUnavailableError(RuntimeError):
    """Every configured provider failed and offline mock answers are disabled (production)."""

    def __init__(self, message: str = "The AI interviewer is temporarily unavailable. Please try again in a minute."):
        super().__init__(message)


_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)


def completion_text(response: Any, model: str) -> str:
    """The reply text, or EmptyCompletionError so the caller falls through to the next model.

    OpenRouter sometimes answers HTTP 200 with no `choices` at all and the upstream
    provider's failure in an `error` field - that must not crash the turn.
    """
    choices = getattr(response, "choices", None)
    if not choices:
        error = (getattr(response, "model_extra", None) or {}).get("error")
        raise EmptyCompletionError(f"{model} returned no choices: {error}")
    content = choices[0].message.content
    # Some reasoning models put their thinking inline despite being asked to hide it.
    content = _THINK_BLOCK.sub("", content or "")
    if not content.strip():
        raise EmptyCompletionError(f"{model} returned an empty reply")
    return content.strip()


def parse_json_content(content: str) -> dict[str, Any] | list[Any]:
    """Parse a model's JSON reply, tolerating the wrappers models without strict JSON mode add.

    Free models often ignore response_format and wrap the object in a ```json fence or a
    sentence of preamble; the payload itself is still usable.
    """
    text = content.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = min((i for i in (text.find("{"), text.find("[")) if i != -1), default=-1)
        end = max(text.rfind("}"), text.rfind("]"))
        if start == -1 or end <= start:
            raise
        return json.loads(text[start : end + 1])


class BaseLLMProvider(ABC):
    @abstractmethod
    def complete_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any] | list[Any]:
        raise NotImplementedError

    @abstractmethod
    def converse(
        self, messages: list[dict[str, Any]], image_data_url: str | None, image_caption: str | None = None
    ) -> str:
        raise NotImplementedError

    @abstractmethod
    def speak(self, text: str) -> bytes:
        raise NotImplementedError


class OpenAIProvider(BaseLLMProvider):
    # Models that rejected an image in this process. Remembered so later turns skip the
    # snapshot up front instead of spending a second request (against a 50/day free quota)
    # on the text-only retry every time.
    _text_only_models: set[str] = set()

    def __init__(self, api_key: str, model: str, base_url: str | None = None, vision_model: str | None = None):
        # OpenRouter asks callers to identify the app; it is optional and harmless elsewhere.
        headers = (
            {"HTTP-Referer": settings.FRONTEND_BASE_URL, "X-Title": settings.PROJECT_NAME}
            if base_url and "openrouter.ai" in base_url
            else None
        )
        self.client = OpenAI(
            api_key=api_key,
            base_url=base_url or None,
            default_headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
            max_retries=1,
        )
        self.model = model
        # Comma-separated fallback list: free vision models are often rate-limited, so the
        # next one is tried before giving up on the picture. "" means no vision model at all.
        raw_vision = settings.OPENAI_VISION_MODEL if vision_model is None else vision_model
        self.vision_models = [m.strip() for m in raw_vision.split(",") if m.strip()]
        self.provider_name = provider_for(base_url)
        self.supports_audio = self.provider_name in ("openai", "groq")
        self.supports_speech = self.provider_name == "openai"
        self.is_openrouter = self.provider_name == "openrouter"
        self.eval_timeout = (
            FAST_EVAL_TIMEOUT_SECONDS if self.provider_name in ("groq", "gemini") else EVAL_TIMEOUT_SECONDS
        )

    @property
    def vision_model(self) -> str | None:
        return self.vision_models[0] if self.vision_models else None

    def _reasoning(self, effort: str, model: str | None = None) -> dict[str, Any] | None:
        if self.provider_name == "openrouter":
            return openrouter_reasoning(effort)
        if self.provider_name == "groq":
            return groq_reasoning(effort, model or self.model)
        if self.provider_name == "gemini":
            return gemini_reasoning(effort)
        return None

    def complete_json(
        self, system_prompt: str, user_prompt: str, temperature: float = 0.2
    ) -> dict[str, Any] | list[Any]:
        response = self.client.with_options(timeout=self.eval_timeout, max_retries=0).chat.completions.create(
            model=self.model,
            temperature=temperature,
            max_tokens=MAX_JSON_TOKENS,
            response_format={"type": "json_object"},
            extra_body=self._reasoning(settings.AI_REASONING_EVAL),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        return parse_json_content(completion_text(response, self.model))

    def analyze_images_json(self, system_prompt: str, user_prompt: str, images: list[str]) -> dict[str, Any]:
        """One request over several images (e.g. webcam snapshots), answered as JSON.

        Walks the vision models in order. No response_format: several free vision models
        reject it, and parse_json_content copes with the looser output.
        """
        content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        content += [{"type": "image_url", "image_url": {"url": image}} for image in images]
        last_error: Exception | None = None
        for model in self.vision_models:
            if model in self._text_only_models:
                continue
            try:
                response = self.client.with_options(timeout=self.eval_timeout, max_retries=0).chat.completions.create(
                    model=model,
                    temperature=0.2,
                    max_tokens=MAX_JSON_TOKENS,
                    extra_body=self._reasoning(settings.AI_REASONING_VISION, model),
                    messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": content}],
                )
                result = parse_json_content(completion_text(response, model))
                if isinstance(result, dict):
                    return result
                raise ValueError(f"{model} returned {type(result).__name__}, expected an object")
            except (BadRequestError, NotFoundError) as exc:
                self._text_only_models.add(model)
                last_error = exc
            except (APIError, APITimeoutError, APIConnectionError, EmptyCompletionError, ValueError) as exc:
                last_error = exc
            logger.warning("Vision model %s failed image analysis: %s", model, last_error)
        raise EmptyCompletionError("No vision model could analyze the images") from last_error

    def transcribe(self, audio_bytes: bytes, filename: str, language: str | None = None) -> str:
        # Without the hint Whisper guesses the language per utterance and often mis-detects
        # short Arabic answers as English, returning transliterated nonsense.
        extra = {"language": language} if language else {}
        model = settings.GROQ_TRANSCRIPTION_MODEL if self.provider_name == "groq" else "whisper-1"
        result = self.client.audio.transcriptions.create(model=model, file=(filename, audio_bytes), **extra)
        return result.text

    def converse(
        self, messages: list[dict[str, Any]], image_data_url: str | None, image_caption: str | None = None
    ) -> str:
        if image_data_url and messages and messages[-1]["role"] == "user":
            reply = self._converse_with_image(messages, image_data_url, image_caption)
            if reply is not None:
                return reply
            # No vision model could take the picture. Losing it is far better than losing
            # the turn, so answer from the words alone, telling the candidate it wasn't seen.
            logger.warning("No vision model available for this turn; answering text-only")
            messages = with_unseen_image_note(messages)
        return self._complete_reply(self.model, list(messages), settings.AI_REASONING_CHAT)

    def _converse_with_image(
        self, messages: list[dict[str, Any]], image_data_url: str, image_caption: str | None
    ) -> str | None:
        text = messages[-1]["content"]
        if image_caption:
            text = f"{image_caption}\n{text}"
        with_image = [
            *messages[:-1],
            {
                "role": "user",
                "content": [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": image_data_url}}],
            },
        ]
        for model in self.vision_models:
            if model in self._text_only_models:
                continue
            try:
                return self._complete_reply(model, with_image, settings.AI_REASONING_VISION)
            except (BadRequestError, NotFoundError) as exc:
                # Text-only model: remember it so later turns don't pay for the rejection
                # again (the free quota is 50 requests a day).
                self._text_only_models.add(model)
                logger.warning("Model %s rejected the image input: %s", model, exc)
            except (APIError, APITimeoutError, APIConnectionError, EmptyCompletionError) as exc:
                logger.warning("Vision model %s failed this turn: %s", model, exc)
        return None

    def _complete_reply(self, model: str, messages: list[dict[str, Any]], effort: str) -> str:
        client = self.client
        if self.provider_name in ("groq", "gemini"):
            # These answer a spoken turn in 1-3s; one that stalls (flash-lite once took 58s on
            # a screenshot) hands over to the next model instead of freezing the call.
            client = client.with_options(timeout=FAST_TURN_TIMEOUT_SECONDS, max_retries=0)
        response = client.chat.completions.create(
            model=model,
            temperature=0.6,
            max_tokens=MAX_REPLY_TOKENS,
            extra_body=self._reasoning(effort, model),
            messages=messages,
        )
        return completion_text(response, model)

    def speak(self, text: str) -> bytes:
        response = self.client.audio.speech.create(
            model=settings.OPENAI_TTS_MODEL,
            voice=settings.OPENAI_TTS_VOICE,
            input=text,
        )
        return response.read()


class MockLLMProvider(BaseLLMProvider):
    """Deterministic offline provider used when OPENAI_API_KEY is not configured.

    Lets the interview flow run end-to-end (question generation, scoring) in local
    / demo environments without requiring API credentials.
    """

    _TECH_MARKERS = frozenset(
        {
            "because", "example", "trade-off", "tradeoff", "trade", "test", "testing", "design", "data",
            "performance", "scale", "scaling", "security", "api", "database", "cache", "caching", "error",
            "complexity", "algorithm", "architecture", "deploy", "monitor", "index", "queue", "async",
            "latency", "throughput", "validate", "measure", "requirement", "edge", "failure", "retry",
        }
    )

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any] | list[Any]:
        if "questions" in system_prompt.lower() or "generate" in system_prompt.lower():
            count = 5
            for line in user_prompt.splitlines():
                if line.lower().startswith("count:"):
                    count = int(line.split(":", 1)[1].strip() or count)
            return {
                "questions": [
                    {
                        "prompt": f"Describe how you would approach challenge #{i + 1} for this role, "
                        "covering trade-offs and how you would validate your solution.",
                        "expected_topics": ["problem solving", "trade-offs", "validation"],
                        "time_limit_seconds": 180,
                    }
                    for i in range(count)
                ]
            }

        return self._evaluate_from_content(user_prompt)

    def _evaluate_from_content(self, user_prompt: str) -> dict[str, Any]:
        """Score the actual answer text so demo-mode results track answer quality.

        Deterministic: the same answer always gets the same score, and longer,
        more substantive, more technical answers score higher.
        """
        answer = self._extract_answer_text(user_prompt)
        words = re.findall(r"[\w'-]+", answer.lower())
        word_count = len(words)

        if word_count == 0:
            return {
                "score": 0,
                "correctness": 0,
                "depth": 0,
                "clarity": 0,
                "terminology": 0,
                "feedback": "No substantive answer was provided.",
                "strengths": [],
                "improvements": ["Provide an actual answer to the question"],
            }

        unique_ratio = len(set(words)) / word_count
        marker_hits = len(self._TECH_MARKERS & set(words))
        sentences = max(1, len(re.findall(r"[.!?]+", answer)))

        depth = min(95, 15 + min(50, word_count // 3) + marker_hits * 4)
        terminology = min(95, 20 + marker_hits * 9)
        clarity = min(95, 30 + int(unique_ratio * 40) + min(20, sentences * 4))
        correctness = min(95, round(0.5 * depth + 0.5 * terminology) + 10)
        score = round(0.35 * correctness + 0.25 * depth + 0.2 * clarity + 0.2 * terminology)

        return {
            "score": score,
            "correctness": correctness,
            "depth": depth,
            "clarity": clarity,
            "terminology": terminology,
            "feedback": (
                "Offline demo evaluation (no AI provider available): scored from answer length, structure and "
                "technical vocabulary. Configure an OpenRouter or OpenAI API key for a real assessment."
            ),
            "strengths": (["Uses relevant technical vocabulary"] if marker_hits >= 3 else [])
            + (["Substantive, detailed answer"] if word_count >= 80 else []),
            "improvements": (["Go deeper - the answer is quite short"] if word_count < 40 else [])
            + (["Use more precise technical terminology"] if marker_hits < 3 else []),
        }

    @staticmethod
    def _extract_answer_text(user_prompt: str) -> str:
        """Pull only the candidate's own words out of the evaluation prompt."""
        answer_match = re.search(r"Candidate answer:\s*(.*)", user_prompt, re.DOTALL)
        if answer_match:
            return answer_match.group(1).strip()

        transcript_match = re.search(r"Transcript:\s*(.*)", user_prompt, re.DOTALL)
        if transcript_match:
            candidate_lines = [
                line.split(":", 1)[1].strip()
                for line in transcript_match.group(1).splitlines()
                if line.strip().lower().startswith("candidate:")
            ]
            return " ".join(candidate_lines)

        return user_prompt.strip()

    # Canned demo dialogue. This provider cannot understand an answer, so it must not
    # pretend to: it says so out loud rather than silently marching through questions.
    _DEMO_SCRIPT = {
        "Arabic": (
            "[وضع تجريبي - لا يوجد مزوّد ذكاء اصطناعي فعّال (مفتاح مفقود أو رصيد منتهٍ)، "
            "لذلك هذا الردّ آلي ولا يفهم إجابتك]",
            "مرحبًا بك، شكرًا لانضمامك! لنبدأ: حدّثني عن خلفيتك المهنية وما الذي جذبك إلى هذا الدور؟",
            "سؤال رقم {n}: اشرح لي تحديًا تقنيًا واجهته، وكيف قايضت بين الحلول المتاحة؟",
        ),
        "English": (
            "[Demo mode - no working AI provider (missing key or exhausted credits), "
            "so this reply is canned and cannot understand your answer]",
            "Hi, thanks for joining! To start, could you walk me through your background and what drew you to this role?",
            "Question #{n}: describe a technical challenge you faced and the trade-offs you weighed.",
        ),
    }

    @staticmethod
    def _demo_language(messages: list[dict[str, Any]]) -> str:
        system = next((str(m.get("content", "")) for m in messages if m.get("role") == "system"), "")
        return "Arabic" if "in Arabic" in system else "English"

    def converse(
        self, messages: list[dict[str, Any]], image_data_url: str | None, image_caption: str | None = None
    ) -> str:
        turn_count = sum(1 for m in messages if m["role"] == "assistant")
        banner, opening, follow_up = self._DEMO_SCRIPT[self._demo_language(messages)]
        if turn_count == 0:
            return f"{banner} {opening}"
        return f"{banner} {follow_up.format(n=turn_count + 1)}"

    def speak(self, text: str) -> bytes:
        return b""


class AIService:
    """Provider-neutral AI interface for question generation and answer evaluation."""

    def __init__(self, provider: BaseLLMProvider | None = None, preferred_profile_id: str | None = None):
        self.provider = provider
        self.preferred_profile_id = preferred_profile_id

        if provider is None and not self._available_profiles() and settings.mock_fallback_enabled:
            logger.warning("No AI provider key is configured; using MockLLMProvider")
            self.provider = MockLLMProvider()

    @staticmethod
    def list_model_profiles() -> list[AIModelProfileRead]:
        profiles = []
        for profile in settings.ai_model_profiles:
            profiles.append(
                AIModelProfileRead(
                    id=str(profile["id"]),
                    label=str(profile["label"]),
                    model=str(profile["model"]),
                    is_available=bool(profile.get("api_key")),
                )
            )
        if not profiles and settings.mock_fallback_enabled:
            profiles.append(AIModelProfileRead(id="mock", label="Mock local AI", model="mock", is_available=True))
        return profiles

    @staticmethod
    def _provider_of(profile: dict[str, str | None]) -> str:
        return str(profile.get("provider") or provider_for(profile.get("base_url")))

    def _available_profiles(self) -> list[dict[str, str | None]]:
        return [profile for profile in settings.ai_model_profiles if profile.get("api_key")]

    def _ordered_profiles(self, purpose: str = "chat") -> list[dict[str, str | None]]:
        """Configured profiles in the order to try them for this kind of call.

        The job's chosen profile always goes first; the rest follow the provider order set
        for the purpose ("chat" for spoken turns, "eval" for long JSON reports).
        """
        order_setting = settings.AI_EVAL_PROVIDER_ORDER if purpose == "eval" else settings.AI_CHAT_PROVIDER_ORDER
        order = [name.strip() for name in order_setting.split(",") if name.strip()]

        def rank(profile: dict[str, str | None]) -> int:
            name = self._provider_of(profile)
            return order.index(name) if name in order else len(order)

        profiles = sorted(self._available_profiles(), key=rank)  # stable: keeps each provider's model order
        if not self.preferred_profile_id:
            return profiles

        selected = [profile for profile in profiles if profile["id"] == self.preferred_profile_id]
        fallback = [profile for profile in profiles if profile["id"] != self.preferred_profile_id]
        # A preferred profile that no longer exists (key removed) must not leave nothing to try.
        return selected + (fallback if settings.AI_FALLBACK_ENABLED or not selected else [])

    @staticmethod
    def _build_provider(profile: dict[str, str | None]) -> "OpenAIProvider":
        return OpenAIProvider(
            api_key=str(profile["api_key"]),
            model=str(profile["model"]),
            base_url=profile.get("base_url"),
            vision_model=profile.get("vision_model"),
        )

    # Errors that hand a JSON request over to the next profile instead of failing it.
    _JSON_FALLBACK_ERRORS = (
        RateLimitError,
        APITimeoutError,
        APIConnectionError,
        APIError,
        EmptyCompletionError,
        json.JSONDecodeError,
        ValidationError,
    )

    def _try_json_chain(
        self,
        profiles: list[dict[str, str | None]],
        system_prompt: str,
        user_prompt: str,
        temperature: float | None = None,
        want_dict: bool = False,
    ) -> tuple[dict[str, Any] | list[Any] | None, Exception | None]:
        """First usable JSON answer from these profiles in order, or (None, last error)."""
        extra = {} if temperature is None else {"temperature": temperature}
        last_error: Exception | None = None
        for profile in profiles:
            try:
                provider = self._build_provider(profile)
                result = provider.complete_json(system_prompt, user_prompt, **extra)
                if want_dict and not isinstance(result, dict):
                    raise EmptyCompletionError(f"{profile['model']} returned {type(result).__name__}, expected an object")
                return result, None
            except self._JSON_FALLBACK_ERRORS as exc:
                last_error = exc
                logger.warning(
                    "AI profile failed; trying fallback if available. profile_id=%s model=%s error=%s",
                    profile["id"],
                    profile["model"],
                    exc,
                )
        return None, last_error

    def _complete_json_with_fallback(
        self, system_prompt: str, user_prompt: str, temperature: float | None = None
    ) -> dict[str, Any] | list[Any]:
        if self.provider is not None:
            return self.provider.complete_json(system_prompt, user_prompt)

        profiles = self._ordered_profiles("eval")
        result, last_error = self._try_json_chain(profiles, system_prompt, user_prompt, temperature)
        if result is not None:
            return result
        return self._json_unavailable(profiles, system_prompt, user_prompt, last_error)

    def evaluate_with_panel(self, system_prompt: str, user_prompt: str) -> list[dict[str, Any]]:
        """Independent JSON evaluations of the same prompt, preferred provider's first.

        Asks the first AI_EVAL_PANEL_SIZE providers in the eval order side by side, each
        through its own models. Once one answers, the others get
        AI_EVAL_PANEL_GRACE_SECONDS more; whatever is in by then is returned. Only if the
        whole panel fails do the remaining providers get a turn, one at a time.
        """
        if self.provider is not None:
            result = self.provider.complete_json(system_prompt, user_prompt)
            return [result] if isinstance(result, dict) else []

        profiles = self._ordered_profiles("eval")
        chains: dict[str, list[dict[str, str | None]]] = {}
        for profile in profiles:
            chains.setdefault(self._provider_of(profile), []).append(profile)
        groups = list(chains.values())
        size = max(1, settings.AI_EVAL_PANEL_SIZE)
        panel, rest = groups[:size], [profile for group in groups[size:] for profile in group]

        results: dict[int, dict[str, Any]] = {}
        last_error: Exception | None = None
        if len(panel) > 1:
            pool = ThreadPoolExecutor(max_workers=len(panel))
            futures: dict[Future, int] = {
                pool.submit(self._try_json_chain, chain, system_prompt, user_prompt, EVAL_TEMPERATURE, True): index
                for index, chain in enumerate(panel)
            }
            pending, deadline = set(futures), None
            try:
                while pending:
                    timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
                    done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                    if not done:
                        logger.warning("Evaluation panel: %d member(s) still running, scoring without them", len(pending))
                        break
                    for future in done:
                        result, error = future.result()
                        if result is None:
                            last_error = error
                            continue
                        results[futures[future]] = result
                        if deadline is None:
                            deadline = time.monotonic() + settings.AI_EVAL_PANEL_GRACE_SECONDS
            finally:
                # Never block on a hanging member; its thread ends at its own request timeout.
                pool.shutdown(wait=False, cancel_futures=True)
        else:
            rest = [profile for group in groups for profile in group]

        if results:
            return [results[index] for index in sorted(results)]

        result, error = self._try_json_chain(rest, system_prompt, user_prompt, EVAL_TEMPERATURE, True)
        if result is not None:
            return [result]
        result = self._json_unavailable(profiles, system_prompt, user_prompt, error or last_error)
        return [result] if isinstance(result, dict) else []

    def _json_unavailable(
        self,
        profiles: list[dict[str, str | None]],
        system_prompt: str,
        user_prompt: str,
        last_error: Exception | None,
    ) -> dict[str, Any] | list[Any]:
        # A configured provider can still be unavailable (expired key, exhausted quota).
        # Locally the app stays usable on canned answers; in production that would be a
        # fabricated result, so the caller gets an error instead.
        if settings.mock_fallback_enabled:
            if profiles:
                logger.warning("All AI profiles failed; using MockLLMProvider for this request")
            return MockLLMProvider().complete_json(system_prompt, user_prompt)
        raise AIUnavailableError() from last_error

    def has_transcription(self) -> bool:
        """Whether a server-side speech-to-text provider (Groq or OpenAI Whisper) is configured."""
        if self.provider is not None:
            return isinstance(self.provider, OpenAIProvider) and self.provider.supports_audio
        return bool(self._transcription_profiles())

    def _transcription_profiles(self) -> list[dict[str, str | None]]:
        # One attempt per account: all profiles of one provider share the same Whisper quota.
        seen: set[tuple[str, str | None]] = set()
        profiles = []
        for profile in self._ordered_profiles():
            if self._provider_of(profile) not in ("groq", "openai"):
                continue
            account = (str(profile.get("base_url")), profile.get("api_key"))
            if account not in seen:
                seen.add(account)
                profiles.append(profile)
        return profiles

    def transcribe_audio(self, audio_bytes: bytes, filename: str | None = None, language: str | None = None) -> str:
        filename = filename or audio_filename(audio_bytes)
        if self.provider is not None:
            if isinstance(self.provider, OpenAIProvider) and self.provider.supports_audio:
                try:
                    return self.provider.transcribe(audio_bytes, filename, language)
                except Exception as exc:
                    raise RuntimeError("Voice transcription failed") from exc
            raise RuntimeError("Voice transcription is unavailable for the configured AI provider")

        profiles = self._transcription_profiles()
        if not profiles:
            raise RuntimeError(
                "Voice transcription is unavailable - configure a Groq or OpenAI API key or type your answer manually"
            )

        last_error: Exception | None = None
        for profile in profiles:
            try:
                provider = self._build_provider(profile)
                return provider.transcribe(audio_bytes, filename, language)
            except (RateLimitError, APITimeoutError, APIConnectionError, APIError) as exc:
                last_error = exc
                logger.warning(
                    "AI profile failed transcription; trying fallback if available. profile_id=%s error=%s",
                    profile["id"],
                    exc,
                )

        raise RuntimeError("Voice transcription failed") from last_error

    def converse(
        self, messages: list[dict[str, Any]], image_data_url: str | None = None, image_caption: str | None = None
    ) -> str:
        if self.provider is not None:
            return self.provider.converse(messages, image_data_url, image_caption)

        profiles = self._ordered_profiles()
        vision = None
        if image_data_url:
            # The screenshot goes to the first profile that can see (Groq can't); it walks its
            # vision models and, failing them, answers from the words. Later profiles answer
            # from the words only - retrying the same shared, rate-limited vision models per
            # profile would only add delay.
            vision = next((p for p in profiles if p.get("vision_model") != ""), None)
            if vision is not None:
                profiles = [vision, *(p for p in profiles if p is not vision)]

        last_error: Exception | None = None
        for index, profile in enumerate(profiles):
            try:
                provider = self._build_provider(profile)
                if image_data_url and (index > 0 or vision is None):
                    # This profile won't look at the picture, so the reply must not pretend
                    # nothing was shared.
                    return provider.converse(with_unseen_image_note(messages), None, None)
                return provider.converse(messages, image_data_url, image_caption)
            except (RateLimitError, APITimeoutError, APIConnectionError, APIError, EmptyCompletionError) as exc:
                last_error = exc
                logger.warning(
                    "AI profile failed conversation turn; trying fallback if available. profile_id=%s error=%s",
                    profile["id"],
                    exc,
                )

        if settings.mock_fallback_enabled:
            if profiles:
                logger.warning("All AI profiles failed; using MockLLMProvider for this conversation turn")
            return MockLLMProvider().converse(messages, image_data_url)
        raise AIUnavailableError() from last_error

    def analyze_images_json(self, system_prompt: str, user_prompt: str, images: list[str]) -> dict[str, Any] | None:
        """Vision analysis over several images, or None when no configured model can do it.

        Unlike the other calls there is no offline fallback: inventing observations about
        a person from pictures nobody looked at would be worse than reporting none.
        """
        if self.provider is not None:
            providers: list[BaseLLMProvider] = [self.provider]
        else:
            vision = [p for p in self._ordered_profiles() if p.get("vision_model") != ""]
            providers = [self._build_provider(p) for p in vision[:1]]
        for provider in providers:
            if not isinstance(provider, OpenAIProvider):
                continue
            try:
                return provider.analyze_images_json(system_prompt, user_prompt, images)
            except Exception as exc:
                logger.warning("Image analysis failed: %s", exc)
        return None

    def synthesize_speech(self, text: str) -> bytes:
        """Return synthesized audio, or b"" if unavailable.

        Callers (e.g. the live interview websocket) treat an empty response as "no
        server-side TTS - fall back to the browser's speech synthesis" rather than
        failing the whole turn/session.
        """
        if self.provider is not None:
            try:
                return self.provider.speak(text)
            except Exception:
                logger.warning("Configured AI provider failed speech synthesis; falling back to no audio")
                return b""

        for profile in [p for p in self._available_profiles() if self._provider_of(p) == "openai"]:
            try:
                provider = self._build_provider(profile)
                return provider.speak(text)
            except (RateLimitError, APITimeoutError, APIConnectionError, APIError) as exc:
                logger.warning(
                    "AI profile failed speech synthesis; trying fallback if available. profile_id=%s error=%s",
                    profile["id"],
                    exc,
                )

        return b""

    def evaluate_answer(self, question: str, answer: str, difficulty: str, interview_type: str) -> AnswerEvaluation:
        system_prompt = (
            "You are a strict, consistent senior technical interviewer. Return only valid JSON with keys: "
            "score, correctness, depth, clarity, terminology, feedback, strengths, improvements. "
            "All numeric fields must be integers from 0 to 100.\n"
            "Scoring rubric (apply strictly and consistently):\n"
            "- 0-20: no substantive answer, off-topic, or a one-liner\n"
            "- 21-45: superficial, vague, little technical content\n"
            "- 46-65: partially correct with some detail but notable gaps\n"
            "- 66-85: solid, mostly correct, concrete detail and reasoning\n"
            "- 86-100: exceptional depth, precise terminology, examples and trade-offs\n"
            "Base every sub-score on concrete evidence from the answer. Do not reward length alone."
        )
        user_prompt = (
            f"Interview type: {interview_type}\n"
            f"Difficulty: {difficulty}\n"
            f"Question: {question}\n"
            f"Candidate answer: {answer}"
        )
        result = self._complete_json_with_fallback(system_prompt, user_prompt)
        try:
            return AnswerEvaluation.model_validate(result)
        except ValidationError as exc:
            # Valid JSON in the wrong shape - common with free models that ignore the schema.
            if not settings.mock_fallback_enabled:
                raise AIUnavailableError() from exc
            logger.warning("AI evaluation had an unexpected shape; using the offline evaluator")
            return AnswerEvaluation.model_validate(MockLLMProvider().complete_json(system_prompt, user_prompt))

    def generate_questions(
        self,
        interview_type: str,
        difficulty: str,
        count: int,
        focus_areas: list[str],
    ) -> list[GeneratedQuestion]:
        system_prompt = (
            "You generate technical interview questions. Return valid JSON with a top-level "
            "'questions' array. Each item must include prompt, expected_topics, time_limit_seconds."
        )
        user_prompt = (
            f"Interview type: {interview_type}\n"
            f"Difficulty: {difficulty}\n"
            f"Count: {count}\n"
            f"Focus areas: {', '.join(focus_areas) if focus_areas else 'general'}"
        )
        result = self._complete_json_with_fallback(system_prompt, user_prompt)
        try:
            questions = result["questions"] if isinstance(result, dict) else result
            return [GeneratedQuestion.model_validate(item) for item in questions]
        except (KeyError, TypeError, ValidationError) as exc:
            if not settings.mock_fallback_enabled:
                raise AIUnavailableError() from exc
            logger.warning("AI question set had an unexpected shape; using the offline question set")
            fallback = MockLLMProvider().complete_json(system_prompt, user_prompt)
            return [GeneratedQuestion.model_validate(item) for item in fallback["questions"]]
