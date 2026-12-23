"""Live settings, plans and per-account limits, named admins, and the admin audit log

Apply before deploying the code that uses it: sign-in and sync read the new `profiles`
columns. The previous version ignores all of this and goes on using
`profiles.blob_bytes_quota`, which stays.

Everybody lands on the `free` plan, whose limits are the server's own settings. An
account whose storage quota is not the standard 50 MB keeps it as an override.

Revision ID: 0024
Revises: 0023
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID

from migrations.lockdown import close_functions, close_tables

revision: str = "0024"
down_revision: Union[str, None] = "0023"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

AUDIT_GUARD = """
CREATE OR REPLACE FUNCTION admin_audit_is_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'admin_audit is append-only';
END
$$
"""
AUDIT_TRIGGER = """
CREATE OR REPLACE TRIGGER admin_audit_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON admin_audit
FOR EACH STATEMENT EXECUTE FUNCTION admin_audit_is_append_only()
"""


def upgrade() -> None:
    op.create_table(
        "operating_settings",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", JSONB(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_by", sa.String(128), nullable=False),
    )
    op.create_table(
        "plans",
        sa.Column("key", sa.String(32), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("limits", JSONB(), nullable=False),
    )
    op.execute("INSERT INTO plans (key, name, limits) VALUES ('free', 'Free', '{}')")
    op.create_table(
        "account_overrides",
        sa.Column("user_id", PGUUID(as_uuid=True), primary_key=True),
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    op.add_column("profiles", sa.Column("plan_key", sa.String(32), nullable=False, server_default="free"))
    op.add_column("profiles", sa.Column("plan_until", sa.BigInteger(), nullable=True))
    op.add_column("profiles", sa.Column("suspended_at", sa.BigInteger(), nullable=True))
    op.add_column("profiles", sa.Column("suspended_reason", sa.String(500), nullable=True))
    op.add_column("profiles", sa.Column("delete_after", sa.BigInteger(), nullable=True))
    op.execute(
        "INSERT INTO account_overrides (user_id, key, value, reason, created_at) "
        "SELECT id, 'default_blob_quota_bytes', blob_bytes_quota, 'Quota set before plans existed', "
        "(extract(epoch FROM clock_timestamp()) * 1000)::bigint "
        "FROM profiles WHERE blob_bytes_quota <> 52428800"
    )
    op.create_table(
        "admin_users",
        sa.Column("user_id", PGUUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "admin_audit",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("actor_id", PGUUID(as_uuid=True), nullable=True),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target", sa.String(128), nullable=True),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("before", JSONB(), nullable=True),
        sa.Column("after", JSONB(), nullable=True),
    )
    op.create_index("ix_admin_audit_at", "admin_audit", ["at"])
    op.create_index("ix_admin_audit_target", "admin_audit", ["target"])
    op.execute(AUDIT_GUARD)
    op.execute(AUDIT_TRIGGER)
    close_tables("operating_settings", "plans", "account_overrides", "admin_users", "admin_audit")
    close_functions("admin_audit_is_append_only()")


def downgrade() -> None:
    op.drop_table("admin_audit")
    op.execute("DROP FUNCTION admin_audit_is_append_only()")
    op.drop_table("admin_users")
    for column in ("delete_after", "suspended_reason", "suspended_at", "plan_until", "plan_key"):
        op.drop_column("profiles", column)
    op.drop_table("account_overrides")
    op.drop_table("plans")
    op.drop_table("operating_settings")
