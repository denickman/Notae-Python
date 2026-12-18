import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients import openai_whisper
from app.models.quota import Quota
from app.models.user import User
from app.services import whisper as whisper_module
from app.services.quota import current_period_key

WHISPER_URL = "https://api.openai.com/v1/audio/transcriptions"
TEST_DEVICE_HASH = "a" * 64


@pytest.fixture
async def auth_token(client: AsyncClient) -> str:
    """Регистрируем анонимного юзера, возвращаем access-токен."""
    resp = await client.post(
        "/v1/auth/anonymous",
        json={"device_hash": TEST_DEVICE_HASH},
    )
    assert resp.status_code == 200
    return resp.json()["access_token"]


@pytest.fixture
def fake_probe(monkeypatch: pytest.MonkeyPatch) -> dict:
    """
    Подменяет _probe_duration_seconds на контролируемую фейковую функцию.
    Тесту не нужен реальный ffmpeg и реальный аудио-файл.
    Тест меняет state['value'], следующий вызов увидит новую длительность.
    """
    state = {"value": 45.0}  # default: 45 sec → 1 minute

    async def _fake(_path: str) -> float:
        return state["value"]

    monkeypatch.setattr(whisper_module, "_probe_duration_seconds", _fake)
    return state


@pytest.fixture(autouse=True)
def _skip_retry_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Убираем экспоненциальные паузы tenacity — иначе тест 5xx-ретраев
    спал бы ~3 секунды. Логика ретраев (3 попытки) остаётся та же.
    """
    from tenacity import wait_none

    monkeypatch.setattr(openai_whisper._send_request.retry, "wait", wait_none())


async def test_transcribe_happy_path(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_token: str,
    fake_probe: dict,
) -> None:
    """Valid audio + Whisper 200 → клиент получает text; квота +1 минута."""
    fake_probe["value"] = 45.0

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(WHISPER_URL).mock(
            return_value=httpx.Response(200, json={"text": "hello world"})
        )

        resp = await client.post(
            "/v1/transcribe",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"audio": ("test.m4a", b"fake-audio-bytes", "audio/mp4")},
        )

    assert resp.status_code == 200
    assert resp.json() == {"text": "hello world"}
    assert route.call_count == 1

    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    quota = await db_session.scalar(
        select(Quota).where(
            Quota.user_id == user.id,
            Quota.period_key == current_period_key(),
        )
    )
    assert quota is not None
    assert quota.voice_used == 1


async def test_transcribe_quota_exceeded(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_token: str,
    fake_probe: dict,
) -> None:
    """Pre-filled quota at limit → 429, Whisper never touched."""
    fake_probe["value"] = 30.0

    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    db_session.add(
        Quota(
            user_id=user.id,
            period_key=current_period_key(),
            voice_quota=10,
            voice_used=10,
            image_quota=5,
            image_used=0,
        )
    )
    await db_session.flush()

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(WHISPER_URL).mock(
            return_value=httpx.Response(200, json={"text": "should not reach"})
        )

        resp = await client.post(
            "/v1/transcribe",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"audio": ("test.m4a", b"bytes", "audio/mp4")},
        )

    assert resp.status_code == 429
    assert resp.json()["code"] == "quota_exceeded"
    assert route.call_count == 0


async def test_transcribe_upstream_5xx_rollback(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_token: str,
    fake_probe: dict,
) -> None:
    """Whisper 503 все 3 попытки → 502; квота откатывается в 0."""
    fake_probe["value"] = 90.0  # 90 sec → 2 minutes

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(WHISPER_URL).mock(
            return_value=httpx.Response(503, text="Service unavailable")
        )

        resp = await client.post(
            "/v1/transcribe",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"audio": ("test.m4a", b"bytes", "audio/mp4")},
        )

    assert resp.status_code == 502
    assert resp.json()["code"] == "transcription_failed"
    assert route.call_count == 3  # tenacity: 3 попытки

    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    quota = await db_session.scalar(
        select(Quota).where(
            Quota.user_id == user.id,
            Quota.period_key == current_period_key(),
        )
    )
    assert quota is not None
    assert quota.voice_used == 0  # reserve 2 → rollback -2 → 0


async def test_transcribe_upstream_4xx_no_rollback(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_token: str,
    fake_probe: dict,
) -> None:
    """Whisper 400 → 400 клиенту, НЕ ретраим; квота остаётся списанной."""
    fake_probe["value"] = 90.0  # 90 sec → 2 minutes

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(WHISPER_URL).mock(
            return_value=httpx.Response(400, text="invalid audio format")
        )

        resp = await client.post(
            "/v1/transcribe",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"audio": ("test.m4a", b"bytes", "audio/mp4")},
        )

    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_audio"
    assert route.call_count == 1  # 4xx не ретраим

    user = await db_session.scalar(select(User).where(User.device_hash == TEST_DEVICE_HASH))
    quota = await db_session.scalar(
        select(Quota).where(
            Quota.user_id == user.id,
            Quota.period_key == current_period_key(),
        )
    )
    assert quota is not None
    assert quota.voice_used == 2  # НЕ откатили — плата за битый ввод


async def test_transcribe_audio_too_large(
    client: AsyncClient,
    auth_token: str,
    fake_probe: dict,
) -> None:
    """File > 25 MB → 413, Whisper не зовётся."""
    big_bytes = b"x" * (26 * 1024 * 1024)

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(WHISPER_URL).mock(return_value=httpx.Response(200, json={"text": "nope"}))

        resp = await client.post(
            "/v1/transcribe",
            headers={"Authorization": f"Bearer {auth_token}"},
            files={"audio": ("test.m4a", big_bytes, "audio/mp4")},
        )

    assert resp.status_code == 413
    assert resp.json()["code"] == "audio_too_large"
    assert route.call_count == 0
