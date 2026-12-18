from sqlalchemy.ext.asyncio import AsyncSession

from app.repos.user import UserRepo


async def test_create_and_find_by_device_hash(db_session: AsyncSession) -> None:
    repo = UserRepo(db_session)

    created = await repo.create(device_hash="a" * 64)
    found = await repo.get_by_device_hash("a" * 64)

    assert found is not None
    assert found.id == created.id


async def test_unknown_device_hash_returns_none(db_session: AsyncSession) -> None:
    repo = UserRepo(db_session)

    found = await repo.get_by_device_hash("b" * 64)

    assert found is None
