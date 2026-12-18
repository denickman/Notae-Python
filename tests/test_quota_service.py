import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import QuotaExceeded
from app.models.quota import Quota, UsageLog
from app.models.user import User
from app.services.quota import QuotaService, current_period_key


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    user = User(device_hash="a" * 64)
    db_session.add(user)
    await db_session.flush()
    return user


@pytest.fixture
def quota_service(db_session: AsyncSession) -> QuotaService:
    return QuotaService(db_session)


async def test_reserve_creates_quota_on_first_call(
    db_session: AsyncSession, quota_service: QuotaService, user: User
) -> None:
    await quota_service.reserve(user.id, "whisper", 3)

    quota = await db_session.scalar(select(Quota).where(Quota.user_id == user.id))
    assert quota is not None
    assert quota.period_key == current_period_key()
    assert quota.voice_used == 3
    assert quota.voice_quota == 10
    assert quota.image_used == 0


async def test_reserve_increments_existing_quota(
    db_session: AsyncSession, quota_service: QuotaService, user: User
) -> None:
    await quota_service.reserve(user.id, "whisper", 4)
    await quota_service.reserve(user.id, "whisper", 2)

    quota = await db_session.scalar(select(Quota).where(Quota.user_id == user.id))
    assert quota.voice_used == 6


async def test_reserve_raises_when_limit_exceeded(quota_service: QuotaService, user: User) -> None:
    await quota_service.reserve(user.id, "whisper", 10)  # ровно в лимит — ok

    with pytest.raises(QuotaExceeded):
        await quota_service.reserve(user.id, "whisper", 1)


async def test_reserve_whisper_and_claude_are_independent(
    db_session: AsyncSession, quota_service: QuotaService, user: User
) -> None:
    await quota_service.reserve(user.id, "whisper", 10)  # whisper забит
    await quota_service.reserve(user.id, "claude", 3)  # claude должен пройти

    quota = await db_session.scalar(select(Quota).where(Quota.user_id == user.id))
    assert quota.voice_used == 10
    assert quota.image_used == 3


async def test_commit_writes_usage_log(
    db_session: AsyncSession, quota_service: QuotaService, user: User
) -> None:
    await quota_service.reserve(user.id, "whisper", 2)
    await quota_service.commit(user.id, "whisper", 2)
    await db_session.flush()

    logs = (await db_session.scalars(select(UsageLog).where(UsageLog.user_id == user.id))).all()
    assert len(logs) == 1
    assert logs[0].service == "whisper"
    assert logs[0].amount == 2


async def test_rollback_decrements_used(
    db_session: AsyncSession, quota_service: QuotaService, user: User
) -> None:
    await quota_service.reserve(user.id, "whisper", 5)
    await quota_service.rollback(user.id, "whisper", 5)

    quota = await db_session.scalar(select(Quota).where(Quota.user_id == user.id))
    assert quota.voice_used == 0


async def test_rollback_does_not_go_below_zero(
    db_session: AsyncSession, quota_service: QuotaService, user: User
) -> None:
    await quota_service.reserve(user.id, "whisper", 2)
    await quota_service.rollback(user.id, "whisper", 100)  # больше чем было

    quota = await db_session.scalar(select(Quota).where(Quota.user_id == user.id))
    assert quota.voice_used == 0


async def test_reserve_unknown_service_raises(quota_service: QuotaService, user: User) -> None:
    with pytest.raises(ValueError):
        await quota_service.reserve(user.id, "unknown", 1)


async def test_reserve_rejects_first_call_over_whisper_limit(
    quota_service: QuotaService, user: User
) -> None:
    # На пустой quotas первый INSERT должен поймать превышение лимита,
    # а не тихо пройти мимо WHERE в ON CONFLICT.
    with pytest.raises(QuotaExceeded):
        await quota_service.reserve(user.id, "whisper", 11)


async def test_reserve_rejects_first_call_over_claude_limit(
    quota_service: QuotaService, user: User
) -> None:
    with pytest.raises(QuotaExceeded):
        await quota_service.reserve(user.id, "claude", 6)
