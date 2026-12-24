"""Call groups groups everywhere the database names them

Shared feeds were called spaces in every table, column, index and constraint, and the
app called them groups. This renames them, the push function with them, and the logged
reason codes that said `space`. Nothing is copied or rewritten: a rename keeps every row.

Apply in the same window as the deploy of the code that uses the new names. The old
code cannot run against the renamed tables, and the new code cannot run against the old
ones, so roll back both together.

Revision ID: 0026
Revises: 0025
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0026"
down_revision: Union[str, None] = "0025"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = {
    "spaces": "groups",
    "space_memberships": "group_memberships",
    "space_invites": "group_invites",
    "space_join_requests": "group_join_requests",
    "space_comments": "group_comments",
    "space_entry_removals": "group_entry_removals",
    "space_member_lists": "group_member_lists",
}
COLUMNS = [
    ("group_memberships", "space_id", "group_id"),
    ("group_invites", "space_id", "group_id"),
    ("group_join_requests", "space_id", "group_id"),
    ("group_comments", "space_id", "group_id"),
    ("group_entry_removals", "space_id", "group_id"),
    ("group_member_lists", "space_id", "group_id"),
    ("group_memberships", "wrapped_space_keys", "wrapped_group_keys"),
    ("group_invites", "wrapped_space_keys", "wrapped_group_keys"),
    ("group_join_requests", "wrapped_space_keys", "wrapped_group_keys"),
    ("sync_entries", "space_ids", "group_ids"),
    ("sync_actions", "space_ids", "group_ids"),
]

# Every constraint, then every index left, whose name says `old`. Renaming a primary
# key or unique constraint renames its index too, so constraints go first.
RENAME_NAMES = """
DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT conrelid::regclass AS t, conname FROM pg_constraint
             WHERE connamespace = 'public'::regnamespace AND conname LIKE '%' || :'old' || '%' LOOP
        EXECUTE format('ALTER TABLE %s RENAME CONSTRAINT %I TO %I', r.t, r.conname, replace(r.conname, :'old', :'new'));
    END LOOP;
    FOR r IN SELECT indexname FROM pg_indexes
             WHERE schemaname = 'public' AND indexname LIKE '%' || :'old' || '%' LOOP
        EXECUTE format('ALTER INDEX %I RENAME TO %I', r.indexname, replace(r.indexname, :'old', :'new'));
    END LOOP;
END $$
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
    groups uuid[];
    added uuid[];
    dropped uuid[];
    v_blob text;
    v_updated bigint;
    v_id uuid;
    v_ts bigint;
    v_trace uuid;
    v_reason text;
    v_size integer;
    is_v3 boolean;
    refuse_v2 boolean;
