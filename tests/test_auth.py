from datetime import UTC, datetime, timedelta

import jwt
from httpx import AsyncClient

from app.core.config import get_settings


async def test_anonymous_returns_token_pair(client: AsyncClient) -> None:
    response = await client.post("/v1/auth/anonymous", json={"device_hash": "a" * 64})
    body = response.json()

    assert response.status_code == 200
    assert body["token_type"] == "bearer"
    assert body["access_token"]


async def test_anonymous_rejects_short_device_hash(client: AsyncClient) -> None:
    response = await client.post("/v1/auth/anonymous", json={"device_hash": "short"})

    assert response.status_code == 422


async def test_refresh_returns_new_access_and_same_refresh(client: AsyncClient) -> None:
    anon = await client.post("/v1/auth/anonymous", json={"device_hash": "a" * 64})
    original_refresh = anon.json()["refresh_token"]

    response = await client.post("/v1/auth/refresh", json={"refresh_token": original_refresh})
    body = response.json()

    assert response.status_code == 200
    assert body["token_type"] == "bearer"
    assert body["access_token"]
    # Re-issue (not rotation): server returns the SAME refresh the client sent.
    assert body["refresh_token"] == original_refresh

    # The new access token must be a valid, access-typed JWT for this user.
    decoded = jwt.decode(body["access_token"], get_settings().jwt_secret, algorithms=["HS256"])
    assert decoded["type"] == "access"
    assert decoded["sub"] == "a" * 64


async def test_refresh_rejects_access_token(client: AsyncClient) -> None:
    # Handing an access token to /refresh must be rejected — the type claim
    # exists precisely to prevent this confusion.
    anon = await client.post("/v1/auth/anonymous", json={"device_hash": "b" * 64})
    access_token = anon.json()["access_token"]

    response = await client.post("/v1/auth/refresh", json={"refresh_token": access_token})

    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


async def test_refresh_rejects_expired_token(client: AsyncClient) -> None:
    secret = get_settings().jwt_secret
    now = datetime.now(UTC)
    expired = jwt.encode(
        {
            "sub": "c" * 64,
            "type": "refresh",
            "iat": int((now - timedelta(days=60)).timestamp()),
            "exp": int((now - timedelta(days=30)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )

    response = await client.post("/v1/auth/refresh", json={"refresh_token": expired})

    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


async def test_refresh_rejects_invalid_signature(client: AsyncClient) -> None:
    # Signed with a different secret → signature verification fails inside
    # jwt.decode and we turn that into a generic 401.
    now = datetime.now(UTC)
    bad_sig = jwt.encode(
        {
            "sub": "d" * 64,
            "type": "refresh",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(days=30)).timestamp()),
        },
        "not-the-real-secret-abcdef0123456789",
        algorithm="HS256",
    )

    response = await client.post("/v1/auth/refresh", json={"refresh_token": bad_sig})

    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


async def test_refresh_rejects_missing_sub(client: AsyncClient) -> None:
    # Valid signature + correct type, but no `sub` claim → payload is unusable.
    secret = get_settings().jwt_secret
    now = datetime.now(UTC)
    no_sub = jwt.encode(
        {
            "type": "refresh",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(days=30)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )

    response = await client.post("/v1/auth/refresh", json={"refresh_token": no_sub})

    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


async def test_refresh_rejects_unknown_user(client: AsyncClient) -> None:
    # Cryptographically valid refresh JWT, but no user row with this
    # device_hash exists (simulates refresh-after-delete). Guard added in
    # UserService.get_user must turn this into a 401.
    secret = get_settings().jwt_secret
    now = datetime.now(UTC)
    orphan = jwt.encode(
        {
            "sub": "e" * 64,
            "type": "refresh",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(days=30)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )

    response = await client.post("/v1/auth/refresh", json={"refresh_token": orphan})

    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


async def test_refresh_rejects_empty_body(client: AsyncClient) -> None:
    # Pydantic guard: min_length=1 on refresh_token → 422 before business logic.
    response = await client.post("/v1/auth/refresh", json={"refresh_token": ""})

    assert response.status_code == 422
