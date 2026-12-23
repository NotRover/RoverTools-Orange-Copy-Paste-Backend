"""One order for changes, one-call push, and the action log

Adds `sync_clock` with `next_change_ts()`, `sync_push()`, the `sync_actions` and
`sync_deliveries` tables, and `sync_entries.trace_id`. `src/sync/sql.py` explains why
the two functions exist.

**Apply this before deploying the code that uses it.** The new push calls
`sync_push()` and fails without it. The old code is unaffected by any of this being
present: it goes on writing `server_ts` itself, and the clock starts past every
existing number and never falls behind the real time.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PGUUID

from migrations.lockdown import close_functions, close_tables

revision: str = "0023"
down_revision: Union[str, None] = "0022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEXT_CHANGE_TS = """
CREATE OR REPLACE FUNCTION next_change_ts() RETURNS bigint LANGUAGE sql VOLATILE AS $$
    UPDATE sync_clock
    SET last = GREATEST(last + 1, (extract(epoch FROM clock_timestamp()) * 1000)::bigint)
    WHERE id = 1
    RETURNING last
$$
"""

SYNC_PUSH = """
CREATE OR REPLACE FUNCTION sync_push(p_user uuid, p_device uuid, p_entries jsonb, p_limits jsonb)
RETURNS jsonb LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    e jsonb;
    cur sync_entries%ROWTYPE;
    results jsonb := '[]'::jsonb;
    max_live bigint := (p_limits->>'max_entries')::bigint;
    max_dead bigint := (p_limits->>'max_tombstones')::bigint;
    max_bytes bigint := (p_limits->>'max_entry_bytes')::bigint;
    now_ms bigint := (extract(epoch FROM clock_timestamp()) * 1000)::bigint;
    live bigint;
    dead bigint;
    found_row boolean;
    is_delete boolean;
    revived boolean;
    based boolean;
    base_ts bigint;
    spaces uuid[];
    added uuid[];
    dropped uuid[];
    v_blob text;
    v_updated bigint;
    v_id uuid;
    v_ts bigint;
    v_trace uuid;
    v_reason text;
    v_size integer;
