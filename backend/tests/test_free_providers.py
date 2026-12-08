"""Groq + Gemini free-tier providers, per-purpose ordering, and no fake results in production."""

from types import SimpleNamespace

import pytest
from openai import RateLimitError

from app.core.config import Settings, settings
from app.services import ai_service
from app.services.ai_service import AIService, AIUnavailableError, OpenAIProvider, audio_filename, completion_text
from app.services.live_interview_service import LiveInterviewService
from tests.test_ai_service import IMAGE, FakeClient, FakeCompletions, FakeProvider, _api_error

GROQ_URL = "https://api.groq.com/openai/v1"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


def make_settings(**overrides) -> Settings:
    base = {"OPENAI_API_KEY": None, "OPENROUTER_API_KEY": None, "AI_MODEL_PROFILES": ""}
    return Settings(_env_file=None, **{**base, **overrides})


def _profile(profile_id: str, provider: str, vision_model: str | None = None) -> dict:
    return {
        "id": profile_id,
        "label": profile_id,
        "model": f"model-{profile_id}",
        "vision_model": f"model-{profile_id}" if vision_model is None else vision_model,
        "api_key": f"key-{provider}",
        "base_url": {"groq": GROQ_URL, "gemini": GEMINI_URL, "openrouter": "https://openrouter.ai/api/v1"}[provider],
        "provider": provider,
    }


@pytest.fixture()
def free_stack(monkeypatch):
    """Groq (text only), Gemini (vision) and OpenRouter profiles, listed in a scrambled order."""
    profiles = [
        _profile("router", "openrouter"),
        _profile("gemini", "gemini"),
        _profile("groq", "groq", vision_model=""),
    ]
    monkeypatch.setitem(vars(settings), "ai_model_profiles", profiles)
    providers: dict[str, FakeProvider] = {}
    monkeypatch.setattr(AIService, "_build_provider", staticmethod(lambda profile: providers[profile["id"]]))
    return providers


@pytest.fixture()
def production(monkeypatch):
    monkeypatch.setattr(settings, "AI_MOCK_FALLBACK", False)


# --- config -----------------------------------------------------------------------------


def test_groq_and_gemini_keys_become_profiles():
    profiles = make_settings(GROQ_API_KEY="gsk", GEMINI_API_KEY="gem").ai_model_profiles

    groq = [p for p in profiles if p["provider"] == "groq"]
    gemini = [p for p in profiles if p["provider"] == "gemini"]
    assert [p["model"] for p in groq] == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert all(p["base_url"] == GROQ_URL and p["api_key"] == "gsk" for p in groq)
    # Groq can't see images: an empty vision list, never OpenAI's model name.
    assert all(p["vision_model"] == "" for p in groq)
    # flash-lite leads: the flash alias was overloaded or stalled in every real run.
    assert [p["model"] for p in gemini] == ["gemini-flash-lite-latest", "gemini-flash-latest", "gemini-3.5-flash"]
    # Screenshots go to the fast vision list first, whichever Gemini profile handles the turn.
    assert all(p["vision_model"].startswith("gemini-flash-lite-latest") for p in gemini)


def test_mock_fallback_is_off_in_production_unless_forced():
    assert make_settings().mock_fallback_enabled is True
    assert make_settings(ENVIRONMENT="production", SECRET_KEY="x" * 40).mock_fallback_enabled is False
    forced = make_settings(ENVIRONMENT="production", SECRET_KEY="x" * 40, AI_MOCK_FALLBACK=True)
    assert forced.mock_fallback_enabled is True


def test_existing_profiles_are_tagged_with_their_provider():
    profiles = make_settings(OPENROUTER_API_KEY="or", OPENAI_API_KEY="sk").ai_model_profiles
    assert {p["provider"] for p in profiles} == {"openrouter", "openai"}


# --- ordering and routing ---------------------------------------------------------------


def test_spoken_turns_go_to_groq_first(free_stack):
    free_stack.update(groq=FakeProvider(reply="groq"), gemini=FakeProvider(reply="gemini"), router=FakeProvider(reply="r"))
    assert AIService().converse([{"role": "user", "content": "hi"}]) == "groq"


def test_evaluation_goes_to_gemini_first(free_stack):
    free_stack.update(groq=FakeProvider(reply={"by": "groq"}), gemini=FakeProvider(reply={"by": "gemini"}))
    assert AIService()._complete_json_with_fallback("sys", "user") == {"by": "gemini"}
    assert free_stack["groq"].calls == 0


