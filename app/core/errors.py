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

    def response_headers(self) -> dict[str, str] | None:
        """Override to attach HTTP headers to the error response.

        Returning None means no custom headers. Used by RateLimited to
        emit the RFC 6585 `Retry-After` header. Keeping this on the base
        class (instead of isinstance-checks in the handler) avoids the
        handler having to know about every subclass.
        """
        return None


class NotFound(AppError):
    code = "not_found"
    status = 404


class Unauthenticated(AppError):
    code = "unauthenticated"
    status = 401


class QuotaExceeded(AppError):
    code = "quota_exceeded"
    status = 429


class RateLimited(AppError):
    """Thrown by the rate_limit dependency when a client exceeds its
    per-endpoint request rate.

    Distinct from QuotaExceeded on purpose: quota is a business limit
    (how many scans per month at your tier), rate limit is a request-rate
    limit (how many requests per second/minute from this IP or device).
    Both can return 429, but they mean different things to the client.
    """

    code = "rate_limited"
    status = 429

    def __init__(self, retry_after: int, scope: str) -> None:
        super().__init__(
            message=f"Too many requests, retry after {retry_after}s",
            retry_after=retry_after,
            scope=scope,
        )
        self.retry_after = retry_after

    def response_headers(self) -> dict[str, str]:
        # RFC 6585: 429 responses SHOULD include Retry-After so the client
        # knows when to try again. Value is seconds (integer).
        return {"Retry-After": str(self.retry_after)}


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

        return JSONResponse(
            status_code=exc.status,
            content=body,
            headers=exc.response_headers(),
        )
