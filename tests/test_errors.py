from collections.abc import AsyncGenerator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.errors import QuotaExceeded, register_error_handlers


@pytest.fixture
async def error_client() -> AsyncGenerator[AsyncClient]:
    test_app = FastAPI()
    register_error_handlers(test_app)

    @test_app.get("/boom")
    async def boom() -> None:
        raise QuotaExceeded("voice limit reached", limit=10, tier="free")

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        yield ac


async def test_app_error_becomes_structured_json(error_client: AsyncClient) -> None:
    response = await error_client.get("/boom")
    body = response.json()

    assert response.status_code == 429
    assert body["code"] == "quota_exceeded"
    assert body["message"] == "voice limit reached"
    assert body["detail"] == {"limit": 10, "tier": "free"}
