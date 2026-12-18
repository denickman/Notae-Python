"""
Thin async client around Anthropic's Claude Messages API for image → text.

Exposes a single public function `scan_image()` that takes image bytes and
returns the extracted text. All upstream failures are translated into
AppError subclasses (InvalidImage / VisionFailed) so the service layer
never sees raw httpx exceptions.
"""

import base64
import logging

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from app.core.errors import InvalidImage, VisionFailed

logger = logging.getLogger(__name__)

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"

# Anthropic requires max_tokens on every /v1/messages call. 4096 fits a
# dense A4 page of OCR output with headroom.
_MAX_TOKENS = 4096

# Statuses that are safe to retry: rate limit (429), server errors (5xx),
# and Anthropic's own overloaded signal (529).
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504, 529})

_OCR_PROMPT = (
    "Extract all text visible in this image. "
    "Return the result as clean markdown, preserving the original structure "
    "(headings, lists, tables, code blocks) where possible. "
    "If the image contains no text, return an empty string. "
    "Output only the extracted text, with no commentary or wrapping."
)


class _ClaudeRetryableError(Exception):
    """
    Raised internally when Anthropic returns a retryable status code
    (429, 5xx, 529).

    Private to this module (leading underscore): tenacity matches on this
    exception type to decide when to retry. Callers outside this module
    never see it — `scan_image()` translates it into VisionFailed after
    retries are exhausted.
    """

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"Claude HTTP {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


@retry(
    retry=retry_if_exception_type(
        (
            httpx.ConnectError,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
            _ClaudeRetryableError,
        )
    ),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=4),
    reraise=True,
)
async def _send_request(
    *,
    http_client: httpx.AsyncClient,
    api_key: str,
    api_version: str,
    model: str,
    image_bytes: bytes,
    media_type: str,
) -> str:
    """
    Один POST в Anthropic Messages API. Возвращает извлечённый текст.

    Raises:
        _ClaudeRetryableError: 429/5xx/529 — транзиентная ошибка, tenacity
            обёртка в scan_image() увидит это исключение и повторит вызов.
        InvalidImage: 4xx от Anthropic — запрос/картинка не прошли валидацию
            на их стороне, повтор не поможет.
        VisionFailed: 2xx, но тело ответа непарсимое или структура
            неожиданная — апстрим-баг.
    """
    image_b64 = base64.standard_b64encode(image_bytes).decode("ascii")

    payload = {
        "model": model,
        "max_tokens": _MAX_TOKENS,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": image_b64,
                        },
                    },
                    {
                        "type": "text",
                        "text": _OCR_PROMPT,
                    },
                ],
            }
        ],
    }

    response = await http_client.post(
        ANTHROPIC_MESSAGES_URL,
        headers={
            "x-api-key": api_key,
            "anthropic-version": api_version,
            "content-type": "application/json",
        },
        json=payload,
    )

    # Логируем пару (наш request_id из ContextVar автоматически) ↔ upstream
    # request_id Anthropic'а. Если они пришлют алерт по их id — за секунды
    # находим свой запрос. Пишем каждую попытку, включая retry — виден
    # паттерн ретраев.
    logger.info(
        "anthropic_upstream_call",
        extra={
            "upstream_request_id": response.headers.get("request-id"),
            "upstream_status": response.status_code,
        },
    )

    if response.status_code in _RETRYABLE_STATUSES:
        raise _ClaudeRetryableError(response.status_code, response.text)

    if response.status_code >= 400:
        raise InvalidImage(
            f"Claude Vision rejected the request: HTTP {response.status_code}",
            upstream_status=response.status_code,
            upstream_body=response.text[:500],
        )

    try:
        body = response.json()
    except ValueError as e:
        raise VisionFailed(
            "Claude Vision returned a non-JSON response",
            upstream_body=response.text[:500],
        ) from e

    content = body.get("content")
    if not isinstance(content, list) or not content:
        raise VisionFailed(
            "Claude Vision response is missing 'content'",
            upstream_payload=body,
        )

    first_block = content[0]
    if not isinstance(first_block, dict) or first_block.get("type") != "text":
        raise VisionFailed(
            "Claude Vision response first block is not a text block",
            upstream_payload=body,
        )

    text = first_block.get("text")
    if not isinstance(text, str):
        raise VisionFailed(
            "Claude Vision response 'text' field is missing or not a string",
            upstream_payload=body,
        )

    return text


async def scan_image(
    *,
    http_client: httpx.AsyncClient,
    api_key: str,
    api_version: str,
    model: str,
    image_bytes: bytes,
    media_type: str,
) -> str:
    """
    Публичная точка входа. Извлекает текст из картинки через Anthropic Claude
    Vision и возвращает его как markdown-строку.

    Делает до 3 попыток с экспоненциальным backoff (1с, 2с) на транзиентных
    ошибках: 429/5xx/529 от Anthropic и сетевые сбои (connect/read timeout,
    протокольный обрыв). 4xx не ретраится — апстрим сказал "твой запрос
    кривой", повтор не починит.

    Все исключения httpx и _ClaudeRetryableError наружу не выпускаем:
    транслируем в наши AppError-типы.

    Raises:
        InvalidImage: Anthropic ответил 4xx. Квоту НЕ откатываем — слот потрачен.
        VisionFailed: 429/5xx/529 или сетевой сбой пережили все ретраи, либо
            непарсимый 2xx. Квоту ОТКАТЫВАЕМ.
    """
    try:
        return await _send_request(
            http_client=http_client,
            api_key=api_key,
            api_version=api_version,
            model=model,
            image_bytes=image_bytes,
            media_type=media_type,
        )
    except _ClaudeRetryableError as e:
        raise VisionFailed(
            f"Claude Vision upstream failed after retries: HTTP {e.status_code}",
            upstream_status=e.status_code,
        ) from e
    except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
        raise VisionFailed(
            f"Could not reach Claude Vision: {type(e).__name__}",
        ) from e
