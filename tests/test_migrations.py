"""The migrated database and the models must describe the same thing."""

import pytest
from sqlalchemy import text

from src.sync.sql import FUNCTIONS

_BODY = "SELECT proname, prosrc FROM pg_proc WHERE proname = ANY(:names)"
_COLUMNS = """
SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns
WHERE table_schema = 'public' AND table_name <> 'alembic_version'
"""


async def test_functions_match_the_code(migrated_engine):
    async with migrated_engine.connect() as conn:
        live = dict((await conn.execute(text(_BODY), {"names": ["next_change_ts", "sync_push"]})).tuples().all())
    for source in FUNCTIONS:
        name = source.split("FUNCTION ")[1].split("(")[0]
        assert live[name].strip() == source.split("$$")[1].strip(), f"{name}: add a migration with the new body"


async def test_columns_match_the_models(migrated_engine, test_engine):
    async with migrated_engine.connect() as a, test_engine.connect() as b:
        migrated = set((await a.execute(text(_COLUMNS))).tuples().all())
        models = set((await b.execute(text(_COLUMNS))).tuples().all())
    assert migrated - models == set(), "in the migrations only"
    assert models - migrated == set(), "in the models only"


async def test_row_security_is_on_for_every_table_added_since_0022(migrated_engine):
    async with migrated_engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
            "AND relkind = 'r' AND NOT relrowsecurity"
        ))).scalars().all()
    # Older tables: switched on in the live project by hand, outside the migrations.
    old = {"alembic_version", "announcements", "blobs", "devices", "profiles", "space_comments",
           "space_entry_removals", "space_invites", "space_join_requests", "space_memberships", "spaces",
           "sync_cursors", "sync_entries", "user_settings"}
    assert set(rows) <= old


@pytest.mark.parametrize("signature", ["next_change_ts()", "sync_push(uuid,uuid,jsonb,jsonb)"])
async def test_functions_are_not_public(migrated_engine, signature):
    async with migrated_engine.connect() as conn:
        public = await conn.scalar(
            text("SELECT has_function_privilege('public', CAST(:f AS regprocedure), 'execute')"), {"f": signature}
        )
    assert public is False
