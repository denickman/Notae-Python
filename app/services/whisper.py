"""
WhisperService — бизнес-логика голосовой транскрипции.

Оркестрирует flow: валидация аудио → ffprobe → резерв квоты → вызов
OpenAI Whisper → commit/rollback квоты. Сам httpx-вызов делегируется
в app.clients.openai_whisper; сам учёт квот — в QuotaService.

Транзакция БД управляется роутером (Unit of Work): сервис только
копит изменения в сессии, роутер делает await session.commit() в конце.
"""

import asyncio
import contextlib
import math
import os
import tempfile

import httpx

from app.clients import openai_whisper
from app.core.errors import AudioTooLarge, InvalidAudio, TranscriptionFailed
from app.services.quota import QuotaService

MAX_AUDIO_BYTES = 25 * 1024 * 1024

DEFAULT_FILENAME = "audio.m4a"
DEFAULT_CONTENT_TYPE = "audio/mp4"


async def _probe_duration_seconds(file_path: str) -> float:
    """
    Запускает ffprobe и возвращает длительность файла в секундах.

    Raises:
        InvalidAudio: ffprobe упал (битый файл), выдал не-число или завис
            дольше 10 секунд.
        FileNotFoundError: ffprobe не установлен в системе. Это операторская
            проблема (деплоймент), не клиентская — пробрасываем как 500.
    """
    process = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        file_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10.0)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise InvalidAudio("ffprobe timed out — audio file may be malformed") from None

    if process.returncode != 0:
        raise InvalidAudio(
            "ffprobe could not parse audio file",
            ffprobe_stderr=stderr.decode("utf-8", errors="replace")[:500],
            exit_code=process.returncode,
        )

    try:
        return float(stdout.decode("utf-8").strip())
    except ValueError as e:
        raise InvalidAudio(
            "ffprobe returned non-numeric duration",
            ffprobe_stdout=stdout.decode("utf-8", errors="replace")[:200],
        ) from e


class WhisperService:
    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        api_key: str,
        quota: QuotaService,
    ) -> None:
        self.http_client = http_client
        self.api_key = api_key
        self.quota = quota

    async def transcribe(
        self,
        *,
        user_id: int,
        audio_bytes: bytes,
        filename: str | None,
        content_type: str | None,
        language: str | None = None,
    ) -> str:
        """
        Транскрибирует аудиофайл, атомарно учитывает квоту.

        Flow:
          1. Валидация размера.
          2. tempfile + ffprobe → длительность в секундах.
          3. ceil(sec / 60) = минуты для списания.
          4. quota.reserve() — атомарный резерв (QuotaExceeded при переполнении).
          5. openai_whisper.transcribe() — с ретраями под капотом.
          6. Успех → quota.commit(); TranscriptionFailed → rollback; InvalidAudio
             пробрасываем без rollback.

        БД-транзакция НЕ коммитится здесь — это работа роутера (Unit of Work).
        """
        size = len(audio_bytes)
        if size == 0:
            raise InvalidAudio("Audio file is empty")
        if size > MAX_AUDIO_BYTES:
            raise AudioTooLarge(
                f"Audio is {size / 1024 / 1024:.1f} MB, max is "
                f"{MAX_AUDIO_BYTES / 1024 / 1024:.0f} MB",
                size_bytes=size,
                limit_bytes=MAX_AUDIO_BYTES,
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = os.path.join(tmp_dir, "input.audio")
            # ASYNC230: one-off ~25 MB blocking write before handing the path
            # to ffprobe subprocess. Acceptable for a request-scoped temp file.
            with open(tmp_path, "wb") as f:  # noqa: ASYNC230
                f.write(audio_bytes)
            duration_sec = await _probe_duration_seconds(tmp_path)

        if duration_sec <= 0:
            raise InvalidAudio("Audio has zero duration")

        minutes = math.ceil(duration_sec / 60)

        await self.quota.reserve(user_id, "whisper", minutes)

        resolved_filename = filename or DEFAULT_FILENAME
        resolved_content_type = content_type or DEFAULT_CONTENT_TYPE

        try:
            text = await openai_whisper.transcribe(
                http_client=self.http_client,
                api_key=self.api_key,
                audio_bytes=audio_bytes,
                filename=resolved_filename,
                content_type=resolved_content_type,
                language=language,
            )
        except TranscriptionFailed:
            with contextlib.suppress(Exception):
                await self.quota.rollback(user_id, "whisper", minutes)
            raise

        await self.quota.commit(user_id, "whisper", minutes)

        return text
