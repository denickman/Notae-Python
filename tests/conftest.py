import asyncio
from collections.abc import AsyncGenerator

import fakeredis.aioredis
import httpx
import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from app.api.deps import get_http_client, get_redis
from app.core.config import get_settings
from app.db.session import get_session
from app.main import app


def _test_database_url() -> str:
    """URL тестовой БД: берём основной из .env и подменяем только имя базы.

    Используем sqlalchemy.engine.url.make_url, а не str.replace, потому что
    в URL `postgresql+asyncpg://notae:pwd@host/notae` подстрока `/notae`
    встречается ДВАЖДЫ (в юзере и в имени базы) — .replace заменил бы обе
    и попытался зайти несуществующим юзером `notae_test`.
    """
    from sqlalchemy.engine.url import make_url

    url = make_url(get_settings().database_url)
    return url.set(database="notae_test").render_as_string(hide_password=False)


@pytest.fixture(scope="session", autouse=True)
def apply_migrations() -> None:
    """
    Один раз на всю сессию тестов:
    1. Дропаем схему public в notae_test (чистый лист).
    2. Прогоняем alembic upgrade head.

    Это даёт реальную проверку цепочки миграций: если какая-то миграция
    сломана, тесты упадут здесь, а не на проде.
    """
    test_url = _test_database_url()

    async def reset_schema() -> None:
        engine = create_async_engine(test_url)
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()

    asyncio.run(reset_schema())

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", test_url)
    command.upgrade(cfg, "head")


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession]:
    """
    Открывает транзакцию, внутри неё создаёт сессию в режиме savepoint.
    Любые commit() в тесте становятся savepoint'ами, которые откатываются
    в финале вместе с внешней транзакцией. Таблицы не трогаются.
    """
    engine = create_async_engine(_test_database_url())

    async with engine.connect() as connection:
        await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            await connection.rollback()

    await engine.dispose()


@pytest.fixture
async def http_client() -> AsyncGenerator[httpx.AsyncClient]:
    """
    HTTP-клиент для тестов. ASGITransport не триггерит lifespan,
    поэтому app.state.http_client не создаётся — подменяем здесь
    через dependency_override на уровне client fixture ниже.
    """
    async with httpx.AsyncClient() as hc:
        yield hc


@pytest.fixture
async def fake_redis() -> AsyncGenerator[Redis]:
    """
    In-process Redis emulator для тестов.

    fakeredis эмулирует Redis API в чистом Python — не нужно поднимать
    docker compose up redis перед pytest. Function scope → каждый тест
    стартует с пустым Redis, счётчики rate limiter'а не текут между тестами.

    decode_responses=True — то же, что в lifespan: работаем со строками.
    """
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def client(
    db_session: AsyncSession,
    http_client: httpx.AsyncClient,
    fake_redis: Redis,
) -> AsyncGenerator[AsyncClient]:
    app.dependency_overrides[get_session] = lambda: db_session
    app.dependency_overrides[get_http_client] = lambda: http_client
    app.dependency_overrides[get_redis] = lambda: fake_redis
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
