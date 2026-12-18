import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients import anthropic_claude
from app.models.quota import Quota
from app.models.user import User
from app.services.quota import current_period_key

CLAUDE_URL = "https://api.anthropic.com/v1/messages"
TEST_DEVICE_HASH = "b" * 64

# Minimal PNG signature (8 bytes) + padding so the buffer reaches the 12-byte
# minimum required by _detect_media_type. Claude is mocked via respx, so
# these don't have to be a real image.
VALID_PNG_BYTES = b"\x89PNG\r\n\x1a\nIEND"

# 16 zero bytes — matches no supported magic-bytes signature.
UNSUPPORTED_BYTES = b"\x00" * 16

CLAUDE_OK_RESPONSE = {"content": [{"type": "text", "text": "# Heading\n\nextracted body"}]}


@pytest.fixture
async def auth_token(client: AsyncClient) -> str:
    """Регистрируем анонимного юзера, возвращаем access-токен."""
    resp = await client.post(
        "/v1/auth/anonymous",
        json={"device_hash": TEST_DEVICE_HASH},
    )
    assert resp.status_code == 200
    return resp.json()["access_token"]


@pytest.fixture(autouse=True)
def _skip_retry_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Убираем экспоненциальные паузы tenacity — иначе тест retry-статусов
    спал бы ~3 секунды. Логика ретраев (3 попытки) остаётся та же.
    """
    from tenacity import wait_none

    monkeypatch.setattr(anthropic_claude._send_request.retry, "wait", wait_none())


async def test_vision_scan_happy_path(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_token: str,
) -> None:
    """Valid image + Claude 200 → клиент получает text; квота +1 скан."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, json=CLAUDE_OK_RESPONSE)
        )

        resp = await client.post(
            "/v1/vision/scan",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"image": ("test.png", VALID_PNG_BYTES, "image/png")},
        )

    assert resp.status_code == 200
    assert resp.json() == {"text": "# Heading\n\nextracted body"}
    assert route.call_count == 1

    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    quota = await db_session.scalar(
        select(Quota).where(
            Quota.user_id == user.id,
            Quota.period_key == current_period_key(),
        )
    )
    assert quota is not None
    assert quota.image_used == 1


async def test_vision_scan_quota_exceeded(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_token: str,
) -> None:
    """Pre-filled quota at limit → 429, Claude never touched."""
    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    db_session.add(
        Quota(
            user_id=user.id,
            period_key=current_period_key(),
            voice_quota=10,
            voice_used=0,
            image_quota=5,
            image_used=5,
        )
    )
    await db_session.flush()

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, json=CLAUDE_OK_RESPONSE)
        )

        resp = await client.post(
            "/v1/vision/scan",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"image": ("test.png", VALID_PNG_BYTES, "image/png")},
        )

    assert resp.status_code == 429
    assert resp.json()["code"] == "quota_exceeded"
    assert route.call_count == 0


async def test_vision_scan_upstream_5xx_rollback(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_token: str,
) -> None:
    """Claude 503 все 3 попытки → 502; квота откатывается в 0."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(503, text="Service unavailable")
        )

        resp = await client.post(
            "/v1/vision/scan",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"image": ("test.png", VALID_PNG_BYTES, "image/png")},
        )

    assert resp.status_code == 502
    assert resp.json()["code"] == "vision_failed"
    assert route.call_count == 3

    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    quota = await db_session.scalar(
        select(Quota).where(
            Quota.user_id == user.id,
            Quota.period_key == current_period_key(),
        )
    )
    assert quota is not None
    assert quota.image_used == 0  # reserve 1 → rollback -1 → 0


async def test_vision_scan_upstream_4xx_no_rollback(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_token: str,
) -> None:
    """Claude 400 → 400 клиенту, НЕ ретраим; квота остаётся списанной."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(return_value=httpx.Response(400, text="bad image"))

        resp = await client.post(
            "/v1/vision/scan",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"image": ("test.png", VALID_PNG_BYTES, "image/png")},
        )

    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_image"
    assert route.call_count == 1

    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    quota = await db_session.scalar(
        select(Quota).where(
            Quota.user_id == user.id,
            Quota.period_key == current_period_key(),
        )
    )
    assert quota is not None
    assert quota.image_used == 1  # НЕ откатили — плата за битый ввод


async def test_vision_scan_image_too_large(
    client: AsyncClient,
    auth_token: str,
) -> None:
    """File > 3.5 MB → 413, Claude не зовётся."""
    big_bytes = VALID_PNG_BYTES + b"x" * (4 * 1024 * 1024)

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, json=CLAUDE_OK_RESPONSE)
        )

        resp = await client.post(
            "/v1/vision/scan",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"image": ("big.png", big_bytes, "image/png")},
        )

    assert resp.status_code == 413
    assert resp.json()["code"] == "image_too_large"
    assert route.call_count == 0


async def test_vision_scan_empty_image(
    client: AsyncClient,
    auth_token: str,
) -> None:
    """Empty file → 400 invalid_image, Claude не зовётся."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, json=CLAUDE_OK_RESPONSE)
        )

        resp = await client.post(
            "/v1/vision/scan",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"image": ("empty.png", b"", "image/png")},
        )

    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_image"
    assert route.call_count == 0


async def test_vision_scan_unsupported_format(
    client: AsyncClient,
    auth_token: str,
) -> None:
    """Байты не из whitelist (не JPEG/PNG/GIF/WEBP) → 400 invalid_image."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, json=CLAUDE_OK_RESPONSE)
        )

        resp = await client.post(
            "/v1/vision/scan",
            headers={"Authorization": f"Bearer {auth_token}"},
            # Content-Type клиент может соврать, что это png — но magic bytes не те,
            # и сервис это ловит.
            files={"image": ("fake.png", UNSUPPORTED_BYTES, "image/png")},
        )

    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_image"
    assert route.call_count == 0


async def test_vision_scan_unauthenticated(client: AsyncClient) -> None:
    """Без Authorization-заголовка — 401 от HTTPBearer."""
    resp = await client.post(
        "/v1/vision/scan",
        files={"image": ("test.png", VALID_PNG_BYTES, "image/png")},
    )

    assert resp.status_code == 401
