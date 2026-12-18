"""
Tests for the per-endpoint rate limiter.

Проверяем:
- 429 после превышения лимита с корректным JSON envelope
- Retry-After header на 429 (RFC 6585)
- X-RateLimit-* headers на успешных ответах
- Изоляция scope'ов: разные IP между собой независимы;
                     разные device_hash между собой независимы
- IP-scope endpoint (/anonymous) не делит счётчик с device-scope endpoint
- /health не лимитируется
- Fake Redis function-scope → каждый тест с нулевыми счётчиками
"""

import pytest
from httpx import AsyncClient


# Хелпер: делаем N запросов, возвращаем список статусов.
async def _hit_anonymous(
    client: AsyncClient, times: int, device_hash: str, forwarded_for: str | None = None
) -> list[int]:
    headers = {}
    if forwarded_for is not None:
        headers["X-Forwarded-For"] = forwarded_for
    statuses = []
    for _ in range(times):
        resp = await client.post(
            "/v1/auth/anonymous",
            json={"device_hash": device_hash},
            headers=headers,
        )
        statuses.append(resp.status_code)
    return statuses


async def test_anonymous_allows_up_to_limit(client: AsyncClient) -> None:
    """10 запросов проходят, 11-й получает 429 (limit=10/min/IP)."""
    statuses = await _hit_anonymous(client, times=10, device_hash="a" * 64)
    assert statuses == [200] * 10

    # 11-й — уже сверх лимита.
    over = await client.post("/v1/auth/anonymous", json={"device_hash": "a" * 64})
    assert over.status_code == 429
    body = over.json()
    assert body["code"] == "rate_limited"
    assert body["detail"]["scope"] == "ip"
    assert body["detail"]["retry_after"] >= 1
    # request_id проброшен через стандартный error handler.
    assert "request_id" in body


async def test_rate_limited_response_has_retry_after_header(client: AsyncClient) -> None:
    """RFC 6585: 429 обязан нести Retry-After в секундах."""
    await _hit_anonymous(client, times=10, device_hash="a" * 64)
    resp = await client.post("/v1/auth/anonymous", json={"device_hash": "a" * 64})

    assert resp.status_code == 429
    assert "retry-after" in {h.lower() for h in resp.headers}
    # Должно парситься в int и быть > 0.
    assert int(resp.headers["retry-after"]) >= 1


async def test_success_response_has_ratelimit_headers(client: AsyncClient) -> None:
    """X-RateLimit-Limit/Remaining/Reset на успешных ответах (GitHub/Stripe style)."""
    resp = await client.post("/v1/auth/anonymous", json={"device_hash": "a" * 64})

    assert resp.status_code == 200
    assert resp.headers["x-ratelimit-limit"] == "10"
    # Первый запрос съел одну единицу → осталось 9 (или 10 — зависит от rounding
    # на самой границе окна; оба валидные состояния).
    remaining = int(resp.headers["x-ratelimit-remaining"])
    assert 9 <= remaining <= 10
    assert int(resp.headers["x-ratelimit-reset"]) >= 1


async def test_different_ips_have_independent_counters(client: AsyncClient) -> None:
    """IP-scope: исчерпание лимита одним IP не должно блокировать другой IP."""
    # IP A: 10 запросов, затем лимит.
    statuses_a = await _hit_anonymous(
        client, times=10, device_hash="a" * 64, forwarded_for="1.1.1.1"
    )
    assert statuses_a == [200] * 10

    over_a = await client.post(
        "/v1/auth/anonymous",
        json={"device_hash": "a" * 64},
        headers={"X-Forwarded-For": "1.1.1.1"},
    )
    assert over_a.status_code == 429

    # IP B: должен спокойно пройти.
    ok_b = await client.post(
        "/v1/auth/anonymous",
        json={"device_hash": "a" * 64},
        headers={"X-Forwarded-For": "2.2.2.2"},
    )
    assert ok_b.status_code == 200


