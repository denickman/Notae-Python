import base64
import json

import httpx
import pytest
import respx

from app.clients import anthropic_claude
from app.core.errors import InvalidImage, VisionFailed

CLAUDE_URL = "https://api.anthropic.com/v1/messages"
FAKE_API_KEY = "sk-ant-test-key"
FAKE_API_VERSION = "2023-06-01"
FAKE_MODEL = "claude-sonnet-5-5"
FAKE_MODELS_CHAIN = [
    "claude-sonnet-5-5",
    "claude-sonnet-4-5-20250929",
    "claude-haiku-4-5-20251001",
    "claude-3-5-haiku-20241022",
]
FAKE_IMAGE_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"
FAKE_MEDIA_TYPE = "image/png"

# Anthropic's documented shape for "model does not exist" — this is the
# only 404 body that triggers fallback. Any other 404 body falls through
# to InvalidImage (same as regular 4xx).
NOT_FOUND_ERROR_BODY = {
    "type": "error",
    "error": {
        "type": "not_found_error",
        "message": "model: fake-model-id not found",
    },
}


@pytest.fixture(autouse=True)
def _skip_retry_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Убираем экспоненциальные паузы tenacity — иначе тест retry-статусов
    спал бы ~3 секунды. Логика ретраев (3 попытки) остаётся та же."""
    from tenacity import wait_none

    monkeypatch.setattr(anthropic_claude._send_request.retry, "wait", wait_none())


async def _call(
    http_client: httpx.AsyncClient,
    *,
    models: list[str] | None = None,
) -> str:
    """Shortcut for scan_image() with sensible test defaults.

    `models` defaults to a single-element chain [FAKE_MODEL] — matches
    pre-fallback test behaviour so existing assertions keep passing.
    """
    return await anthropic_claude.scan_image(
        http_client=http_client,
        api_key=FAKE_API_KEY,
        api_version=FAKE_API_VERSION,
        models=models if models is not None else [FAKE_MODEL],
        image_bytes=FAKE_IMAGE_BYTES,
        media_type=FAKE_MEDIA_TYPE,
    )


# --- Baseline behaviour (single-model chain) -------------------------------


async def test_scan_image_happy_path(http_client: httpx.AsyncClient) -> None:
    """Valid image + Claude 200 → extracted markdown text."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": "# Heading\n\nextracted body"}],
                },
            )
        )
        text = await _call(http_client)

    assert text == "# Heading\n\nextracted body"
    assert route.call_count == 1


async def test_scan_image_sends_base64_payload_and_required_headers(
    http_client: httpx.AsyncClient,
) -> None:
    """Проверяем, что клиент правильно собирает тело запроса и заголовки."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]})
        )
        await _call(http_client)

    request = route.calls[0].request
    assert request.headers["x-api-key"] == FAKE_API_KEY
    assert request.headers["anthropic-version"] == FAKE_API_VERSION

    body = json.loads(request.content)
    assert body["model"] == FAKE_MODEL
    assert body["max_tokens"] > 0

    image_block = body["messages"][0]["content"][0]
    assert image_block["type"] == "image"
    assert image_block["source"]["type"] == "base64"
    assert image_block["source"]["media_type"] == FAKE_MEDIA_TYPE
    decoded = base64.standard_b64decode(image_block["source"]["data"])
    assert decoded == FAKE_IMAGE_BYTES

    text_block = body["messages"][0]["content"][1]
    assert text_block["type"] == "text"
    assert text_block["text"]


@pytest.mark.parametrize("retryable_status", [429, 500, 502, 503, 504, 529])
async def test_scan_image_retryable_statuses_retry_three_times(
    http_client: httpx.AsyncClient, retryable_status: int
) -> None:
    """Все retryable-статусы пробуются ровно 3 раза, потом VisionFailed."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(retryable_status, text="upstream error")
        )
        with pytest.raises(VisionFailed) as exc_info:
            await _call(http_client)

    assert route.call_count == 3
    assert exc_info.value.detail.get("upstream_status") == retryable_status


