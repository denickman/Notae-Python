from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import QuotaExceeded
from app.models.quota import UsageLog
from app.repos.quota import QuotaRepo


def current_period_key() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


# Дефолтные лимиты free-тарифа. Когда появятся подписки — вытащим из тарифа юзера.
_FREE_VOICE_QUOTA = 10
_FREE_IMAGE_QUOTA = 5

# Лимит на сервис — для guard clause в reserve(). Нужен, потому что WHERE в
# _RESERVE_SQL работает только в ветке ON CONFLICT DO UPDATE. На самой первой
# вставке (строки в quotas ещё нет) INSERT отрабатывает без проверки, и запрос
# с amount > лимита тихо прошёл бы. Проверяем это в Python до SQL.
_SERVICE_LIMITS = {
    "whisper": _FREE_VOICE_QUOTA,
    "claude": _FREE_IMAGE_QUOTA,
}


# Для каждого сервиса — свой заранее собранный SQL. Имена колонок (voice_used,
# image_used) интерполируем сами, потому что :параметры в SQLAlchemy работают
# только для значений, не для имён колонок. Это безопасно: источник имён — наша
# карта ниже, не пользователь.
_RESERVE_SQL = {
    "whisper": text(
        """
        INSERT INTO quotas
            (user_id, period_key,
             voice_quota, voice_used,
             image_quota, image_used)
        VALUES
            (:user_id, :period_key,
             :voice_default, :amount,
             :image_default, 0)
        ON CONFLICT (user_id, period_key)
        DO UPDATE SET voice_used = quotas.voice_used + EXCLUDED.voice_used
        WHERE quotas.voice_used + EXCLUDED.voice_used <= quotas.voice_quota
        RETURNING voice_used, voice_quota
        """
    ),
    "claude": text(
        """
        INSERT INTO quotas
            (user_id, period_key,
             voice_quota, voice_used,
             image_quota, image_used)
        VALUES
            (:user_id, :period_key,
             :voice_default, 0,
             :image_default, :amount)
        ON CONFLICT (user_id, period_key)
        DO UPDATE SET image_used = quotas.image_used + EXCLUDED.image_used
        WHERE quotas.image_used + EXCLUDED.image_used <= quotas.image_quota
        RETURNING image_used, image_quota
        """
    ),
}


# Для rollback: обычный UPDATE, без ON CONFLICT. GREATEST защищает от ухода в
# минус, если rollback случайно вызовут дважды.
_ROLLBACK_SQL = {
    "whisper": text(
        """
        UPDATE quotas
        SET voice_used = GREATEST(voice_used - :amount, 0)
        WHERE user_id = :user_id AND period_key = :period_key
        """
    ),
    "claude": text(
        """
        UPDATE quotas
        SET image_used = GREATEST(image_used - :amount, 0)
        WHERE user_id = :user_id AND period_key = :period_key
        """
    ),
}


@dataclass(frozen=True)
class UsageSnapshot:
    """Read-only snapshot of a user's quota usage for the current period."""

    tier: str
    voice_used: int
    voice_quota: int
    image_used: int
    image_quota: int


class QuotaService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = QuotaRepo(session)

    async def reserve(self, user_id: int, service: str, amount: int) -> None:
        """
        Атомарно резервирует `amount` единиц квоты для сервиса ДО вызова LLM.
        Бросает QuotaExceeded, если лимит превышен.
        """
        if service not in _RESERVE_SQL:
            raise ValueError(f"Unknown service: {service}")

        # Guard: один запрос не может сам по себе превысить лимит сервиса.
        # Ловит кейс первой вставки, где ON CONFLICT WHERE ещё не отработал.
        if amount > _SERVICE_LIMITS[service]:
            raise QuotaExceeded(f"{service} quota exceeded")

        result = await self.session.execute(
            _RESERVE_SQL[service],
            {
                "user_id": user_id,
                "period_key": current_period_key(),
                "amount": amount,
                "voice_default": _FREE_VOICE_QUOTA,
                "image_default": _FREE_IMAGE_QUOTA,
            },
        )
        row = result.first()
        if row is None:
            # RETURNING не вернул строку => WHERE на UPDATE не выполнился
            # => лимит превышен.
            raise QuotaExceeded(f"{service} quota exceeded")

    async def commit(self, user_id: int, service: str, amount: int) -> None:
        """
        Пишет лог реально использованной квоты (после успешного вызова LLM).
        """
        self.session.add(UsageLog(user_id=user_id, service=service, amount=amount))

    async def rollback(self, user_id: int, service: str, amount: int) -> None:
        """
        Возвращает зарезервированную квоту обратно (если LLM упал).
        """
        if service not in _ROLLBACK_SQL:
            raise ValueError(f"Unknown service: {service}")

        await self.session.execute(
            _ROLLBACK_SQL[service],
            {
                "user_id": user_id,
                "period_key": current_period_key(),
                "amount": amount,
            },
        )

    async def get_usage(self, user_id: int) -> UsageSnapshot:
        """
        Reads the user's current-period quota. If no row exists yet (new
        user, or first visit of the month), returns a snapshot with zeros
        and free-tier defaults — the row is created lazily by the first
        reserve() call, not here.
        """
        quota = await self.repo.get_by_user_and_period(user_id, current_period_key())

        if quota is None:
            return UsageSnapshot(
                tier="free",
                voice_used=0,
                voice_quota=_FREE_VOICE_QUOTA,
                image_used=0,
                image_quota=_FREE_IMAGE_QUOTA,
            )

        return UsageSnapshot(
            tier="free",
            voice_used=quota.voice_used,
            voice_quota=quota.voice_quota,
            image_used=quota.image_used,
            image_quota=quota.image_quota,
        )