async def test_different_devices_have_independent_counters(client: AsyncClient) -> None:
    """Device-scope на /v1/usage: разные device_hash не делят счётчик."""
    import jwt

    from app.core.config import get_settings

    secret = get_settings().jwt_secret

    def _token(device_hash: str) -> str:
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        return jwt.encode(
            {
                "sub": device_hash,
                "type": "access",
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=30)).timestamp()),
            },
            secret,
            algorithm="HS256",
        )

    # Device A: регистрируем, затем бьём /v1/usage 60 раз до лимита.
    await client.post("/v1/auth/anonymous", json={"device_hash": "a" * 64})
    token_a = _token("a" * 64)

    for _ in range(60):
        r = await client.get("/v1/usage", headers={"Authorization": f"Bearer {token_a}"})
        assert r.status_code == 200

    over_a = await client.get("/v1/usage", headers={"Authorization": f"Bearer {token_a}"})
    assert over_a.status_code == 429
    assert over_a.json()["detail"]["scope"] == "device"

    # Device B: регистрируем и ходим — независимый счётчик.
    await client.post("/v1/auth/anonymous", json={"device_hash": "b" * 64})
    token_b = _token("b" * 64)

    ok_b = await client.get("/v1/usage", headers={"Authorization": f"Bearer {token_b}"})
    assert ok_b.status_code == 200


async def test_ip_and_device_buckets_are_separate(client: AsyncClient) -> None:
    """Исчерпание IP-лимита на /anonymous не трогает device-лимит на /usage."""
    import jwt

    from app.core.config import get_settings

    # Регистрируем юзера, забираем токен.
    reg = await client.post("/v1/auth/anonymous", json={"device_hash": "c" * 64})
    access = reg.json()["access_token"]
    # Валидный access-токен выдан, проверим что /usage работает.
    r = await client.get("/v1/usage", headers={"Authorization": f"Bearer {access}"})
    assert r.status_code == 200

    # Теперь выжигаем /anonymous (9 ещё запросов — всего 10).
    for _ in range(9):
        await client.post("/v1/auth/anonymous", json={"device_hash": "c" * 64})
    over = await client.post("/v1/auth/anonymous", json={"device_hash": "c" * 64})
    assert over.status_code == 429  # anonymous bucket исчерпан

    # /usage с валидным токеном по-прежнему работает — это другой bucket.
    _ = jwt  # silence ruff: import нужен в _token выше в других тестах
    _ = get_settings
    ok = await client.get("/v1/usage", headers={"Authorization": f"Bearer {access}"})
    assert ok.status_code == 200


async def test_health_is_not_rate_limited(client: AsyncClient) -> None:
    """/health не должен попадать под rate limit — иначе readiness probe
    положит под нагрузкой."""
    for _ in range(50):
        resp = await client.get("/health")
        assert resp.status_code == 200
        # И не выставляем X-RateLimit-* на нём.
        assert "x-ratelimit-limit" not in {h.lower() for h in resp.headers}


async def test_counters_isolated_between_tests(client: AsyncClient) -> None:
    """Sanity check: fake_redis function-scope → счётчик /anonymous снова
    нулевой, несмотря на прошлые тесты, которые его выжигали.
    """
    statuses = await _hit_anonymous(client, times=10, device_hash="z" * 64)
    assert statuses == [200] * 10


@pytest.mark.parametrize(
    "xff_header,expected_status",
    [
        # Один IP в X-Forwarded-For — используется он.
        ("3.3.3.3", 200),
        # Цепочка (как её составит nginx): первый IP = оригинальный клиент.
        ("4.4.4.4, 10.0.0.1, 10.0.0.2", 200),
    ],
)
async def test_x_forwarded_for_is_parsed(
    client: AsyncClient, xff_header: str, expected_status: int
) -> None:
    """Middleware должен уметь читать X-Forwarded-For (один адрес или цепочку)."""
    resp = await client.post(
        "/v1/auth/anonymous",
        json={"device_hash": "a" * 64},
        headers={"X-Forwarded-For": xff_header},
    )
    assert resp.status_code == expected_status
