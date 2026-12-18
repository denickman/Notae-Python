from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from redis.asyncio import Redis

from app.api.middleware import RequestContextMiddleware
from app.api.routers import auth, transcribe, usage, vision
from app.core.config import get_settings
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging
from app.db.session import engine

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # configure_logging — внутри lifespan, не на уровне модуля. Иначе
    # uvicorn.run() своим dictConfig перезапишет нашу настройку при старте.
    # Lifespan выполняется ПОСЛЕ инициализации uvicorn, значит наши хэндлеры
    # ложатся поверх и не затираются.
    configure_logging(log_format=settings.log_format, log_level=settings.log_level)

    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(120.0, connect=10.0),
    )
    app.state.http_client = http_client

    # Redis: from_url создаёт pool, который шарится между корутинами.
    # decode_responses=True — храним только строки/числа, не нужны bytes.
    redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
    app.state.redis = redis_client

    try:
        yield
    finally:
        await redis_client.aclose()
        await http_client.aclose()
        await engine.dispose()


app = FastAPI(title=settings.app_name, lifespan=lifespan)

# Порядок важен: middleware должно быть добавлено до routers/handlers, но
# это не важно для add_middleware — Starlette собирает стек при .build().
# Главное — middleware set'ит contextvars ДО входа в роуты.
app.add_middleware(RequestContextMiddleware)

register_error_handlers(app)
app.include_router(auth.router)
app.include_router(transcribe.router)
app.include_router(usage.router)
app.include_router(vision.router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
