import uuid

from sqlalchemy import BigInteger, Boolean, SmallInteger, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class SyncEntry(Base):
    __tablename__ = "sync_entries"
    __table_args__ = (UniqueConstraint("user_id", "client_id", "entry_type", name="uniq_client_entry"),)

    # Indexed with entry_type (see migration 0013): push checks whether another
    # account already holds this client_id in a group it is writing into.
    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    device_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    entry_type: Mapped[str] = mapped_column(String(16), nullable=False)  # 'clipboard' | 'note'
    kind: Mapped[str | None] = mapped_column(String(16), nullable=True)  # 'text'|'image'|'html'|'file'

    # E2E encrypted payloads — server stores ciphertext only
    encrypted_content: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_metadata: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Sync bookkeeping
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    server_ts: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Group membership — server-visible for routing; names are inside encrypted_metadata
    group_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(PGUUID(as_uuid=True)), nullable=False, server_default="{}")

    # Per-entry content-key envelope: JSON map of wrapped copies of the CEK —
    # `"personal"` (wrapped under the owner's UMK) plus one per group id. Content
    # is encrypted once under the CEK; this map is what lets a single ciphertext
    # fan out to several groups. Opaque to the server.
    wrapped_keys: Mapped[str] = mapped_column(Text, nullable=False, server_default="{}")

    # Blob-backed content (images / files)
    blob_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    blob_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # The trace of the last change to this row, so a device that gets it from a pull
    # confirms the same action a live update would have carried.
    trace_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)

    # 3 when the row is a signed v3 item. `record` is then the author's signed record or
    # tombstone, `version` the number inside it, and `shares` one signed share a group.
    format: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2, server_default="2")
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    record: Mapped[str | None] = mapped_column(Text, nullable=True)
    shares: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")


class SyncClock(Base):
    """One row: the last change number handed out. See `src/sync/sql.py`."""

    __tablename__ = "sync_clock"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    last: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SyncCursor(Base):
    __tablename__ = "sync_cursors"

    device_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    last_server_ts: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
