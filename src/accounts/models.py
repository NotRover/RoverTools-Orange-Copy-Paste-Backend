import uuid

from sqlalchemy import BigInteger, Connection, String, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class Plan(Base):
    """A named set of limits. A new plan is a row, not a code change.

    `limits` holds any of the per-account keys in `operating_settings.REGISTRY`; one it
    leaves out follows the server's setting. `free` always exists and leaves out all
    of them.
    """

    __tablename__ = "plans"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    limits: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class AccountOverride(Base):
    """One account's own value for one limit. Beats its plan until it expires."""

    __tablename__ = "account_overrides"

    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


# Every account starts on it, so it has to exist.
ADD_FREE_PLAN = "INSERT INTO plans (key, name, limits) VALUES ('free', 'Free', '{}') ON CONFLICT DO NOTHING"


@event.listens_for(Plan.__table__, "after_create")
def _add_free_plan(_target: object, connection: Connection, **_: object) -> None:
    connection.exec_driver_sql(ADD_FREE_PLAN)
