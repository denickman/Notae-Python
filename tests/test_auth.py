from httpx import AsyncClient


async def test_anonymous_returns_token_pair(client: AsyncClient) -> None:
    response = await client.post("/v1/auth/anonymous", json={"device_hash": "a" * 64})
    body = response.json()

    assert response.status_code == 200
    assert body["token_type"] == "bearer"
    assert body["access_token"]


async def test_anonymous_rejects_short_device_hash(client: AsyncClient) -> None:
    response = await client.post("/v1/auth/anonymous", json={"device_hash": "short"})

    assert response.status_code == 422
