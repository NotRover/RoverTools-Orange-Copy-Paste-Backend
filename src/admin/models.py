import uuid

from sqlalchemy import BigInteger, Connection, Index, String, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class AdminUser(Base):
    """A person allowed into the admin API, by their Supabase account id."""

    __tablename__ = "admin_users"

    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # 'view' | 'support' | 'operate'
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class AdminAudit(Base):
    """One thing an admin did or looked up. The database refuses to change a row."""

    __tablename__ = "admin_audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # Kept as text next to the id, so the record still reads after an admin leaves.
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    before: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    after: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)


Index("ix_admin_audit_target", AdminAudit.target)

# Rows are added and read, nothing else. The service's own role could still drop the
# trigger; this stops a bug or an injected statement, not the database's owner.
AUDIT_GUARD = (
    """
CREATE OR REPLACE FUNCTION admin_audit_is_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'admin_audit is append-only';
END
$$
""",
    """
CREATE OR REPLACE TRIGGER admin_audit_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON admin_audit
FOR EACH STATEMENT EXECUTE FUNCTION admin_audit_is_append_only()
""",
)


@event.listens_for(AdminAudit.__table__, "after_create")
def _guard(_target: object, connection: Connection, **_: object) -> None:
    for statement in AUDIT_GUARD:
        connection.exec_driver_sql(statement)
