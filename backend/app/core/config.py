from functools import cached_property
import json
import os

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def provider_for(base_url: str | None) -> str:
    """Which gateway a base URL points at; decides request options and audio support."""
    if not base_url or "api.openai.com" in base_url:
        return "openai"
    for marker, name in (
        ("openrouter.ai", "openrouter"),
        ("groq.com", "groq"),
        ("generativelanguage.googleapis.com", "gemini"),
    ):
        if marker in base_url:
            return name
    return "custom"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    PROJECT_NAME: str = "AI Interviewer"
    ENVIRONMENT: str = "development"
    API_V1_PREFIX: str = "/api/v1"
    BACKEND_CORS_ORIGINS: str = "http://localhost:5173"

    DATABASE_URL: str = "postgresql+psycopg://postgres:postgres@localhost:5432/ai_interviewer"
    SECRET_KEY: str = Field(default="change-me", min_length=8)
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    FRONTEND_BASE_URL: str = "http://localhost:5173"
    OAUTH_REDIRECT_BASE_URL: str = "http://localhost:8000"

    GOOGLE_CLIENT_ID: str | None = None
    GOOGLE_CLIENT_SECRET: str | None = None

    GITHUB_CLIENT_ID: str | None = None
    GITHUB_CLIENT_SECRET: str | None = None

    X_CLIENT_ID: str | None = None
    X_CLIENT_SECRET: str | None = None

    APPLE_CLIENT_ID: str | None = None
    APPLE_TEAM_ID: str | None = None
    APPLE_KEY_ID: str | None = None
    APPLE_PRIVATE_KEY: str | None = None

    OPENAI_API_KEY: str | None = None
    OPENAI_BASE_URL: str | None = None
    OPENAI_MODEL: str = "gpt-4.1-mini"
    OPENAI_MODEL_PROFILE_ID: str = "default"
    AI_MODEL_PROFILES: str = ""
    AI_FALLBACK_ENABLED: bool = True
    OPENAI_TTS_MODEL: str = "tts-1"
    OPENAI_TTS_VOICE: str = "alloy"
    OPENAI_VISION_MODEL: str = "gpt-4o-mini"

    # OpenRouter (OpenAI-compatible gateway). Each model in OPENROUTER_MODELS becomes its own
    # profile, tried in order, so a rate-limited free model falls through to the next one.
    # `openrouter/free` is OpenRouter's router over whatever free models are currently live.
    OPENROUTER_API_KEY: str | None = None
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    OPENROUTER_MODELS: str = "nvidia/nemotron-3-ultra-550b-a55b:free,nvidia/nemotron-3-super-120b-a12b:free,openrouter/free"
    # Image-capable models, tried in order for screen-share turns and the presence analysis.
    # The text models above can't see images. Measured: nano-omni reads code off a screenshot
    # in ~9s; Gemma is better but usually rate-limited upstream; dots is slow and verbose.
    OPENROUTER_VISION_MODELS: str = (
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free,google/gemma-4-31b-it:free,"
        "dots-studio/dots-3-note-preview:free"
    )

    # Groq (OpenAI-compatible, free tier, no card): very fast chat on its LPUs plus Whisper
    # speech-to-text. No image input, so screen-share turns go to a vision-capable profile.
    # Free plan (Dec 2026): ~30 RPM / 8K TPM per chat model, 20 RPM / 2K RPD for Whisper.
    GROQ_API_KEY: str | None = None
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    GROQ_MODELS: str = "openai/gpt-oss-120b,openai/gpt-oss-20b"
    GROQ_TRANSCRIPTION_MODEL: str = "whisper-large-v3"

    # Google Gemini through its OpenAI-compatible endpoint (free tier). Multimodal, with a far
    # larger token budget than Groq's free plan, so it also handles the long evaluation call.
    # The "-latest" aliases follow Google's current Flash models instead of pinning a version.
    GEMINI_API_KEY: str | None = None
    GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    # Text/eval order. flash-lite leads: on the free tier the flash alias was overloaded in every
    # test (503 "high demand", or no answer until the 45s cap - 54s for one production report),
    # while flash-lite wrote every evaluation that was actually delivered, sound and in ~6-9s.
    # The pinned gemini-3.5-flash once hung until timeout, so it is the last resort.
    GEMINI_MODELS: str = "gemini-flash-lite-latest,gemini-flash-latest,gemini-3.5-flash"
    # Screen-share turns are spoken replies, so speed wins: flash-lite read a code screenshot
    # and found the SQL injection in ~1s, flash took 5s+ when it answered at all.
    GEMINI_VISION_MODELS: str = "gemini-flash-lite-latest,gemini-3.5-flash,gemini-flash-latest"

    # Which provider is tried first for each kind of call; unlisted providers come last.
    # Spoken turns want the lowest latency (Groq). The end-of-interview evaluation reads the
    # whole transcript, which can exceed Groq's 8K tokens/minute free budget, so Gemini leads;
    # Groq still comes before the slow OpenRouter models, since it answers in ~2s and refuses
    # an over-budget request at once instead of hanging.
    AI_CHAT_PROVIDER_ORDER: str = "groq,gemini,openrouter,openai,custom"
    AI_EVAL_PROVIDER_ORDER: str = "gemini,groq,openai,openrouter,custom"
    # The end-of-interview score is the average of this many independent evaluations, each
    # from a different provider (the first ones in AI_EVAL_PROVIDER_ORDER), run side by side.
    # One model alone drifts a few points between runs, and whichever model a fallback lands
    # on has its own scale; averaging two families keeps the same interview's score steady.
    # 1 turns it off (a single evaluation through the fallback chain).
    AI_EVAL_PANEL_SIZE: int = 2
    # Once one panel member has answered, how long to keep waiting for the others before
    # scoring with what is in, so a hanging provider does not hold up the report.
    AI_EVAL_PANEL_GRACE_SECONDS: float = 12.0

    # Canned offline replies/scores when every provider fails. Fine for local demos, but in
    # production it would hand recruiters a fake evaluation as if it were real. Unset means
    # on outside production and off in it.
    AI_MOCK_FALLBACK: bool | None = None

    # OpenRouter reasoning effort per kind of call (none|minimal|low|medium|high). Thinking
    # was the bulk of the delay: a spoken turn took 10-20s at "low" and 1-3s at "none".
    AI_REASONING_CHAT: str = "none"
    AI_REASONING_VISION: str = "medium"  # "low" missed the bugs in a code screenshot
    AI_REASONING_EVAL: str = "low"

    OTP_EXPIRE_MINUTES: int = 10
    OTP_MAX_ATTEMPTS: int = 5

    SMTP_HOST: str | None = None
    SMTP_PORT: int = 587
    SMTP_USERNAME: str | None = None
    SMTP_PASSWORD: str | None = None
    SMTP_FROM_EMAIL: str = "no-reply@interviewai.app"
    EMAIL_FROM_NAME: str = "InterviewAI"
    # Brevo transactional email over HTTPS (free: 300 emails/day). Preferred over SMTP, which
    # Render's free plan blocks. SMTP_FROM_EMAIL must be a sender verified in Brevo.
    BREVO_API_KEY: str | None = None

    @field_validator("DATABASE_URL")
    @classmethod
    def _use_psycopg3_driver(cls, url: str) -> str:
        # Hosts (Neon, Render, Heroku) hand out postgres:// or postgresql:// URLs, which
        # SQLAlchemy maps to psycopg2 - not installed here. Point them at psycopg 3.
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url.removeprefix(prefix)
        return url

    @model_validator(mode="after")
    def _public_url_from_host(self) -> "Settings":
        # Render publishes the service's own https URL; use it for avatar links and OAuth
        # callbacks unless OAUTH_REDIRECT_BASE_URL was set explicitly.
        render_url = os.getenv("RENDER_EXTERNAL_URL")
        if render_url and "OAUTH_REDIRECT_BASE_URL" not in self.model_fields_set:
            self.OAUTH_REDIRECT_BASE_URL = render_url.rstrip("/")
        return self

    @model_validator(mode="after")
    def _require_real_secret_in_production(self) -> "Settings":
        # Anyone who knows the default key can mint valid login tokens for any user.
        if self.ENVIRONMENT == "production" and self.SECRET_KEY == "change-me":
            raise ValueError("SECRET_KEY must be set to a long random value when ENVIRONMENT=production")
        return self

    @property
    def mock_fallback_enabled(self) -> bool:
        if self.AI_MOCK_FALLBACK is not None:
            return self.AI_MOCK_FALLBACK
        return self.ENVIRONMENT != "production"

    @cached_property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.BACKEND_CORS_ORIGINS.split(",") if origin.strip()]

    @cached_property
    def ai_model_profiles(self) -> list[dict[str, str | None]]:
        """Configured AI model profiles without exposing secrets to the frontend.

        AI_MODEL_PROFILES supports either JSON or semicolon-separated records:
        id|label|model|api_key_env;premium|Premium|gpt-4.1|OPENAI_API_KEY_PREMIUM
        """
        profiles: list[dict[str, str | None]] = []

        def vision_model_for(model: str, base_url: str | None) -> str:
            # OPENAI_VISION_MODEL names an OpenAI model, so it only applies on OpenAI's own
            # endpoint; on any other gateway the profile's model handles the snapshots too.
            if not base_url or "openai.com" in base_url:
                return self.OPENAI_VISION_MODEL
            return model

        if self.AI_MODEL_PROFILES.strip():
            try:
                raw_profiles = json.loads(self.AI_MODEL_PROFILES)
                for item in raw_profiles:
                    api_key = item.get("api_key") or os.getenv(item.get("api_key_env", ""))
                    base_url = item.get("base_url") or self.OPENAI_BASE_URL
                    profiles.append(
                        {
                            "id": item["id"],
                            "label": item.get("label") or item["id"],
                            "model": item["model"],
                            "vision_model": item.get("vision_model") or vision_model_for(item["model"], base_url),
                            "api_key": api_key,
                            "base_url": base_url,
                        }
                    )
            except json.JSONDecodeError:
                for record in self.AI_MODEL_PROFILES.split(";"):
                    parts = [part.strip() for part in record.split("|")]
                    if len(parts) != 4 or not parts[0]:
                        continue
                    profile_id, label, model, api_key_env = parts
                    profiles.append(
                        {
                            "id": profile_id,
                            "label": label or profile_id,
                            "model": model,
                            "vision_model": vision_model_for(model, self.OPENAI_BASE_URL),
                            "api_key": os.getenv(api_key_env),
                            "base_url": self.OPENAI_BASE_URL,
                        }
                    )

        if self.OPENAI_API_KEY:
            profiles.insert(
                0,
                {
                    "id": self.OPENAI_MODEL_PROFILE_ID,
                    "label": "Default OpenAI",
                    "model": self.OPENAI_MODEL,
                    "vision_model": vision_model_for(self.OPENAI_MODEL, self.OPENAI_BASE_URL),
                    "api_key": self.OPENAI_API_KEY,
                    "base_url": self.OPENAI_BASE_URL,
                },
            )

        # Inserted ahead of OpenAI: when an OpenRouter key is present it is the intended
        # (free) provider, and OpenAI only serves as the paid fallback behind it.
        if self.OPENROUTER_API_KEY:
            models = [m.strip() for m in self.OPENROUTER_MODELS.split(",") if m.strip()]
            profiles[:0] = [
                {
                    "id": f"openrouter:{model}",
                    "label": (
                        "OpenRouter - any free model"
                        if model == "openrouter/free"
                        else f"OpenRouter - {model.removesuffix(':free')}" + (" (free)" if model.endswith(":free") else "")
                    ),
                    "model": model,
                    # Comma-separated fallback list; the provider walks it in order.
                    "vision_model": self.OPENROUTER_VISION_MODELS,
                    "api_key": self.OPENROUTER_API_KEY,
                    "base_url": self.OPENROUTER_BASE_URL,
                }
                for model in models
            ]

        def model_list(raw: str) -> list[str]:
            return [m.strip() for m in raw.split(",") if m.strip()]

        free_profiles: list[dict[str, str | None]] = []
        if self.GROQ_API_KEY:
            free_profiles += [
                {
                    "id": f"groq:{model}",
                    "label": f"Groq - {model} (free)",
                    "model": model,
                    "vision_model": "",  # Groq serves no image-input model
                    "api_key": self.GROQ_API_KEY,
                    "base_url": self.GROQ_BASE_URL,
                    "provider": "groq",
                }
                for model in model_list(self.GROQ_MODELS)
            ]
        if self.GEMINI_API_KEY:
            gemini_models = model_list(self.GEMINI_MODELS)
            free_profiles += [
                {
                    "id": f"gemini:{model}",
                    "label": f"Google Gemini - {model} (free)",
                    "model": model,
                    "vision_model": self.GEMINI_VISION_MODELS,
                    "api_key": self.GEMINI_API_KEY,
                    "base_url": self.GEMINI_BASE_URL,
                    "provider": "gemini",
                }
                for model in gemini_models
            ]
        profiles[:0] = free_profiles

        for profile in profiles:
            profile.setdefault("provider", provider_for(profile.get("base_url")))

        deduped: dict[str, dict[str, str | None]] = {}
        for profile in profiles:
            deduped[profile["id"] or "default"] = profile
        return list(deduped.values())


settings = Settings()
