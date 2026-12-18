"""
RequestContextMiddleware — pure ASGI middleware: ставит request_id, кладёт его
+ device_hash + client_ip в contextvars и в scope['state'], и пишет одну
access-строку на HTTP-запрос.
"""

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import device_hash_var, request_id_var

logger = logging.getLogger("app.access")

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


def _extract_client_ip(scope: Scope) -> str | None:
    """Достаёт реальный IP клиента.

    Порядок:
    1. X-Forwarded-For (первый адрес слева) — нужно, когда API стоит за
       reverse proxy (nginx, traefik, ALB). Без этого rate limiter видел бы
       IP прокси для всех юзеров и клал бы всех одной шайкой.
    2. scope["client"][0] — прямое соединение (dev, тесты).

    SECURITY NOTE: X-Forwarded-For легко подделать, если прокси не настроен
    strict'о. Deploy ТОЛЬКО за trusted proxy, который сам выставляет X-F-F и
    затирает значение, присланное клиентом. Иначе rate limit обходится
    тривиально через X-Forwarded-For: 1.2.3.4.
    """
    for name, value in scope.get("headers", []):
        if name == b"x-forwarded-for":
            try:
                xff = value.decode("latin-1")
            except UnicodeDecodeError:
                return _fallback_client_ip(scope)
            first = xff.split(",")[0].strip()
            if first:
                return first
            break

    return _fallback_client_ip(scope)


def _fallback_client_ip(scope: Scope) -> str | None:
    client = scope.get("client")
    return client[0] if client else None


class RequestContextMiddleware:
    """
    Pure ASGI middleware.

    Дублирует request_id в двух местах:
    1. ContextVar — читают logging formatter и клиенты (httpx-обёртки), которым
       удобнее не таскать request через параметры.
    2. scope["state"] — читает FastAPI exception handler через request.state.
       Нужен потому, что в тестах через ASGITransport + ExceptionMiddleware
       ContextVar иногда теряется между пользовательским middleware и
       exception handler'ом (видимо, из-за внутренних task group'ов в
       FastAPI router/dependency resolution). scope — один dict на весь
       request/response cycle, гарантированно доступен в handler.

    Client IP кладётся в scope["state"]["client_ip"] — оттуда его читает
    rate_limit dependency. Одна точка истины: логика выбора (X-F-F vs
    scope.client) живёт здесь и нигде больше.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        inbound = ""
        for name, value in scope.get("headers", []):
            if name == b"x-request-id":
                try:
                    inbound = value.decode("latin-1")
                except UnicodeDecodeError:
                    inbound = ""

        if inbound and _REQUEST_ID_PATTERN.match(inbound):
            request_id = inbound
        else:
            request_id = str(uuid.uuid4())

        client_ip = _extract_client_ip(scope)

        # Основной путь — ContextVar (для logger/clients).
        rid_token = request_id_var.set(request_id)
        dh_token = device_hash_var.set(None)

        # Дублирующий путь — scope["state"], чтобы exception handler мог
        # прочитать через request.state.request_id без зависимости от ContextVar.
        # scope["state"] — стандартное место в ASGI для per-request данных,
        # FastAPI создаёт Request.state из него.
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["client_ip"] = client_ip

        start = time.perf_counter()
        status_code = 500
        response_size: int | None = None
        request_id_bytes = request_id.encode("latin-1")

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, response_size

            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", []))
                for name, value in headers:
                    if name.lower() == b"content-length":
                        try:
                            response_size = int(value)
                        except ValueError:
                            response_size = None
                        break
                headers = [h for h in headers if h[0].lower() != b"x-request-id"]
                headers.append((b"x-request-id", request_id_bytes))
                message["headers"] = headers

            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)

            user_agent = None
            for name, value in scope.get("headers", []):
                if name == b"user-agent":
                    try:
                        user_agent = value.decode("latin-1")
                    except UnicodeDecodeError:
                        user_agent = None
                    break

            extras: dict[str, object] = {
                "method": scope.get("method"),
                "path": scope.get("path"),
                "status": status_code,
                "duration_ms": duration_ms,
                "client_ip": client_ip,
                "user_agent": user_agent,
            }
            if response_size is not None:
                extras["response_size"] = response_size

            device_hash = device_hash_var.get()
            if device_hash is not None:
                extras["device_hash"] = device_hash

            logger.info("request", extra=extras)

            request_id_var.reset(rid_token)
            device_hash_var.reset(dh_token)
