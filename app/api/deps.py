import httpx
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import device_hash_var
from app.db.session import get_session
from app.services.quota import QuotaService
from app.services.user import UserService
from app.services.vision import VisionService
from app.services.whisper import WhisperService


class JWTData(BaseModel):
    device_hash: str


_bearer_scheme = HTTPBearer(auto_error=True)


def verify_jwt(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer_scheme),
) -> JWTData:
    settings = get_settings()
    try:
        payload = jwt.decode(credentials.credentials, settings.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token"
        ) from None

    if payload.get("type") != "access":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Wrong token type")

    device_hash = payload.get("sub")
    if not device_hash:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload"
        )

    # Кладём device_hash в ContextVar — его подхватит access-middleware при
    # логировании response, и любой логгер в сервисах. Middleware сам JWT
    # не декодирует (не хотим двойной логики), а читает отсюда.
    device_hash_var.set(device_hash)

    return JWTData(device_hash=device_hash)


async def get_user_service(
    session: AsyncSession = Depends(get_session),
) -> UserService:
    return UserService(session)


async def get_quota_service(
    session: AsyncSession = Depends(get_session),
) -> QuotaService:
    return QuotaService(session)


def get_http_client(request: Request) -> httpx.AsyncClient:
    """
    Возвращает единый httpx.AsyncClient, созданный в lifespan.
    В тестах подменяется через app.dependency_overrides[get_http_client].
    """
    return request.app.state.http_client


async def get_whisper_service(
    http_client: httpx.AsyncClient = Depends(get_http_client),
    quota: QuotaService = Depends(get_quota_service),
    settings: Settings = Depends(get_settings),
) -> WhisperService:
    return WhisperService(
        http_client=http_client,
        api_key=settings.openai_api_key,
        quota=quota,
    )


async def get_vision_service(
    http_client: httpx.AsyncClient = Depends(get_http_client),
    quota: QuotaService = Depends(get_quota_service),
    settings: Settings = Depends(get_settings),
) -> VisionService:
    return VisionService(
        http_client=http_client,
        api_key=settings.anthropic_api_key,
        api_version=settings.anthropic_api_version,
        model=settings.anthropic_vision_model,
        quota=quota,
    )
