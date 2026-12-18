from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User


class UserRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_device_hash(self, device_hash: str) -> User | None:
        result = await self.session.execute(select(User).where(User.device_hash == device_hash))
        return result.scalar_one_or_none()

    async def create(self, device_hash: str) -> User:
        user = User(device_hash=device_hash)
        self.session.add(user)
        await self.session.flush()
        return user
