import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base class for all application errors."""

    code = "internal_error"
    status = 500

    def __init__(self, message: str = "", **detail: object) -> None:
        super().__init__(message or self.code)
        self.message = message or self.code
        self.detail = detail


class NotFound(AppError):
    code = "not_found"
    status = 404


class Unauthenticated(AppError):
    code = "unauthenticated"
    status = 401


class QuotaExceeded(AppError):
    code = "quota_exceeded"
    status = 429


class InvalidAudio(AppError):
    """Client sent a corrupted or unsupported audio file."""

    code = "invalid_audio"
    status = 400


class AudioTooLarge(AppError):
    """Audio exceeds OpenAI Whisper's 25 MB limit."""

    code = "audio_too_large"
    status = 413


class TranscriptionFailed(AppError):
    """Whisper upstream failed after all retries or returned an unparseable response."""

    code = "transcription_failed"
    status = 502


class InvalidImage(AppError):
    """Client sent a corrupted image or an unsupported format."""

    code = "invalid_image"
    status = 400


class ImageTooLarge(AppError):
    """Image exceeds the 3.5 MB limit (keeps base64 payload under Anthropic's 5 MB cap)."""

    code = "image_too_large"
    status = 413


class VisionFailed(AppError):
    """Claude Vision upstream failed after all retries or returned an unparseable response."""

    code = "vision_failed"
    status = 502


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        # 5xx — наша/апстрим проблема, нужен стектрейс для разбора.
        # 4xx — клиент прислал плохой запрос, трейс не несёт информации.
        if exc.status >= 500:
            logger.error(
                "app_error",
                extra={"code": exc.code, "status": exc.status},
                exc_info=exc,
            )
        else:
            logger.warning(
                "app_error",
                extra={"code": exc.code, "status": exc.status},
            )

        body: dict[str, object] = {
            "code": exc.code,
            "message": exc.message,
            "detail": exc.detail,
        }
        # Читаем из request.state (туда middleware записал через scope["state"]).
        # Это надёжнее ContextVar: scope — один dict на весь запрос, доступен
        # в handler независимо от того, в какой таске/контексте он выполняется.
        request_id = getattr(request.state, "request_id", None)
        if request_id:
            body["request_id"] = request_id

        return JSONResponse(status_code=exc.status, content=body)
