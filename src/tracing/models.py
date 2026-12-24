import uuid

from sqlalchemy import BigInteger, Index, Integer, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class SyncAction(Base):
    """One thing a device did to one item, accepted or refused.

    Written by `sync_push` in the transaction that makes the change, so the record
    and the change cannot disagree. Holds ids, sizes, times and codes only; the
    allowed columns mirror `catalogue.json`. Pruned after `trace_action_days`.
    """

    __tablename__ = "sync_actions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    trace_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    # Null for a change nobody's app made, such as an account being deleted.
    device_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    item_id: Mapped[str] = mapped_column(String(36), nullable=False)
    entry_type: Mapped[str] = mapped_column(String(16), nullable=False)
    group_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(PGUUID(as_uuid=True)), nullable=False, server_default="{}")
    result: Mapped[str] = mapped_column(String(16), nullable=False)  # 'accepted' | 'refused'
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    server_ts: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # What the sending app measured, capture to send. Its clock, so a duration, never
    # a time to compare with ours.
    ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


Index("ix_sync_actions_user_at", SyncAction.user_id, SyncAction.at)
Index("ix_sync_actions_item", SyncAction.item_id)


class SyncDelivery(Base):
    """What became of one action on one device.

    `delivered_at` is written when a live update goes down that device's connection,
    `result` when the device confirms. A row with the first and not the second is an
    item that was sent and never applied. Pruned after `trace_delivery_days`.
    """

    __tablename__ = "sync_deliveries"

    trace_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    device_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    delivered_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    confirmed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    result: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
