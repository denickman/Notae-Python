"""
Thin async client around OpenAI's Whisper transcription API.

Exposes a single public function `transcribe()` that takes audio bytes
and returns the transcript text. All upstream failures are translated
into AppError subclasses (InvalidAudio / TranscriptionFailed) so the
service layer never sees raw httpx exceptions.
"""

import logging

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from app.core.errors import InvalidAudio, TranscriptionFailed

logger = logging.getLogger(__name__)

OPENAI_WHISPER_URL = "https://api.openai.com/v1/audio/transcriptions"


class _WhisperServerError(Exception):
    """
    Raised internally when OpenAI returns a 5xx status code.

    Private to this module (leading underscore): tenacity matches on
    this exception type to decide when to retry. Callers outside this
    module never see it — `transcribe()` translates it into
    TranscriptionFailed after retries are exhausted.
    """

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"Whisper HTTP {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


@retry(
    retry=retry_if_exception_type(
        (
            httpx.ConnectError,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
            _WhisperServerError,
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
    audio_bytes: bytes,
    filename: str,
    content_type: str,
    language: str | None,
) -> str:
    """
    Один POST в OpenAI Whisper. Возвращает transcript text.

    Raises:
        _WhisperServerError: 5xx от OpenAI — транзиентная ошибка, tenacity
            обёртка в transcribe() увидит это исключение и повторит вызов.
        InvalidAudio: 4xx от OpenAI — запрос/аудио не прошли валидацию
            на их стороне, повтор не поможет.
        TranscriptionFailed: 2xx, но тело ответа непарсимое или без поля
            `text` — неожиданный формат, апстрим-баг.
    """
    files = {"file": (filename, audio_bytes, content_type)}
    data: dict[str, str] = {"model": "whisper-1"}

    if language:
        data["language"] = language.split("-")[0].lower()

    response = await http_client.post(
        OPENAI_WHISPER_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        files=files,
        data=data,
    )

    # Пара (наш request_id из ContextVar ↔ их x-request-id). Если OpenAI
    # пришлёт инцидент по их id — находим свой запрос в логах. Логируется
    # каждая попытка, retry'ы включительно.
    logger.info(
        "openai_upstream_call",
        extra={
            "upstream_request_id": response.headers.get("x-request-id"),
            "upstream_status": response.status_code,
        },
    )

    if response.status_code >= 500:
        raise _WhisperServerError(response.status_code, response.text)

    if response.status_code >= 400:
        raise InvalidAudio(
            f"Whisper rejected the request: HTTP {response.status_code}",
            upstream_status=response.status_code,
            upstream_body=response.text[:500],
        )

    try:
        payload = response.json()
    except ValueError as e:
        raise TranscriptionFailed(
            "Whisper returned a non-JSON response",
            upstream_body=response.text[:500],
        ) from e

    text = payload.get("text")
    if not isinstance(text, str):
        raise TranscriptionFailed(
            "Whisper response is missing the 'text' field",
            upstream_payload=payload,
        )

    return text


async def transcribe(
    *,
    http_client: httpx.AsyncClient,
    api_key: str,
    audio_bytes: bytes,
    filename: str,
    content_type: str,
    language: str | None = None,
) -> str:
    """
    Публичная точка входа. Транскрибирует аудио через OpenAI Whisper.

    Делает до 3 попыток с экспоненциальным backoff (1с, 2с) на транзиентных
    ошибках: 5xx от OpenAI и сетевые сбои (connect/read timeout, протокольная
    обрыв). 4xx не ретраится — апстрим сказал "твой запрос кривой", повтор
    не починит.

    Все исключения клиента и _WhisperServerError наружу не выпускаем:
    транслируем в наши AppError-типы.

    Raises:
        InvalidAudio: Whisper ответил 4xx. Квоту НЕ откатываем — слот потрачен.
        TranscriptionFailed: 5xx или сетевой сбой пережили все ретраи,
            либо непарсимый 2xx. Квоту ОТКАТЫВАЕМ.
    """
    try:
        return await _send_request(
            http_client=http_client,
            api_key=api_key,
            audio_bytes=audio_bytes,
            filename=filename,
            content_type=content_type,
            language=language,
        )
    except _WhisperServerError as e:
        raise TranscriptionFailed(
            f"Whisper upstream failed after retries: HTTP {e.status_code}",
            upstream_status=e.status_code,
        ) from e
    except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
        raise TranscriptionFailed(
            f"Could not reach Whisper: {type(e).__name__}",
        ) from e
