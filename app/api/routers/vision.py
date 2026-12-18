from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    JWTData,
    get_user_service,
    get_vision_service,
    rate_limit,
    verify_jwt,
)
from app.db.session import get_session
from app.schemas.vision import VisionScanOut
from app.services.user import UserService
from app.services.vision import VisionService

router = APIRouter(prefix="/v1/vision", tags=["vision"])

# 20/min/device — поверх месячной квоты в сканах. Логика та же, что для
# /transcribe: rate limit против DoS, quota против abuse бизнес-тарифа.
_scan_rl = rate_limit("vision_scan", limit=20, window_seconds=60, scope="device")


@router.post("/scan", response_model=VisionScanOut, dependencies=[Depends(_scan_rl)])
async def scan(
    image: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
    jwt_data: JWTData = Depends(verify_jwt),
    user_service: UserService = Depends(get_user_service),
    vision: VisionService = Depends(get_vision_service),
) -> VisionScanOut:
    """
    Извлекает текст из картинки через Anthropic Claude Vision. Требует JWT
    access-токен.

    Принимает multipart/form-data:
      - image: обязательный файл (JPEG, PNG, GIF или WEBP, до 3.5 МБ).

    Квота списывается в "сканах" (1 запрос = 1 скан). На upstream-ошибке
    (429/5xx/529/network) скан возвращается; на bad-input (4xx) — остаётся
    списан.
    """
    user = await user_service.get_or_create_user(jwt_data.device_hash)

    image_bytes = await image.read()

    text = await vision.scan(
        user_id=user.id,
        image_bytes=image_bytes,
    )

    await session.commit()

    return VisionScanOut(text=text)
