from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    JWTData,
    get_quota_service,
    get_user_service,
    rate_limit,
    verify_jwt,
)
from app.db.session import get_session
from app.schemas.usage import QuotaPair, UsageOut
from app.services.quota import QuotaService
from app.services.user import UserService

router = APIRouter(prefix="/v1/usage", tags=["usage"])

# 60/min/device — read-only endpoint, iOS-клиент может дёргать его при
# каждом открытии экрана; лимит щедрее, чем на write-endpoints.
_usage_rl = rate_limit("usage", limit=60, window_seconds=60, scope="device")


@router.get("", response_model=UsageOut, dependencies=[Depends(_usage_rl)])
async def read_usage(
    session: AsyncSession = Depends(get_session),
    jwt_data: JWTData = Depends(verify_jwt),
    user_service: UserService = Depends(get_user_service),
    quota_service: QuotaService = Depends(get_quota_service),
) -> UsageOut:
    """
    Returns the authenticated user's quota usage for the current period.
    If the user has no quota row yet (new account or new month), responds
    with zeros and the free-tier defaults.
    """
    user = await user_service.get_or_create_user(jwt_data.device_hash)
    snapshot = await quota_service.get_usage(user.id)

    # Commit: get_or_create_user may have INSERTed a new user if this is
    # the first authenticated call. Without commit the row rolls back and
    # the next /v1/usage request creates a duplicate — until the unique
    # constraint catches it.
    await session.commit()

    return UsageOut(
        tier=snapshot.tier,
        voice=QuotaPair(used=snapshot.voice_used, quota=snapshot.voice_quota),
        image=QuotaPair(used=snapshot.image_used, quota=snapshot.image_quota),
    )
