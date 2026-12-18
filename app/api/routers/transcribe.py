from fastapi import APIRouter, Depends, File, Form, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    JWTData,
    get_user_service,
    get_whisper_service,
    rate_limit,
    verify_jwt,
)
from app.db.session import get_session
from app.schemas.transcribe import TranscribeOut
from app.services.user import UserService
from app.services.whisper import WhisperService

router = APIRouter(prefix="/v1/transcribe", tags=["transcribe"])

# 20/min/device — поверх месячной квоты в минутах. Rate limit защищает от
# DoS (поток запросов), квота — от превышения тарифа в бизнес-смысле.
# Ортогональные механизмы, оба нужны.
_transcribe_rl = rate_limit("transcribe", limit=20, window_seconds=60, scope="device")


@router.post("", response_model=TranscribeOut, dependencies=[Depends(_transcribe_rl)])
async def transcribe(
    audio: UploadFile = File(...),
    language: str | None = Form(None),
    session: AsyncSession = Depends(get_session),
    jwt_data: JWTData = Depends(verify_jwt),
    user_service: UserService = Depends(get_user_service),
    whisper: WhisperService = Depends(get_whisper_service),
) -> TranscribeOut:
    """
    Транскрибирует аудиофайл через OpenAI Whisper. Требует JWT access-токен.

    Принимает multipart/form-data:
      - audio: обязательный файл (iOS шлёт .m4a AAC)
      - language: опциональный ISO-639-1 ("en", "uk", "ru"). Без него
        Whisper определяет язык автоматически.

    Квота списывается в минутах аудио (округление вверх). На upstream-ошибке
    (5xx/network) минуты возвращаются; на bad-input (4xx) — остаются списаны.
    """
    user = await user_service.get_or_create_user(jwt_data.device_hash)

    audio_bytes = await audio.read()

    text = await whisper.transcribe(
        user_id=user.id,
        audio_bytes=audio_bytes,
        filename=audio.filename,
        content_type=audio.content_type,
        language=language,
    )

    await session.commit()

    return TranscribeOut(text=text)