def test_evaluation_starts_on_flash_lite_with_default_settings():
    from tests.test_config import make_settings as config_settings

    profiles = config_settings(GROQ_API_KEY="gsk", GEMINI_API_KEY="gem").ai_model_profiles
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(vars(settings), "ai_model_profiles", profiles)
        order = [p["id"] for p in AIService()._ordered_profiles("eval")]
    assert order[0] == "gemini:gemini-flash-lite-latest"
    # When every Gemini model is down, Groq (fast, refuses at once when over budget) comes next.
    assert order[3].startswith("groq:")


def test_screenshot_turn_skips_groq_for_a_vision_profile(free_stack):
    seen: dict[str, str | None] = {}

    class Recording(FakeProvider):
        def __init__(self, name, **kw):
            super().__init__(**kw)
            self.name = name

        def converse(self, messages, image_data_url, image_caption=None):
            seen[self.name] = image_data_url
            return super().converse(messages, image_data_url)

    free_stack.update(groq=Recording("groq", reply="blind"), gemini=Recording("gemini", reply="I see line 3"))
    reply = AIService().converse([{"role": "user", "content": "done"}], IMAGE, ai_service.IMAGE_CAPTION_SCREEN)
    assert reply == "I see line 3"
    assert seen == {"gemini": IMAGE}


def test_rate_limited_groq_falls_back_to_gemini(free_stack):
    free_stack.update(groq=FakeProvider(error=_api_error(RateLimitError, 429)), gemini=FakeProvider(reply="gemini"))
    assert AIService().converse([{"role": "user", "content": "hi"}]) == "gemini"


def test_removed_preferred_profile_still_falls_back(free_stack, monkeypatch):
    monkeypatch.setattr(settings, "AI_FALLBACK_ENABLED", False)
    free_stack.update(groq=FakeProvider(reply="groq"))
    assert AIService(preferred_profile_id="openrouter:old-model").converse([{"role": "user", "content": "hi"}]) == "groq"


# --- production: no fabricated results ---------------------------------------------------


def test_production_raises_instead_of_a_canned_reply(free_stack, production):
    down = _api_error(RateLimitError, 429)
    free_stack.update(groq=FakeProvider(error=down), gemini=FakeProvider(error=down), router=FakeProvider(error=down))
    with pytest.raises(AIUnavailableError):
        AIService().converse([{"role": "user", "content": "hi"}])
    with pytest.raises(AIUnavailableError):
        AIService()._complete_json_with_fallback("sys", "user")


def test_production_rejects_a_wrongly_shaped_evaluation(free_stack, production):
    for name in ("groq", "gemini", "router"):
        free_stack[name] = FakeProvider(reply={"verdict": "good"})
    with pytest.raises(AIUnavailableError):
        AIService().evaluate_answer("What is a cache?", "It stores data.", "Mid", "tech")


def test_production_without_any_key_raises(monkeypatch, production):
    monkeypatch.setitem(vars(settings), "ai_model_profiles", [])
    with pytest.raises(AIUnavailableError):
        AIService().converse([{"role": "user", "content": "hi"}])


