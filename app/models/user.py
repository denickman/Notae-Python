from typing import TYPE_CHECKING

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.quota import Quota, UsageLog


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    icloud_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)

    quota: Mapped[Quota | None] = relationship(back_populates="user", uselist=False)
    usage_logs: Mapped[list[UsageLog]] = relationship(back_populates="user")