async def test_scan_image_4xx_does_not_retry(http_client: httpx.AsyncClient) -> None:
    """4xx не ретраим: один вызов, InvalidImage клиенту."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(return_value=httpx.Response(400, text="bad image"))
        with pytest.raises(InvalidImage):
            await _call(http_client)

    assert route.call_count == 1


async def test_scan_image_non_json_response_fails_as_vision_failed(
    http_client: httpx.AsyncClient,
) -> None:
    """2xx с невалидным JSON → VisionFailed."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, text="<html>upstream broken</html>")
        )
        with pytest.raises(VisionFailed):
            await _call(http_client)


async def test_scan_image_missing_content_fails_as_vision_failed(
    http_client: httpx.AsyncClient,
) -> None:
    """2xx без поля content → VisionFailed."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, json={"id": "msg_x", "role": "assistant"})
        )
        with pytest.raises(VisionFailed):
            await _call(http_client)


# --- Model chain fallback --------------------------------------------------


async def test_scan_image_happy_path_uses_only_first_model(
    http_client: httpx.AsyncClient,
) -> None:
    """200 с первой модели — остальные НЕ дёргаются (один запрос, модель #0)."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]})
        )
        text = await _call(http_client, models=FAKE_MODELS_CHAIN)

    assert text == "ok"
    assert route.call_count == 1
    body = json.loads(route.calls[0].request.content)
    assert body["model"] == FAKE_MODELS_CHAIN[0]


async def test_scan_image_fallback_on_first_model_404_not_found(
    http_client: httpx.AsyncClient,
) -> None:
    """Первая модель → 404 not_found_error, вторая → 200. Один фолбэк, две модели."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            side_effect=[
                httpx.Response(404, json=NOT_FOUND_ERROR_BODY),
                httpx.Response(
                    200, json={"content": [{"type": "text", "text": "ok from model 2"}]}
                ),
            ]
        )
        text = await _call(http_client, models=FAKE_MODELS_CHAIN[:2])

    assert text == "ok from model 2"
    assert route.call_count == 2

    first_body = json.loads(route.calls[0].request.content)
    second_body = json.loads(route.calls[1].request.content)
    assert first_body["model"] == FAKE_MODELS_CHAIN[0]
    assert second_body["model"] == FAKE_MODELS_CHAIN[1]


async def test_scan_image_all_models_404_raises_vision_failed(
    http_client: httpx.AsyncClient,
) -> None:
    """Вся цепочка возвращает 404 not_found_error → VisionFailed с models_tried."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(404, json=NOT_FOUND_ERROR_BODY)
        )
        with pytest.raises(VisionFailed) as exc_info:
            await _call(http_client, models=FAKE_MODELS_CHAIN)

    assert route.call_count == len(FAKE_MODELS_CHAIN)
    assert exc_info.value.detail.get("reason") == "all_models_not_found"
    assert exc_info.value.detail.get("models_tried") == FAKE_MODELS_CHAIN


async def test_scan_image_404_without_not_found_error_type_raises_invalid_image(
    http_client: httpx.AsyncClient,
) -> None:
    """404 с другим error.type → InvalidImage, НЕТ фолбэка (один вызов)."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(
            return_value=httpx.Response(
                404,
                json={
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "bad path"},
                },
            )
        )
        with pytest.raises(InvalidImage):
            await _call(http_client, models=FAKE_MODELS_CHAIN)

    assert route.call_count == 1


async def test_scan_image_retryable_status_does_not_trigger_fallback(
    http_client: httpx.AsyncClient,
) -> None:
    """500 ретраится 3 раза на ТОЙ ЖЕ модели, фолбэка на следующую НЕТ."""
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(CLAUDE_URL).mock(return_value=httpx.Response(500, text="upstream broken"))
        with pytest.raises(VisionFailed):
            await _call(http_client, models=FAKE_MODELS_CHAIN)

    # 3 ретрая на model[0], никаких вызовов на model[1..3].
    assert route.call_count == 3
