import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.quota import Quota
from app.models.user import User
from app.services.quota import current_period_key

TEST_DEVICE_HASH = "a" * 64


@pytest.fixture
async def auth_token(client: AsyncClient) -> str:
    """Register an anonymous user, return an access token."""
    resp = await client.post(
        "/v1/auth/anonymous",
        json={"device_hash": TEST_DEVICE_HASH},
    )
    assert resp.status_code == 200
    return resp.json()["access_token"]


async def test_usage_rejects_invalid_token(client: AsyncClient) -> None:
    """Endpoint is behind verify_jwt: a bad token is refused with 401."""
    resp = await client.get(
        "/v1/usage",
        headers={"Authorization": "Bearer not-a-real-token"},
    )
    assert resp.status_code == 401


async def test_usage_new_user_returns_defaults(client: AsyncClient, auth_token: str) -> None:
    """Freshly created user has no Quota row — expect zeros and free defaults."""
    resp = await client.get(
        "/v1/usage",
        headers={"Authorization": f"Bearer {auth_token}"},
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "tier": "free",
        "voice": {"used": 0, "quota": 10},
        "image": {"used": 0, "quota": 5},
    }


async def test_usage_returns_actual_quota_with_asymmetric_values(
    client: AsyncClient, db_session: AsyncSession, auth_token: str
) -> None:
    """
    Pre-seed Quota with asymmetric voice/image values to catch field-swap
    bugs anywhere in the service → schema mapping chain.
    """
    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    db_session.add(
        Quota(
            user_id=user.id,
            period_key=current_period_key(),
            voice_quota=10,
            voice_used=7,
            image_quota=5,
            image_used=2,
        )
    )
    await db_session.flush()

    resp = await client.get(
        "/v1/usage",
        headers={"Authorization": f"Bearer {auth_token}"},
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "tier": "free",
        "voice": {"used": 7, "quota": 10},
        "image": {"used": 2, "quota": 5},
    }


async def test_usage_ignores_other_periods(
    client: AsyncClient, db_session: AsyncSession, auth_token: str
) -> None:
    """A Quota row for a different period_key must not leak into current usage."""
    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    db_session.add(
        Quota(
            user_id=user.id,
            period_key="2020-01",  # ancient period, never current
            voice_quota=10,
            voice_used=9,
            image_quota=5,
            image_used=4,
        )
    )
    await db_session.flush()

    resp = await client.get(
        "/v1/usage",
        headers={"Authorization": f"Bearer {auth_token}"},
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "tier": "free",
        "voice": {"used": 0, "quota": 10},
        "image": {"used": 0, "quota": 5},
    }
