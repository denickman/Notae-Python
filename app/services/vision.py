"""
VisionService — бизнес-логика извлечения текста из картинок.

Оркестрирует flow: валидация → детекция media-type по magic bytes →
резерв квоты → вызов Anthropic Claude Vision → commit/rollback квоты.
Сам httpx-вызов делегируется в app.clients.anthropic_claude; сам учёт
квот — в QuotaService.

Транзакция БД управляется роутером (Unit of Work): сервис только копит
изменения в сессии, роутер делает await session.commit() в конце.
"""

import contextlib

import httpx

from app.clients import anthropic_claude
from app.core.errors import ImageTooLarge, InvalidImage, VisionFailed
from app.services.quota import QuotaService

# 3.5 MB raw → ~4.67 MB after base64, staying under Anthropic's 5 MB cap.
MAX_IMAGE_BYTES = int(3.5 * 1024 * 1024)

# Minimum bytes needed to recognise any supported magic-bytes signature
# (WEBP needs 12: "RIFF" + 4 size bytes + "WEBP").
_MIN_RECOGNISABLE_BYTES = 12

# Vision quota is counted in whole scans — one request = one unit.
_SCAN_AMOUNT = 1


def _detect_media_type(image_bytes: bytes) -> str | None:
    """
    Determine the image format from magic bytes.

    Returns the Anthropic-supported media type ("image/jpeg", "image/png",
    "image/gif", "image/webp") or None if the signature doesn't match any
    of those.

    We deliberately ignore UploadFile.content_type because it is
    client-supplied and trivially forgeable.
    """
    if len(image_bytes) < _MIN_RECOGNISABLE_BYTES:
        return None

    if image_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if image_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if image_bytes[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"

    return None


class VisionService:
    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        api_key: str,
        api_version: str,
        models: list[str],
        quota: QuotaService,
    ) -> None:
        self.http_client = http_client
        self.api_key = api_key
        self.api_version = api_version
        self.models = models
        self.quota = quota

    async def scan(
        self,
        *,
        user_id: int,
        image_bytes: bytes,
    ) -> str:
        """
        Извлекает текст из картинки, атомарно учитывает квоту.

        Flow:
          1. Валидация размера + magic bytes → media_type.
          2. quota.reserve(user_id, "claude", 1) — атомарный резерв
             (QuotaExceeded при переполнении).
          3. anthropic_claude.scan_image() — с цепочкой моделей и
             ретраями под капотом (fallback на deprecated-моделях).
          4. Успех → quota.commit(); VisionFailed → rollback; InvalidImage
             пробрасываем без rollback.

        БД-транзакция НЕ коммитится здесь — это работа роутера (Unit of Work).
        """
        size = len(image_bytes)
        if size == 0:
            raise InvalidImage("Image file is empty")
        if size > MAX_IMAGE_BYTES:
            raise ImageTooLarge(
                f"Image is {size / 1024 / 1024:.2f} MB, max is "
                f"{MAX_IMAGE_BYTES / 1024 / 1024:.2f} MB",
                size_bytes=size,
                limit_bytes=MAX_IMAGE_BYTES,
            )

        media_type = _detect_media_type(image_bytes)
        if media_type is None:
            raise InvalidImage(
                "Unsupported image format. Expected JPEG, PNG, GIF, or WEBP.",
                size_bytes=size,
            )

        await self.quota.reserve(user_id, "claude", _SCAN_AMOUNT)

        try:
            text = await anthropic_claude.scan_image(
                http_client=self.http_client,
                api_key=self.api_key,
                api_version=self.api_version,
                models=self.models,
                image_bytes=image_bytes,
                media_type=media_type,
            )
        except VisionFailed:
            with contextlib.suppress(Exception):
                await self.quota.rollback(user_id, "claude", _SCAN_AMOUNT)
            raise

        await self.quota.commit(user_id, "claude", _SCAN_AMOUNT)

        return text
