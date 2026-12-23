import uuid

from sqlalchemy import BigInteger, String, Text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class AccountKeys(Base):
    """One account's v3 key material: public, or sealed under a key we do not have.

    The row goes when the account is reset, because everything in it belongs to the
    master key that was lost.
    """

    __tablename__ = "account_keys"

    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    bundle: Mapped[str] = mapped_column(Text, nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    pins: Mapped[str | None] = mapped_column(Text, nullable=True)
    pins_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0", default=0)
    settings: Mapped[str | None] = mapped_column(Text, nullable=True)
    settings_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0", default=0)
    # Set once the account has moved. From then on its v2 pushes are refused.
    marker: Mapped[str | None] = mapped_column(Text, nullable=True)
