from datetime import UTC, datetime, timedelta

import jwt
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user_service
from app.core.config import Settings, get_settings
from app.db.session import get_session
from app.schemas.auth import AnonymousIn, TokenPair
from app.services.user import UserService

router = APIRouter(prefix="/v1/auth", tags=["auth"])


def _create_token(device_hash: str, token_type: str, ttl: timedelta, secret: str) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": device_hash,
        "type": token_type,
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


@router.post("/anonymous", response_model=TokenPair)
async def anonymous(
    body: AnonymousIn,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    user_service: UserService = Depends(get_user_service),
) -> TokenPair:
    await user_service.get_or_create_user(body.device_hash)
    # UoW: роутер коммитит транзакцию, иначе created User откатится
    # при выходе из get_session.
    await session.commit()

    access = _create_token(body.device_hash, "access", timedelta(minutes=30), settings.jwt_secret)
    refresh = _create_token(body.device_hash, "refresh", timedelta(days=30), settings.jwt_secret)

    return TokenPair(access_token=access, refresh_token=refresh)