BEGIN
    -- An account that has moved to v3 must not be written to by an app that has not.
    refuse_v2 := NOT (p_limits->>'accept_v2')::boolean OR EXISTS (
        SELECT 1 FROM account_keys WHERE user_id = p_user AND marker IS NOT NULL);

    -- One push at a time per account, so two cannot both take the last free slot.
    PERFORM pg_advisory_xact_lock(24261, hashtext(p_user::text));

    -- Every row this batch touches, locked before the change clock is. Taking a row
    -- lock while holding the clock could deadlock with a group owner removing the item.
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
        is_v3 := (e->>'format')::integer = 3;
        v_trace := COALESCE((e->>'trace_id')::uuid, gen_random_uuid());
        v_blob := CASE WHEN is_delete THEN NULL ELSE e->>'blob_key' END;
        v_updated := (e->>'updated_at')::bigint;
        v_size := octet_length(e->>'encrypted_content') + COALESCE((e->>'blob_size')::bigint, 0);
        SELECT COALESCE(array_agg(value::uuid), '{}') INTO groups
        FROM jsonb_array_elements_text(e->'group_ids');

        SELECT * INTO cur FROM sync_entries
        WHERE user_id = p_user AND client_id = e->>'client_id' AND entry_type = e->>'entry_type';
        found_row := FOUND;

        IF octet_length(e->>'encrypted_content') > max_bytes
           OR COALESCE(octet_length(e->>'encrypted_metadata'), 0) > max_bytes THEN
            v_reason := 'entry_too_large';
        ELSIF NOT is_v3 AND (refuse_v2 OR (found_row AND cur.format = 3)) THEN
            v_reason := 'newer_format';
        END IF;

        IF v_reason IS NULL THEN
            -- Groups this push puts the item *into*. In v2 a row's existing groups are
            -- not checked again: the author may have left one, and must still be able to
            -- delete the item. In v3 only a deletion may name a group the author left.
            added := ARRAY(SELECT s FROM unnest(groups) s
                           WHERE NOT found_row OR s <> ALL (cur.group_ids));
            IF EXISTS (
                SELECT 1 FROM unnest(CASE WHEN is_v3 AND NOT is_delete THEN groups ELSE added END) s WHERE NOT EXISTS (
                    SELECT 1 FROM group_memberships m WHERE m.user_id = p_user AND m.group_id = s)
            ) THEN
                RAISE EXCEPTION 'sync_push:not_a_member';
            END IF;
            -- Download access follows the row, so it may only name the caller's own file.
            IF v_blob IS NOT NULL AND (NOT found_row OR cur.blob_key IS DISTINCT FROM v_blob)
               AND NOT EXISTS (SELECT 1 FROM blobs b
                               WHERE b.key = v_blob AND b.user_id = p_user AND b.confirmed) THEN
                RAISE EXCEPTION 'sync_push:invalid_blob';
            END IF;
            IF is_v3 THEN
                -- A share made just before the Group Key changed. One already stored may
                -- keep its old key: it was right when it was made.
                IF EXISTS (
                    SELECT 1 FROM jsonb_each_text(e->'shares') n
                    JOIN groups sp ON sp.id = n.key::uuid
                    WHERE sp.key_number <> (e->'share_keys'->>n.key)::integer
                      AND (NOT found_row OR cur.shares->>n.key IS DISTINCT FROM n.value)
                ) THEN
                    v_reason := 'stale_group_key';
                END IF;
            END IF;
        END IF;

        IF v_reason IS NULL AND found_row THEN
            revived := cur.deleted_at IS NOT NULL AND NOT is_delete;
            -- The edit names the version it started from, and that is still the version
            -- here: no guess from two devices' clocks is needed.
            based := base_ts IS NOT NULL AND cur.server_ts <= base_ts;
            IF is_v3 THEN
                -- The same record again is a retry, or the same version shared elsewhere.
                -- Anything else has to follow the version stored here. A format 2 row
                -- has no version, so there base_ts says which one was read.
                IF cur.record IS DISTINCT FROM e->>'record'
                   AND (cur.version <> (e->>'base_version')::bigint
                        OR (cur.format = 2 AND cur.server_ts > base_ts)) THEN
                    v_reason := 'newer_version';
                ELSIF cur.format = 3 AND EXISTS (
                    SELECT 1 FROM unnest(cur.group_ids) s
                    WHERE s <> ALL (groups) AND NOT e->'removals' ? s::text
                ) THEN
                    RAISE EXCEPTION 'sync_push:unsigned_removal';
                END IF;
            ELSIF is_delete AND cur.deleted_at IS NULL THEN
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
        -- meet: everybody in that group would see one of them replace the other.
        IF (v_reason IS NULL OR v_reason = 'account_full') AND cardinality(added) > 0 AND EXISTS (
            SELECT 1 FROM sync_entries s
            WHERE s.client_id = e->>'client_id' AND s.entry_type = e->>'entry_type'
              AND s.user_id <> p_user AND s.group_ids && added
        ) THEN
            v_reason := 'not_your_entry';
        END IF;

        IF v_reason IS NULL AND found_row THEN
            dropped := ARRAY(SELECT s FROM unnest(cur.group_ids) s WHERE s <> ALL (groups));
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
                group_ids = groups,
                trace_id = v_trace,
                format = (e->>'format')::smallint,
                version = COALESCE((e->>'version')::bigint, 0),
                record = e->>'record',
                shares = e->'shares',
                kind = CASE WHEN is_v3 AND NOT is_delete THEN e->>'kind' ELSE kind END,
                created_at = CASE WHEN is_v3 THEN (e->>'created_at')::bigint ELSE created_at END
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
            -- What a member who is offline now reads later: once the group id is off the
            -- row, a pull has nothing left to match.
            IF cardinality(dropped) > 0 THEN
                INSERT INTO group_entry_removals
                    (id, group_id, client_id, entry_type, author_id, removed_by, server_ts, removal)
                SELECT gen_random_uuid(), s, e->>'client_id', e->>'entry_type', p_user, p_user, v_ts,
                       e->'removals'->>s::text
                FROM unnest(dropped) s
                ON CONFLICT (group_id, client_id, entry_type) DO UPDATE
                SET author_id = EXCLUDED.author_id, removed_by = EXCLUDED.removed_by,
                    server_ts = EXCLUDED.server_ts, removal = EXCLUDED.removal;
                INSERT INTO sync_actions (trace_id, at, user_id, device_id, action, item_id, entry_type,
                                          group_ids, result, server_ts, size_bytes)
                VALUES (v_trace, now_ms, p_user, p_device, 'unshare', e->>'client_id', e->>'entry_type',
                        dropped, 'accepted', v_ts, 0);
            END IF;
        ELSIF v_reason IS NULL THEN
            v_id := gen_random_uuid();
            v_ts := next_change_ts();
            INSERT INTO sync_entries
                (id, client_id, user_id, device_id, entry_type, kind, encrypted_content,
                 encrypted_metadata, wrapped_keys, created_at, updated_at, server_ts, deleted_at,
                 pinned, blob_key, blob_size, group_ids, trace_id, format, version, record, shares)
            VALUES
                (v_id, e->>'client_id', p_user, p_device, e->>'entry_type', e->>'kind',
                 CASE WHEN is_delete THEN '' ELSE e->>'encrypted_content' END,
                 CASE WHEN is_delete THEN NULL ELSE e->>'encrypted_metadata' END,
                 CASE WHEN is_delete THEN '{}' ELSE e->>'wrapped_keys' END,
                 (e->>'created_at')::bigint, v_updated, v_ts, (e->>'deleted_at')::bigint,
                 (e->>'pinned')::boolean, v_blob,
                 CASE WHEN is_delete THEN NULL ELSE (e->>'blob_size')::bigint END, groups, v_trace,
                 (e->>'format')::smallint, COALESCE((e->>'version')::bigint, 0), e->>'record', e->'shares');
            IF is_delete THEN dead := dead + 1; ELSE live := live + 1; END IF;
        END IF;

        INSERT INTO sync_actions (trace_id, at, user_id, device_id, action, item_id, entry_type,
                                  group_ids, result, reason, server_ts, size_bytes, ms)
        VALUES (v_trace, now_ms, p_user, p_device, CASE WHEN is_delete THEN 'delete' ELSE 'save' END,
                e->>'client_id', e->>'entry_type', groups,
                CASE WHEN v_reason IS NULL THEN 'accepted' ELSE 'refused' END, v_reason, v_ts,
                LEAST(v_size, 2147483647), (e->>'ms')::integer);

        results := results || jsonb_build_object(
            'client_id', e->>'client_id', 'reason', v_reason, 'id', v_id, 'server_ts', v_ts,
            'trace_id', v_trace, 'updated_at', v_updated, 'dropped', to_jsonb(dropped),
            'version', COALESCE((e->>'version')::bigint, 0),
            'created_at', CASE WHEN found_row AND NOT is_v3 THEN cur.created_at ELSE (e->>'created_at')::bigint END,
            'kind', CASE WHEN found_row AND NOT is_v3 THEN cur.kind ELSE e->>'kind' END);
    END LOOP;
    RETURN results;