def test_unavailable_ai_returns_503(client, auth_headers, monkeypatch, production):
    monkeypatch.setitem(vars(settings), "ai_model_profiles", [])
    response = client.post(
        "/api/v1/ai/generate-questions",
        headers=auth_headers,
        json={"interview_type": "technical", "difficulty": "Mid", "count": 2, "focus_areas": []},
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"


def test_failed_turn_leaves_no_unanswered_answer_in_the_transcript(monkeypatch):
    persisted: list = []
    session = SimpleNamespace(
        id="s1",
        ai_model_profile_id=None,
        conversation_messages=[],
        job=SimpleNamespace(
            seniority=SimpleNamespace(value="Mid"), role_category=SimpleNamespace(value="Backend"), title="API dev"
        ),
        candidate=SimpleNamespace(full_name="Sam"),
        difficulty="Mid",
    )
    service = LiveInterviewService(db=None, session=session, language_tag="en")
    monkeypatch.setattr(service, "_persist", lambda role, content: persisted.append(content))

    def down(*args, **kwargs):
        raise AIUnavailableError()

    monkeypatch.setattr(service.ai_service, "converse", down)
    turn = service.handle_text_turn("I used Redis.", None)

    assert turn["ai_text"] is None and "repeat your answer" in turn["error"]
    assert persisted == []


# --- provider request options -----------------------------------------------------------


def _provider(base_url: str, model: str) -> tuple[OpenAIProvider, FakeCompletions]:
    completions = FakeCompletions("ok")
    provider = OpenAIProvider(api_key="k", model=model, base_url=base_url, vision_model="")
    provider.client = FakeClient(completions)
    return provider, completions


def test_groq_gpt_oss_uses_its_lowest_reasoning_and_hides_it():
    provider, completions = _provider(GROQ_URL, "openai/gpt-oss-120b")
    provider.converse([{"role": "user", "content": "hi"}], None)
    assert completions.requests[0]["extra_body"] == {"reasoning_effort": "low", "include_reasoning": False}
    assert provider.supports_audio and not provider.supports_speech


def test_groq_qwen_switches_thinking_off():
    provider, completions = _provider(GROQ_URL, "qwen/qwen3.8-27b")
    provider.converse([{"role": "user", "content": "hi"}], None)
    assert completions.requests[0]["extra_body"] == {"reasoning_effort": "none", "reasoning_format": "hidden"}


def test_gemini_spoken_turns_use_the_lowest_level_every_model_accepts():
    # gemini-flash-latest answers "minimal" with a 400, which would also wrongly mark it text-only.
    provider, completions = _provider(GEMINI_URL, "gemini-flash-latest")
    provider.converse([{"role": "user", "content": "hi"}], None)
    assert completions.requests[0]["extra_body"] == {"reasoning_effort": "low"}
    assert not provider.supports_audio


def test_fast_providers_give_up_on_a_stalled_evaluation_sooner():
    gemini, _ = _provider(GEMINI_URL, "gemini-flash-latest")
    groq, _ = _provider(GROQ_URL, "openai/gpt-oss-120b")
    router, _ = _provider("https://openrouter.ai/api/v1", "nvidia/nemotron-3-ultra-550b-a55b:free")
    assert gemini.eval_timeout == groq.eval_timeout == ai_service.FAST_EVAL_TIMEOUT_SECONDS
    assert router.eval_timeout == ai_service.EVAL_TIMEOUT_SECONDS
    gemini.client = FakeClient(FakeCompletions('{"score": 70}'))
    gemini.complete_json("sys", "user")
    assert gemini.client.option_calls[-1]["timeout"] == ai_service.FAST_EVAL_TIMEOUT_SECONDS


def test_fast_providers_cap_a_spoken_turn():
    gemini, _ = _provider(GEMINI_URL, "gemini-flash-lite-latest")
    gemini.converse([{"role": "user", "content": "hi"}], None)
    assert gemini.client.option_calls[-1] == {"timeout": ai_service.FAST_TURN_TIMEOUT_SECONDS, "max_retries": 0}


def test_text_only_groq_answers_a_screenshot_turn_from_words():
    provider, completions = _provider(GROQ_URL, "openai/gpt-oss-120b")
    assert provider.converse([{"role": "user", "content": "done"}], IMAGE) == "ok"
    assert completions.requests[0]["messages"][-1]["content"] == "done"


def test_inline_thinking_is_stripped():
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="<think>hmm</think> Hello!"))])
    assert completion_text(response, "m") == "Hello!"


# --- transcription ----------------------------------------------------------------------


def test_groq_transcribes_with_its_whisper_model():
    calls = []
    provider = OpenAIProvider(api_key="k", model="openai/gpt-oss-120b", base_url=GROQ_URL, vision_model="")
    provider.client = SimpleNamespace(
        audio=SimpleNamespace(
            transcriptions=SimpleNamespace(create=lambda **kw: calls.append(kw) or SimpleNamespace(text="مرحبا"))
        )
    )
    assert provider.transcribe(b"\x1a\x45\xdf\xa3", "turn.webm", "ar") == "مرحبا"
    assert calls[0]["model"] == settings.GROQ_TRANSCRIPTION_MODEL
    assert calls[0]["language"] == "ar"


def test_transcription_tries_each_account_once(free_stack, monkeypatch):
    profiles = [*settings.ai_model_profiles, {**_profile("groq2", "groq", vision_model=""), "api_key": "key-groq"}]
    monkeypatch.setitem(vars(settings), "ai_model_profiles", profiles)
    assert [p["id"] for p in AIService()._transcription_profiles()] == ["groq"]
    assert AIService().has_transcription()


@pytest.mark.parametrize(
    ("head", "name"),
    [
        (b"\x1a\x45\xdf\xa3....", "turn.webm"),
        (b"\x00\x00\x00\x20ftypM4A ", "turn.mp4"),
        (b"OggS\x00\x02", "turn.ogg"),
        (b"????", "turn.webm"),
    ],
)
def test_audio_container_is_detected(head, name):
    assert audio_filename(head) == name
