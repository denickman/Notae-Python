"""
Thin async client around Anthropic's Claude Messages API for image → text.

Exposes a single public function `scan_image()` that accepts a chain of
candidate model IDs and returns the extracted text. On HTTP 404 with
error.type == "not_found_error" (the model is deprecated or unavailable),
the client transparently falls back to the next model in the chain
without retrying — retrying a deprecated model is pointless. Other
upstream failures (429/5xx/529, network) retry on the SAME model via
tenacity. All exceptions are translated into AppError subclasses
(InvalidImage / VisionFailed) so the service layer never sees raw httpx
or internal tenacity exceptions.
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

# Statuses safe to retry: rate limit (429), server errors (5xx),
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
    Raised internally on retryable upstream statuses (429, 5xx, 529).
    Tenacity matches on this type to decide when to retry. Callers never
    see it — `scan_image()` translates it into VisionFailed after
    retries are exhausted on the current model.
    """

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"Claude HTTP {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


class _ModelNotFoundError(Exception):
    """
    Raised internally on HTTP 404 with error.type == "not_found_error" —
    Anthropic's documented signal that the requested model does not exist
    or is unavailable (deprecation, region, account tier). NOT listed in
    the tenacity retry set: retrying a deprecated model is pointless. The
    outer loop in `scan_image()` catches this and advances to the next
    model in the chain.
    """

    def __init__(self, model: str, body: str) -> None:
        super().__init__(f"Claude model '{model}' not found: {body[:200]}")
        self.model = model
        self.body = body


def _is_not_found_error_body(response: httpx.Response) -> bool:
    """
    Check whether a 404 response is Anthropic's model-not-found signal
    (`error.type == "not_found_error"`) versus any other 404. A body that
    is not valid JSON, or does not have the expected shape, is treated as
    NOT a model-not-found error — the safer default is InvalidImage
    instead of churning through the whole chain for the wrong reason.
    """
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    error = body.get("error")
    if not isinstance(error, dict):
        return False
    return error.get("type") == "not_found_error"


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
    Один POST в Anthropic Messages API для конкретной модели.
    Возвращает извлечённый текст.

    Raises:
        _ClaudeRetryableError: 429/5xx/529 — транзиентная ошибка, tenacity
            обёртка увидит исключение и повторит вызов НА ТОЙ ЖЕ модели.
        _ModelNotFoundError: 404 с error.type == "not_found_error" —
            модель задеприкейчена/недоступна. НЕ ретраится. Внешний цикл
            в scan_image() ловит и переходит на следующую модель.
        InvalidImage: любой другой 4xx (включая 404 с иным error.type) —
            клиентская ошибка, повтор не поможет, фолбэк бессмыслен.
        VisionFailed: 2xx, но тело непарсимое или структура неожиданная.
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
    # request_id Anthropic'а. Поле model — чтобы в логах было видно, какая
    # именно модель отработала (важно в цепочке фолбэков). Пишем каждую
    # попытку, включая tenacity-retry — виден паттерн ретраев.
    logger.info(
        "anthropic_upstream_call",
        extra={
            "upstream_request_id": response.headers.get("request-id"),
            "upstream_status": response.status_code,
            "model": model,
        },
    )

    if response.status_code in _RETRYABLE_STATUSES:
        raise _ClaudeRetryableError(response.status_code, response.text)

    # 404 имеет два подслучая. error.type="not_found_error" — модель мертва,
    # повод фолбэкаться на следующую. Любой другой 404 — bad request
    # (неверный endpoint, несуществующий ресурс), идёт как обычный 4xx.
    if response.status_code == 404 and _is_not_found_error_body(response):
        raise _ModelNotFoundError(model, response.text)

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
    models: list[str],
    image_bytes: bytes,
    media_type: str,
) -> str:
    """
    Публичная точка входа. Извлекает текст из картинки через Anthropic
    Claude Vision, возвращает его как markdown-строку.

    Пробует модели из `models` по очереди. На каждой — до 3 попыток с
    экспоненциальным backoff (1с, 2с) на транзиентных ошибках (429/5xx/529,
    сетевые сбои). Если модель вернула 404 c error.type="not_found_error"
    (задеприкейчена), сразу переходит на следующую модель без ретраев.

    Все внутренние исключения (httpx, _ClaudeRetryableError,
    _ModelNotFoundError) наружу не выпускаем: транслируем в AppError.

    Args:
        models: non-empty ordered chain of Anthropic model IDs; the first
            is preferred. Settings validator guarantees non-emptiness, но
            держим runtime-проверку для вызовов в обход DI (тесты).

    Raises:
        ValueError: `models` пустой — программная ошибка.
        InvalidImage: Anthropic ответил 4xx (кроме 404 not_found_error).
            Квоту НЕ откатываем — слот потрачен.
        VisionFailed: (a) вся цепочка вернула 404 not_found_error; (b)
            429/5xx/529/сетевой сбой пережили ретраи на одной из моделей;
            (c) непарсимый 2xx. Квоту ОТКАТЫВАЕМ.
    """
    if not models:
        raise ValueError("scan_image(): models list must not be empty")

    models_tried: list[str] = []

    for index, model in enumerate(models):
        models_tried.append(model)
        try:
            text = await _send_request(
                http_client=http_client,
                api_key=api_key,
                api_version=api_version,
                model=model,
                image_bytes=image_bytes,
                media_type=media_type,
            )
        except _ModelNotFoundError:
            next_model = models[index + 1] if index + 1 < len(models) else None
            if next_model is not None:
                # Warning (не info) — это сигнал "пора чистить голову цепочки".
                # fallback_reason оставляет место для будущих триггеров
                # (например, header-баннера про deprecation) без переписывания
                # парсера алертов — сейчас значение одно: "not_found_error".
                logger.warning(
                    "anthropic_model_fallback",
                    extra={
                        "from_model": model,
                        "to_model": next_model,
                        "fallback_reason": "not_found_error",
                    },
                )
                continue
            # Цепочка исчерпана — все модели вернули 404 not_found_error.
            # reason="all_models_not_found" — семантика ("цепочка исчерпана")
            # важнее голого статус-кода для post-mortem.
            raise VisionFailed(
                "All Claude Vision models in the chain returned 404 "
                "not_found_error. Check Anthropic model availability.",
                reason="all_models_not_found",
                models_tried=models_tried,
            ) from None
        except _ClaudeRetryableError as e:
            raise VisionFailed(
                f"Claude Vision upstream failed after retries: HTTP {e.status_code}",
                upstream_status=e.status_code,
                model=model,
            ) from e
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
            raise VisionFailed(
                f"Could not reach Claude Vision: {type(e).__name__}",
                model=model,
            ) from e

        logger.info(
            "anthropic_vision_success",
            extra={"final_model": model, "models_tried": models_tried},
        )
        return text

    # Unreachable: цикл выше либо возвращает text, либо кидает.
    # Explicit terminator for mypy/ruff.
    raise VisionFailed(
        "scan_image() exited loop without a result — internal bug",
        reason="internal_loop_exit",
        models_tried=models_tried,
    )
