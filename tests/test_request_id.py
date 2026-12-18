"""
Tests for RequestContextMiddleware and request_id propagation.
"""

import re

import pytest
from httpx import AsyncClient

from app.core.errors import QuotaExceeded
from app.main import app

_UUID4_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


async def test_request_id_generated_when_absent(client: AsyncClient) -> None:
    """Без входящего X-Request-ID middleware генерирует uuid4 и кладёт в response."""
    response = await client.get("/health")

    assert response.status_code == 200
    rid = response.headers.get("X-Request-ID")
    assert rid is not None
    assert _UUID4_PATTERN.match(rid), f"expected uuid4, got {rid!r}"


async def test_request_id_propagated_when_valid(client: AsyncClient) -> None:
    """Валидный входящий X-Request-ID возвращается как есть."""
    response = await client.get("/health", headers={"X-Request-ID": "trace-abc-123"})

    assert response.status_code == 200
    assert response.headers.get("X-Request-ID") == "trace-abc-123"


@pytest.mark.parametrize(
    "bad_header",
    [
        "has spaces",  # пробел запрещён
        "has/slashes",  # слэш запрещён
        "contains!bang",  # спецсимволы
        "x" * 65,  # длиннее 64
        "",  # пустой
    ],
)
async def test_request_id_replaced_when_invalid(client: AsyncClient, bad_header: str) -> None:
    """Невалидный X-Request-ID молча заменяется на uuid4, 400 не возвращаем."""
    response = await client.get("/health", headers={"X-Request-ID": bad_header})

    assert response.status_code == 200
    rid = response.headers.get("X-Request-ID")
    assert rid is not None
    assert rid != bad_header
    assert _UUID4_PATTERN.match(rid)


async def test_app_error_body_contains_request_id(client: AsyncClient) -> None:
    """В ответе AppError поле request_id присутствует в теле (для багрепортов)."""

    async def _raise_quota_exceeded() -> None:
        raise QuotaExceeded("ran out of credits")

    # Добавляем временный роут, который гарантированно кинет AppError.
    # Делаем так, а не через mock существующего эндпоинта, чтобы не завязываться
    # на бизнес-логику — тестируем контракт middleware + error handler.
    app.add_api_route("/__test_app_error", _raise_quota_exceeded, methods=["GET"])
    try:
        response = await client.get("/__test_app_error", headers={"X-Request-ID": "err-trace-42"})
    finally:
        app.router.routes = [
            r for r in app.router.routes if getattr(r, "path", None) != "/__test_app_error"
        ]

    assert response.status_code == 429
    body = response.json()
    assert body["code"] == "quota_exceeded"
    assert body["message"] == "ran out of credits"
    assert body["request_id"] == "err-trace-42"
    # В response header тоже уехало
    assert response.headers.get("X-Request-ID") == "err-trace-42"


async def test_request_id_unique_per_request(client: AsyncClient) -> None:
    """Разные запросы без X-Request-ID получают разные uuid4 (ContextVar не течёт)."""
    r1 = await client.get("/health")
    r2 = await client.get("/health")

    rid1 = r1.headers.get("X-Request-ID")
    rid2 = r2.headers.get("X-Request-ID")

    assert rid1 and rid2
    assert rid1 != rid2
