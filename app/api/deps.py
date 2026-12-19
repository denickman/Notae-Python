from collections.abc import Awaitable, Callable
from typing import Literal

import httpx
import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import RateLimited
from app.core.logging import device_hash_var
from app.db.session import get_session
from app.services.quota import QuotaService
from app.services.rate_limit import RateLimiter, RateLimitResult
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


def get_redis(request: Request) -> Redis:
    """
    Возвращает единый Redis-клиент, созданный в lifespan.
    В тестах подменяется через app.dependency_overrides[get_redis]
    на fakeredis.
    """
    return request.app.state.redis


# --- Rate limiting ---------------------------------------------------------


def _apply_rate_limit_headers(response: Response, limit: int, result: RateLimitResult) -> None:
    """Attach X-RateLimit-* headers to the response.

    Нестандартизованные, но de facto конвенция (GitHub, Stripe, AWS).
    Клиентам удобно: видят quota, remaining и когда reset, без парсинга
    Retry-After (который есть только на 429).
    """
    response.headers["X-RateLimit-Limit"] = str(limit)
    response.headers["X-RateLimit-Remaining"] = str(result.remaining)
    response.headers["X-RateLimit-Reset"] = str(result.reset_in)


def rate_limit(
    bucket: str,
    limit: int,
    window_seconds: int = 60,
    scope: Literal["ip", "device"] = "ip",
) -> Callable[..., Awaitable[None]]:
    """FastAPI dependency factory for rate limiting.

    Usage:
        _anon_rl = rate_limit("anonymous", limit=10, window_seconds=60, scope="ip")

        @router.post("/anonymous", dependencies=[Depends(_anon_rl)])
        async def anonymous(...):
            ...

    IMPORTANT: create the dependency at module level (not inside the
    decorator argument), otherwise FastAPI will build a new dependency
    object per request and lose caching. Module-level = same object =
    FastAPI's dependency graph behaves correctly.

    Args:
        bucket: logical name of the limit (part of Redis key prefix).
                Use the endpoint name, e.g. "anonymous", "transcribe".
        limit: max requests per window.
        window_seconds: window size, default 60s.
        scope: "ip" reads client IP from scope.state (set by middleware);
               "device" reads device_hash from JWT (dep pulls in verify_jwt).
    """
    if scope == "ip":

        async def ip_dep(
            request: Request,
            response: Response,
            redis: Redis = Depends(get_redis),
        ) -> None:
            client_ip = getattr(request.state, "client_ip", None) or "unknown"
            key = f"{bucket}:ip:{client_ip}"
            limiter = RateLimiter(redis)
            result = await limiter.check(key, limit=limit, window_seconds=window_seconds)
            _apply_rate_limit_headers(response, limit, result)
            if not result.allowed:
                raise RateLimited(retry_after=result.reset_in, scope="ip")

        return ip_dep

    # scope == "device" — зависим от verify_jwt, FastAPI сам его разрешит
    # первым (dependency graph) и кэширует в рамках запроса, так что роутер
    # потом получает то же самое JWTData без повторного декодирования.
    async def device_dep(
        response: Response,
        jwt_data: JWTData = Depends(verify_jwt),
        redis: Redis = Depends(get_redis),
    ) -> None:
        key = f"{bucket}:device:{jwt_data.device_hash}"
        limiter = RateLimiter(redis)
        result = await limiter.check(key, limit=limit, window_seconds=window_seconds)
        _apply_rate_limit_headers(response, limit, result)
        if not result.allowed:
            raise RateLimited(retry_after=result.reset_in, scope="device")

    return device_dep


# --- Upstream service factories ------------------------------------------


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
        models=settings.anthropic_vision_models,
        quota=quota,
    )
