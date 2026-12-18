from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.quota import Quota


class QuotaRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_user_and_period(self, user_id: int, period_key: str) -> Quota | None:
        result = await self.session.execute(
            select(Quota).where(
                Quota.user_id == user_id,
                Quota.period_key == period_key,
            )
        )
        return result.scalar_one_or_none()