END
$$
"""

SYNC_PUSH_0025 = """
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
    is_v3 boolean;
    refuse_v2 boolean;
BEGIN
    -- An account that has moved to v3 must not be written to by an app that has not.
    refuse_v2 := NOT (p_limits->>'accept_v2')::boolean OR EXISTS (
        SELECT 1 FROM account_keys WHERE user_id = p_user AND marker IS NOT NULL);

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
        is_v3 := (e->>'format')::integer = 3;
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
        ELSIF NOT is_v3 AND (refuse_v2 OR (found_row AND cur.format = 3)) THEN
            v_reason := 'newer_format';
        END IF;

        IF v_reason IS NULL THEN
            -- Spaces this push puts the item *into*. In v2 a row's existing spaces are
            -- not checked again: the author may have left one, and must still be able to
            -- delete the item. In v3 only a deletion may name a space the author left.
            added := ARRAY(SELECT s FROM unnest(spaces) s
                           WHERE NOT found_row OR s <> ALL (cur.space_ids));
            IF EXISTS (
                SELECT 1 FROM unnest(CASE WHEN is_v3 AND NOT is_delete THEN spaces ELSE added END) s WHERE NOT EXISTS (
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
            IF is_v3 THEN
                -- A share made just before the Space Key changed. One already stored may
                -- keep its old key: it was right when it was made.
                IF EXISTS (
                    SELECT 1 FROM jsonb_each_text(e->'shares') n
                    JOIN spaces sp ON sp.id = n.key::uuid
                    WHERE sp.key_number <> (e->'share_keys'->>n.key)::integer
                      AND (NOT found_row OR cur.shares->>n.key IS DISTINCT FROM n.value)
                ) THEN
                    v_reason := 'stale_space_key';
                END IF;
            END IF;
        END IF;

        IF v_reason IS NULL AND found_row THEN
            revived := cur.deleted_at IS NOT NULL AND NOT is_delete;
            -- The edit names the version it started from, and that is still the version
            -- here: no guess from two devices' clocks is needed.
            based := base_ts IS NOT NULL AND cur.server_ts <= base_ts;
            IF is_v3 THEN
                -- The same record again is a retry, or the same version shared elsewhere.
                -- Anything else has to follow the version stored here. A format 2 row
                -- has no version, so there base_ts says which one was read.
                IF cur.record IS DISTINCT FROM e->>'record'
                   AND (cur.version <> (e->>'base_version')::bigint
                        OR (cur.format = 2 AND cur.server_ts > base_ts)) THEN
                    v_reason := 'newer_version';
                ELSIF cur.format = 3 AND EXISTS (
                    SELECT 1 FROM unnest(cur.space_ids) s
                    WHERE s <> ALL (spaces) AND NOT e->'removals' ? s::text
                ) THEN
                    RAISE EXCEPTION 'sync_push:unsigned_removal';
                END IF;
            ELSIF is_delete AND cur.deleted_at IS NULL THEN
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
                trace_id = v_trace,
                format = (e->>'format')::smallint,
                version = COALESCE((e->>'version')::bigint, 0),
                record = e->>'record',
                shares = e->'shares',
                kind = CASE WHEN is_v3 AND NOT is_delete THEN e->>'kind' ELSE kind END,
                created_at = CASE WHEN is_v3 THEN (e->>'created_at')::bigint ELSE created_at END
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
                    (id, space_id, client_id, entry_type, author_id, removed_by, server_ts, removal)
                SELECT gen_random_uuid(), s, e->>'client_id', e->>'entry_type', p_user, p_user, v_ts,
                       e->'removals'->>s::text
                FROM unnest(dropped) s
                ON CONFLICT (space_id, client_id, entry_type) DO UPDATE
                SET author_id = EXCLUDED.author_id, removed_by = EXCLUDED.removed_by,
                    server_ts = EXCLUDED.server_ts, removal = EXCLUDED.removal;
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
                 pinned, blob_key, blob_size, space_ids, trace_id, format, version, record, shares)
            VALUES
                (v_id, e->>'client_id', p_user, p_device, e->>'entry_type', e->>'kind',
                 CASE WHEN is_delete THEN '' ELSE e->>'encrypted_content' END,
                 CASE WHEN is_delete THEN NULL ELSE e->>'encrypted_metadata' END,
                 CASE WHEN is_delete THEN '{}' ELSE e->>'wrapped_keys' END,
                 (e->>'created_at')::bigint, v_updated, v_ts, (e->>'deleted_at')::bigint,
                 (e->>'pinned')::boolean, v_blob,
                 CASE WHEN is_delete THEN NULL ELSE (e->>'blob_size')::bigint END, spaces, v_trace,
                 (e->>'format')::smallint, COALESCE((e->>'version')::bigint, 0), e->>'record', e->'shares');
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
            'version', COALESCE((e->>'version')::bigint, 0),
            'created_at', CASE WHEN found_row AND NOT is_v3 THEN cur.created_at ELSE (e->>'created_at')::bigint END,
            'kind', CASE WHEN found_row AND NOT is_v3 THEN cur.kind ELSE e->>'kind' END);
    END LOOP;
    RETURN results;
END
$$
"""


def _names(old: str, new: str) -> None:
    op.execute(RENAME_NAMES.replace(":'old'", f"'{old}'").replace(":'new'", f"'{new}'"))


def _reasons(old: str, new: str) -> None:
    for table in ("sync_actions", "sync_deliveries"):
        op.execute(f"UPDATE {table} SET reason = replace(reason, '{old}', '{new}') WHERE reason LIKE '%{old}%'")


def upgrade() -> None:
    for old, new in TABLES.items():
        op.rename_table(old, new)
    for table, old, new in COLUMNS:
        op.alter_column(table, old, new_column_name=new)
    _names("space", "group")
    op.execute("ALTER INDEX idx_sm_user RENAME TO idx_gm_user")
    _reasons("space", "group")
    op.execute(SYNC_PUSH)


def downgrade() -> None:
    op.execute(SYNC_PUSH_0025)
    _reasons("group", "space")
    op.execute("ALTER INDEX idx_gm_user RENAME TO idx_sm_user")
    _names("group", "space")
    for table, old, new in COLUMNS:
        op.alter_column(table, new, new_column_name=old)
    for old, new in TABLES.items():
        op.rename_table(new, old)