BEGIN
    -- One push at a time per account, so two cannot both take the last free slot.
    PERFORM pg_advisory_xact_lock(24261, hashtext(p_user::text));

    -- Every row this batch touches, locked before the change clock is. Taking a row
    -- lock while holding the clock could deadlock with a space owner removing the item.
    PERFORM 1 FROM sync_entries s
    WHERE s.user_id = p_user
      AND (s.client_id, s.entry_type) IN (
          SELECT x->>'client_id', x->>'entry_type' FROM jsonb_array_elements(p_entries) x)
    ORDER BY s.id
    FOR UPDATE;

    SELECT count(*) FILTER (WHERE deleted_at IS NULL), count(*) FILTER (WHERE deleted_at IS NOT NULL)
    INTO live, dead FROM sync_entries WHERE user_id = p_user;

    FOR e IN SELECT value FROM jsonb_array_elements(p_entries) LOOP
        v_reason := NULL; v_ts := NULL; v_id := NULL; dropped := '{}';
        is_delete := e->>'deleted_at' IS NOT NULL;
        base_ts := (e->>'base_ts')::bigint;
        v_trace := COALESCE((e->>'trace_id')::uuid, gen_random_uuid());
        v_blob := CASE WHEN is_delete THEN NULL ELSE e->>'blob_key' END;
        v_updated := (e->>'updated_at')::bigint;
        v_size := octet_length(e->>'encrypted_content') + COALESCE((e->>'blob_size')::bigint, 0);
        SELECT COALESCE(array_agg(value::uuid), '{}') INTO spaces
        FROM jsonb_array_elements_text(e->'space_ids');

        SELECT * INTO cur FROM sync_entries
        WHERE user_id = p_user AND client_id = e->>'client_id' AND entry_type = e->>'entry_type';
        found_row := FOUND;

        IF octet_length(e->>'encrypted_content') > max_bytes
           OR COALESCE(octet_length(e->>'encrypted_metadata'), 0) > max_bytes THEN
            v_reason := 'entry_too_large';
        END IF;

        IF v_reason IS NULL THEN
            -- Spaces this push puts the item *into*. A row's existing spaces are not
            -- checked again: the author may have left one, and must still be able to
            -- delete the item from it.
            added := ARRAY(SELECT s FROM unnest(spaces) s
                           WHERE NOT found_row OR s <> ALL (cur.space_ids));
            IF cardinality(added) > 0 AND EXISTS (
                SELECT 1 FROM unnest(added) s WHERE NOT EXISTS (
                    SELECT 1 FROM space_memberships m WHERE m.user_id = p_user AND m.space_id = s)
            ) THEN
                RAISE EXCEPTION 'sync_push:not_a_member';
            END IF;
            -- Download access follows the row, so it may only name the caller's own file.
            IF v_blob IS NOT NULL AND (NOT found_row OR cur.blob_key IS DISTINCT FROM v_blob)
               AND NOT EXISTS (SELECT 1 FROM blobs b
                               WHERE b.key = v_blob AND b.user_id = p_user AND b.confirmed) THEN
                RAISE EXCEPTION 'sync_push:invalid_blob';
            END IF;
        END IF;

        IF v_reason IS NULL AND found_row THEN
            revived := cur.deleted_at IS NOT NULL AND NOT is_delete;
            -- The edit names the version it started from, and that is still the version
            -- here: no guess from two devices' clocks is needed.
            based := base_ts IS NOT NULL AND cur.server_ts <= base_ts;
            IF is_delete AND cur.deleted_at IS NULL THEN
                NULL;  -- a deletion always wins
            ELSIF based THEN
                v_updated := GREATEST(v_updated, cur.updated_at + 1);
            ELSIF base_ts IS NOT NULL AND cur.device_id <> p_device THEN
                v_reason := 'newer_version';
            ELSIF v_updated <= cur.updated_at THEN
                v_reason := 'stale_update';
            END IF;
            IF v_reason IS NULL AND revived AND live >= max_live THEN
                v_reason := 'account_full';
            END IF;
        ELSIF v_reason IS NULL THEN
            -- A full account can still delete; tombstones have a budget of their own.
            IF (is_delete AND dead >= max_dead) OR (NOT is_delete AND live >= max_live) THEN
                v_reason := 'account_full';
            END IF;
        END IF;

        -- Two accounts holding one item id is only a problem where the copies would
        -- meet: everybody in that space would see one of them replace the other.
        IF (v_reason IS NULL OR v_reason = 'account_full') AND cardinality(added) > 0 AND EXISTS (
            SELECT 1 FROM sync_entries s
            WHERE s.client_id = e->>'client_id' AND s.entry_type = e->>'entry_type'
              AND s.user_id <> p_user AND s.space_ids && added
        ) THEN
            v_reason := 'not_your_entry';
        END IF;

        IF v_reason IS NULL AND found_row THEN
            dropped := ARRAY(SELECT s FROM unnest(cur.space_ids) s WHERE s <> ALL (spaces));
            v_id := cur.id;
            v_ts := next_change_ts();
            UPDATE sync_entries SET
                -- The device that wrote it last. Clients skip their own echo by this.
                device_id = p_device,
                encrypted_content = CASE WHEN is_delete THEN '' ELSE e->>'encrypted_content' END,
                encrypted_metadata = CASE WHEN is_delete THEN NULL ELSE e->>'encrypted_metadata' END,
                wrapped_keys = CASE WHEN is_delete THEN '{}' ELSE e->>'wrapped_keys' END,
                updated_at = v_updated,
                server_ts = v_ts,
                deleted_at = (e->>'deleted_at')::bigint,
                pinned = (e->>'pinned')::boolean,
                blob_key = v_blob,
                blob_size = CASE WHEN is_delete THEN NULL ELSE (e->>'blob_size')::bigint END,
                space_ids = spaces,
                trace_id = v_trace
            WHERE id = cur.id;
            IF revived THEN
                live := live + 1; dead := dead - 1;
            ELSIF is_delete AND cur.deleted_at IS NULL THEN
                live := live - 1; dead := dead + 1;
            END IF;
            -- Nothing points at the old file now. Unconfirmed, it stops using quota and
            -- the hourly reaper deletes it.
            IF cur.blob_key IS NOT NULL AND cur.blob_key IS DISTINCT FROM v_blob THEN
                UPDATE blobs SET confirmed = false WHERE key = cur.blob_key AND user_id = p_user;
            END IF;
            -- What a member who is offline now reads later: once the space id is off the
            -- row, a pull has nothing left to match.
            IF cardinality(dropped) > 0 THEN
                INSERT INTO space_entry_removals
                    (id, space_id, client_id, entry_type, author_id, removed_by, server_ts)
                SELECT gen_random_uuid(), s, e->>'client_id', e->>'entry_type', p_user, p_user, v_ts
                FROM unnest(dropped) s
                ON CONFLICT (space_id, client_id, entry_type) DO UPDATE
                SET author_id = EXCLUDED.author_id, removed_by = EXCLUDED.removed_by,
                    server_ts = EXCLUDED.server_ts;
                INSERT INTO sync_actions (trace_id, at, user_id, device_id, action, item_id, entry_type,
                                          space_ids, result, server_ts, size_bytes)
                VALUES (v_trace, now_ms, p_user, p_device, 'unshare', e->>'client_id', e->>'entry_type',
                        dropped, 'accepted', v_ts, 0);
            END IF;
        ELSIF v_reason IS NULL THEN
            v_id := gen_random_uuid();
            v_ts := next_change_ts();
            INSERT INTO sync_entries
                (id, client_id, user_id, device_id, entry_type, kind, encrypted_content,
                 encrypted_metadata, wrapped_keys, created_at, updated_at, server_ts, deleted_at,
                 pinned, blob_key, blob_size, space_ids, trace_id)
            VALUES
                (v_id, e->>'client_id', p_user, p_device, e->>'entry_type', e->>'kind',
                 CASE WHEN is_delete THEN '' ELSE e->>'encrypted_content' END,
                 CASE WHEN is_delete THEN NULL ELSE e->>'encrypted_metadata' END,
                 CASE WHEN is_delete THEN '{}' ELSE e->>'wrapped_keys' END,
                 (e->>'created_at')::bigint, v_updated, v_ts, (e->>'deleted_at')::bigint,
                 (e->>'pinned')::boolean, v_blob,
                 CASE WHEN is_delete THEN NULL ELSE (e->>'blob_size')::bigint END, spaces, v_trace);
            IF is_delete THEN dead := dead + 1; ELSE live := live + 1; END IF;
        END IF;

        INSERT INTO sync_actions (trace_id, at, user_id, device_id, action, item_id, entry_type,
                                  space_ids, result, reason, server_ts, size_bytes, ms)
        VALUES (v_trace, now_ms, p_user, p_device, CASE WHEN is_delete THEN 'delete' ELSE 'save' END,
                e->>'client_id', e->>'entry_type', spaces,
                CASE WHEN v_reason IS NULL THEN 'accepted' ELSE 'refused' END, v_reason, v_ts,
                LEAST(v_size, 2147483647), (e->>'ms')::integer);

        results := results || jsonb_build_object(
            'client_id', e->>'client_id', 'reason', v_reason, 'id', v_id, 'server_ts', v_ts,
            'trace_id', v_trace, 'updated_at', v_updated, 'dropped', to_jsonb(dropped),
            'created_at', CASE WHEN found_row THEN cur.created_at ELSE (e->>'created_at')::bigint END,
            'kind', CASE WHEN found_row THEN cur.kind ELSE e->>'kind' END);
    END LOOP;
    RETURN results;
