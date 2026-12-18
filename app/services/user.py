from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Unauthenticated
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

    async def get_user(self, device_hash: str) -> User:
        """Return an existing user or raise Unauthenticated.

        Used by POST /v1/auth/refresh: a cryptographically valid refresh JWT
        whose user has been deleted (future account-deletion flow) must not
        be allowed to mint a new token pair. Single indexed SELECT, negligible
        cost; keeps the endpoint safe once deletion ships.
        """
        user = await self.user_repo.get_by_device_hash(device_hash)
        if user is None:
            raise Unauthenticated("User not found")
        return user
