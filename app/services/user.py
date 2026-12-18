from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.repos.user import UserRepo


class UserService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.user_repo = UserRepo(session)

    async def get_or_create_user(self, device_hash: str) -> User:
        user = await self.user_repo.get_by_device_hash(device_hash)
        if not user:
            user = await self.user_repo.create(device_hash)
        return user