END
$$
"""

START_CLOCK = """
INSERT INTO sync_clock (id, last)
SELECT 1, GREATEST(
    (extract(epoch FROM clock_timestamp()) * 1000)::bigint,
    COALESCE((SELECT max(server_ts) FROM sync_entries), 0),
    COALESCE((SELECT max(server_ts) FROM space_entry_removals), 0))
ON CONFLICT (id) DO NOTHING
"""


def upgrade() -> None:
    op.add_column("sync_entries", sa.Column("trace_id", PGUUID(as_uuid=True), nullable=True))
    op.create_table(
        "sync_clock",
        sa.Column("id", sa.SmallInteger(), primary_key=True, autoincrement=False),
        sa.Column("last", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "sync_actions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("trace_id", PGUUID(as_uuid=True), nullable=False),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("user_id", PGUUID(as_uuid=True), nullable=False),
        sa.Column("device_id", PGUUID(as_uuid=True), nullable=True),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("item_id", sa.String(36), nullable=False),
        sa.Column("entry_type", sa.String(16), nullable=False),
        sa.Column("space_ids", ARRAY(PGUUID(as_uuid=True)), nullable=False, server_default="{}"),
        sa.Column("result", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("server_ts", sa.BigInteger(), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ms", sa.Integer(), nullable=True),
    )
    op.create_index("ix_sync_actions_trace_id", "sync_actions", ["trace_id"])
    op.create_index("ix_sync_actions_at", "sync_actions", ["at"])
    op.create_index("ix_sync_actions_user_at", "sync_actions", ["user_id", "at"])
    op.create_index("ix_sync_actions_item", "sync_actions", ["item_id"])
    op.create_table(
        "sync_deliveries",
        sa.Column("trace_id", PGUUID(as_uuid=True), primary_key=True),
        sa.Column("device_id", PGUUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", PGUUID(as_uuid=True), nullable=False),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("delivered_at", sa.BigInteger(), nullable=True),
        sa.Column("confirmed_at", sa.BigInteger(), nullable=True),
        sa.Column("result", sa.String(16), nullable=True),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("ms", sa.Integer(), nullable=True),
    )
    op.create_index("ix_sync_deliveries_user_id", "sync_deliveries", ["user_id"])
    op.create_index("ix_sync_deliveries_at", "sync_deliveries", ["at"])
    for statement in (NEXT_CHANGE_TS, SYNC_PUSH, START_CLOCK):
        op.execute(statement)
    close_tables("sync_clock", "sync_actions", "sync_deliveries")
    close_functions("next_change_ts()", "sync_push(uuid, uuid, jsonb, jsonb)")


def downgrade() -> None:
    op.execute("DROP FUNCTION sync_push(uuid, uuid, jsonb, jsonb)")
    op.execute("DROP FUNCTION next_change_ts()")
    op.drop_table("sync_deliveries")
    op.drop_table("sync_actions")
    op.drop_table("sync_clock")
    op.drop_column("sync_entries", "trace_id")
