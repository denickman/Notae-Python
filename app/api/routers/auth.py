from datetime import UTC, datetime, timedelta

import jwt
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user_service, rate_limit
from app.core.config import Settings, get_settings
from app.core.errors import Unauthenticated
from app.core.logging import device_hash_var
from app.db.session import get_session
from app.schemas.auth import AnonymousIn, RefreshIn, TokenPair
from app.services.user import UserService

router = APIRouter(prefix="/v1/auth", tags=["auth"])

# Rate limits — объявляем на уровне модуля, иначе FastAPI будет пересоздавать
# dependency каждый вызов и ломать свой же кэш.
#
# /anonymous:   10/min/IP — защита от массового создания аккаунтов с одного IP.
# /refresh:     30/min/IP — defence-in-depth поверх подписи JWT: даже если
#                           токен утёк, 30 попыток в минуту — потолок.
_anonymous_rl = rate_limit("anonymous", limit=10, window_seconds=60, scope="ip")
_refresh_rl = rate_limit("refresh", limit=30, window_seconds=60, scope="ip")


def _create_token(device_hash: str, token_type: str, ttl: timedelta, secret: str) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": device_hash,
        "type": token_type,
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def _decode_refresh_token(token: str, secret: str) -> str:
    """Decode a refresh JWT and return its `sub` (device_hash).

    Raises Unauthenticated on any failure (bad signature, expired, wrong
    type, missing/invalid sub).

    AppError (not HTTPException) on purpose: per architecture invariant,
    HTTPException lives only in verify_jwt, which reads the Authorization
    header. /refresh takes the token from the request body, so it goes
    through the AppError path like the rest of business logic — the
    central handler in app/core/errors.py converts it to the standard
    JSON envelope with request_id.
    """
    try:
        payload = jwt.decode(token, secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise Unauthenticated("Invalid refresh token") from None

    if payload.get("type") != "refresh":
        raise Unauthenticated("Wrong token type")

    device_hash = payload.get("sub")
    if not isinstance(device_hash, str) or not device_hash:
        raise Unauthenticated("Invalid refresh token payload")

    return device_hash


@router.post(
    "/anonymous",
    response_model=TokenPair,
    dependencies=[Depends(_anonymous_rl)],
)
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


@router.post(
    "/refresh",
    response_model=TokenPair,
    dependencies=[Depends(_refresh_rl)],
)
async def refresh(
    body: RefreshIn,
    settings: Settings = Depends(get_settings),
    user_service: UserService = Depends(get_user_service),
) -> TokenPair:
    """Issue a fresh access token from a valid refresh token.

    Design note — re-issue, not rotation:
    The server returns a brand-new access token but the SAME refresh token
    the client sent. Proper OAuth2-style rotation (new refresh + invalidate
    old) requires a revocation table (e.g. refresh_tokens.revoked_at or
    token-family tracking) to detect replay. Without that table, "rotating"
    the refresh is decorative — the old refresh keeps working until its
    natural TTL anyway, so the attacker is no worse off. Deferred until
    revocation infra lands; keeping it out of scope here is an informed
    choice, not an omission.
    """
    device_hash = _decode_refresh_token(body.refresh_token, settings.jwt_secret)

    # Guard against refresh-after-delete: a cryptographically valid JWT whose
    # user no longer exists must not mint new tokens. Single indexed SELECT.
    await user_service.get_user(device_hash)

    # Mirror verify_jwt: now that both the JWT and the user are confirmed
    # valid, expose device_hash to the logging ContextVar so the access-log
    # line produced by middleware carries it.
    device_hash_var.set(device_hash)

    access = _create_token(device_hash, "access", timedelta(minutes=30), settings.jwt_secret)

    # Re-issue only — see docstring above.
    return TokenPair(access_token=access, refresh_token=body.refresh_token)
