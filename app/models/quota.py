from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class Quota(Base):
    __tablename__ = "quotas"

    __table_args__ = (UniqueConstraint("user_id", "period_key", name="uq_quotas_user_id_period"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    period_key: Mapped[str] = mapped_column(String(7))
    voice_quota: Mapped[int]
    voice_used: Mapped[int] = mapped_column(default=0)
    image_quota: Mapped[int]
    image_used: Mapped[int] = mapped_column(default=0)

    user: Mapped[User] = relationship(back_populates="quota")  # noqa: F821


class UsageLog(Base):
    __tablename__ = "usage_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    service: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int]

    user: Mapped[User] = relationship(back_populates="usage_logs")  # noqa: F821
