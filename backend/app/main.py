import logging

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.paths import UPLOADS_DIR
from app.services.ai_service import AIUnavailableError


def configure_logging() -> None:
    """Route the app's own loggers to the console.

    Uvicorn only configures its own loggers, so without this every `app.*` INFO line -
    including the dev-mode OTP code when SMTP is unset - is silently dropped.
    """
    app_logger = logging.getLogger("app")
    if app_logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s:     [%(name)s] %(message)s"))
    app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)
    app_logger.propagate = False


def create_app() -> FastAPI:
    configure_logging()
    app = FastAPI(title=settings.PROJECT_NAME)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    (UPLOADS_DIR / "avatars").mkdir(parents=True, exist_ok=True)
    app.mount("/media", StaticFiles(directory=str(UPLOADS_DIR)), name="media")

    app.include_router(api_router, prefix=settings.API_V1_PREFIX)

    @app.exception_handler(AIUnavailableError)
    async def ai_unavailable_handler(_: Request, exc: AIUnavailableError) -> JSONResponse:
        # Every AI provider failed and mock answers are off: a retryable outage, not a crash.
        return JSONResponse(status_code=503, content={"detail": str(exc)}, headers={"Retry-After": "30"})

    @app.get("/health", tags=["health"])
    def health_check() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
