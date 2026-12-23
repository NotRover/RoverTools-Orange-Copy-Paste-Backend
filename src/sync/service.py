import json
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import Select, and_, func, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src import metrics, operating_settings
from src import signed_objects as objects
from src.accounts import service as accounts
from src.blobs import service as blobs
from src.blobs.schemas_v1 import ConfirmUploadBody
from src.keys import service as keys
from src.signed_objects import BadObject, Identity
from src.spaces.models import SpaceEntryRemoval, SpaceMembership
from src.sync.models import SyncCursor, SyncEntry
from src.sync.schemas_v1 import (
    AcceptedEntry,
    BreakdownOut,
    ConflictEntry,
    PushEntry,
    SyncEntryOut,
)
from src.tracing.catalogue import log_step
from src.tracing.models import SyncAction

# Tombstone rows an account may hold, as a multiple of the live-row cap.
_TOMBSTONE_CAP_FACTOR = 3
# The refusals no retry can fix. `sync_push` raises them, which undoes the batch.
_FATAL = ("not_a_member", "invalid_blob", "unsigned_removal")
# How long a record of "this item left this space" is kept. A device away for longer
# is told its removals are incomplete, so it can compare its whole list instead.
REMOVAL_RETENTION_MS = 90 * 24 * 3600 * 1000


@dataclass(frozen=True)
class Withdrawal:
    """One entry, and the spaces it just left. Internal — not a wire schema."""

    client_id: str
    entry_type: str
    space_ids: list[str]
    trace_id: uuid.UUID
    removals: dict[str, str]


@dataclass(frozen=True)
class PushResult:
    accepted: list[AcceptedEntry]
    conflicts: list[ConflictEntry]
    withdrawals: list[Withdrawal]
    # The accepted rows as stored, ready to send to other devices.
    saved: list[SyncEntryOut]


# ── Push ──────────────────────────────────────────────────────────────────────


async def push_entries(
    db: AsyncSession, user_id: str, device_id: str, entries: list[PushEntry]
) -> PushResult:
    """Save a batch, all or nothing on a body no retry can fix.

    The rules live in the `sync_push` database function (`src/sync/sql.py`), so a
    save is one round trip. Every action is in the action log when this returns,
    refused ones included.

    Raises 422 (`not_a_member`, `invalid_blob`) with nothing saved.
    """
    if not entries:
        return PushResult([], [], [], [])
    entries = [e if e.trace_id else e.model_copy(update={"trace_id": uuid.uuid4()}) for e in entries]
    started = time.perf_counter()
    signed = await _check_signed(db, user_id, entries)
    limit = (await accounts.standing(db, user_id)).limits["max_entries_per_user"]
    if db.in_transaction() and isinstance(db.bind, AsyncEngine):
        await db.rollback()  # ends the lookup's read, so the save below can run on its own
    try:
        try:
            rows = await _call_push(db, user_id, device_id, entries, signed, limit)
        except DBAPIError as exc:
            if _refusal(exc) != "invalid_blob" or not await _confirm_files(db, user_id, entries):
                raise
            rows = await _call_push(db, user_id, device_id, entries, signed, limit)
    except DBAPIError as exc:
        await db.rollback()
        reason = _refusal(exc)
        if reason is None:
            raise
        await _log_refused_batch(db, user_id, device_id, entries, reason)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=reason) from exc
    metrics.push_ms.observe((time.perf_counter() - started) * 1000, stage="save")

    out = PushResult([], [], [], [])
    for entry, row in zip(entries, rows, strict=True):
        action = "delete" if entry.deleted_at is not None else "save"
        result = "refused" if row["reason"] else "accepted"
        metrics.sync_results.inc(action=action, result=result, reason=row["reason"] or "")
        log_step(
            result, trace_id=row["trace_id"], user_id=user_id, device_id=device_id, action=action,
            item_id=entry.client_id, entry_type=entry.entry_type, space_ids=[str(s) for s in entry.space_ids],
            reason=row["reason"], server_ts=row["server_ts"], ms=entry.ms,
        )
        if row["reason"]:
            current = None
            if row["reason"] == "newer_version":
                current = await _own_entry(db, uuid.UUID(user_id), entry)
            out.conflicts.append(ConflictEntry(client_id=entry.client_id, reason=row["reason"], current=current))
            continue
        out.accepted.append(
            AcceptedEntry(client_id=entry.client_id, server_id=row["id"], server_ts=row["server_ts"])
        )
        if row["dropped"]:
            out.withdrawals.append(
                Withdrawal(entry.client_id, entry.entry_type, row["dropped"], uuid.UUID(row["trace_id"]), entry.removals)
            )
        gone = entry.deleted_at is not None
        out.saved.append(
            SyncEntryOut(
                id=row["id"], client_id=entry.client_id, user_id=uuid.UUID(user_id),
                device_id=uuid.UUID(device_id), entry_type=entry.entry_type, kind=row["kind"],
                encrypted_content="" if gone else entry.encrypted_content,
                encrypted_metadata=None if gone else entry.encrypted_metadata,
                created_at=row["created_at"], updated_at=row["updated_at"], server_ts=row["server_ts"],
                deleted_at=entry.deleted_at, pinned=entry.pinned, space_ids=entry.space_ids,
                wrapped_keys="{}" if gone else entry.wrapped_keys,
                blob_key=None if gone else entry.blob_key, blob_size=None if gone else entry.blob_size,
                trace_id=row["trace_id"], format=entry.format, version=row["version"], record=entry.record,
                shares=entry.shares,
            )
        )
    return out


def _refusal(exc: DBAPIError) -> str | None:
    return next((r for r in _FATAL if f"sync_push:{r}" in str(exc.orig)), None)


def _check_record(entry: PushEntry, signer: Identity) -> dict:
    """Check one pushed item against its own signed record. Returns what `sync_push`
    needs that only the record knows.

    The plain fields beside the record exist for routing. They have to agree with it,
    or the server would show members one thing and the signature say another.
    """
    if entry.record is None:
        raise BadObject("no signed record")
    r = objects.item_record(entry.record, signer)
    if (str(r.item_id), r.entry_type, r.created_at, r.updated_at) != (
        entry.client_id, entry.entry_type, entry.created_at, entry.updated_at
    ) or r.deleted != (entry.deleted_at is not None):
        raise BadObject("the record is for something else")
    if not r.deleted:
        if (r.kind, r.pinned, r.file_size) != (entry.kind, entry.pinned, entry.blob_size or 0):
            raise BadObject("the record does not match")
        if r.content_hash != objects.content_hash(objects.decode(entry.encrypted_content)):
            raise BadObject("content does not match its hash")
        if r.metadata_hash != objects.metadata_hash(objects.decode(entry.encrypted_metadata or "")):
            raise BadObject("metadata does not match its hash")
    keys = {}
    if set(entry.shares) != ({str(s) for s in entry.space_ids} if not r.deleted else set()):
        raise BadObject("one share for each space")
    for space_id, share in entry.shares.items():
        s = objects.share(share, signer)
        if (str(s.space_id), s.item_id, s.entry_type, s.key_commitment) != (
            space_id, r.item_id, r.entry_type, r.key_commitment
        ):
            raise BadObject("a share for something else")
        keys[space_id] = s.key_number
    for space_id, removal in entry.removals.items():
        gone = objects.removal(removal, signer)
        if (str(gone.space_id), gone.author, gone.item_id, gone.entry_type) != (
            space_id, signer.user_id, r.item_id, r.entry_type
        ):
            raise BadObject("a removal of something else")
    return {"version": r.version, "base_version": r.base_version, "share_keys": keys}


async def _check_signed(db: AsyncSession, user_id: str, entries: list[PushEntry]) -> list[dict[str, Any]]:
    """What the signed records add to each entry. Empty for v2 entries.

    422 `bad_object` for the whole batch: only a broken or hostile app sends one.
    """
    if all(e.format == 2 for e in entries):
        return [{} for _ in entries]
    keys.require_enabled()
    signer = await keys.identity_of(db, uuid.UUID(user_id))
    with objects.refusing_bad():
        return [_check_record(e, signer) if e.format == 3 else {} for e in entries]


async def _confirm_files(db: AsyncSession, user_id: str, entries: list[PushEntry]) -> bool:
    """Confirm the files this batch names, so an app may skip the confirm request.

    True when the push is worth another try. The checks are `confirm-upload`'s own.
    """
    await db.rollback()
    keys = {e.blob_key for e in entries if e.blob_key and e.deleted_at is None}
    try:
        for key in keys:
            await blobs.confirm_upload(db, user_id, ConfirmUploadBody(blob_key=key))
    except HTTPException as exc:
        await db.rollback()
        if exc.status_code == status.HTTP_402_PAYMENT_REQUIRED:
            raise
        return False
    return bool(keys)


def removals_incomplete(after_ts: int) -> bool:
    return 0 < after_ts < int(time.time() * 1000) - REMOVAL_RETENTION_MS


async def _call_push(
    db: AsyncSession, user_id: str, device_id: str, entries: list[PushEntry],
    signed: list[dict[str, Any]], max_entries: int,
) -> list[dict[str, Any]]:
    # A single statement needs no BEGIN and COMMIT of its own, which on a distant
    # database is two round trips saved. Only when nothing has opened a transaction
    # on this session yet.
    if not db.in_transaction() and isinstance(db.bind, AsyncEngine):
        await db.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
    rows = await db.scalar(
        text(
            "SELECT sync_push(CAST(:uid AS uuid), CAST(:did AS uuid), "
            "CAST(:entries AS jsonb), CAST(:limits AS jsonb))"
        ),
        {
            "uid": user_id,
            "did": device_id,
            "entries": json.dumps(
                [{**e.model_dump(mode="json"), **extra} for e, extra in zip(entries, signed, strict=True)]
            ),
            "limits": json.dumps(
                {
                    "max_entries": max_entries,
                    "max_tombstones": max_entries * _TOMBSTONE_CAP_FACTOR,
                    "accept_v2": operating_settings.get("accept_v2_writes"),
                    "max_entry_bytes": operating_settings.get_int("max_entry_bytes"),
                }
            ),
        },
    )
    await db.commit()
    return json.loads(rows) if isinstance(rows, str) else rows


async def _log_refused_batch(
    db: AsyncSession, user_id: str, device_id: str, entries: list[PushEntry], reason: str
) -> None:
    """The exception undid the action log along with everything else."""
    now = int(time.time() * 1000)
    for entry in entries:
        action = "delete" if entry.deleted_at is not None else "save"
        db.add(
            SyncAction(
                trace_id=entry.trace_id, at=now, user_id=uuid.UUID(user_id), device_id=uuid.UUID(device_id),
                action=action, item_id=entry.client_id, entry_type=entry.entry_type,
                space_ids=entry.space_ids, result="refused", reason=reason, ms=entry.ms,
            )
        )
        metrics.sync_results.inc(action=action, result="refused", reason=reason)
        log_step(
            "refused", trace_id=str(entry.trace_id), user_id=user_id, device_id=device_id,
            action=action, item_id=entry.client_id, entry_type=entry.entry_type, reason=reason,
        )
    await db.commit()


async def _own_entry(db: AsyncSession, uid: uuid.UUID, entry: PushEntry) -> SyncEntryOut | None:
    row = await db.scalar(
        select(SyncEntry).where(
            SyncEntry.user_id == uid,
            SyncEntry.client_id == entry.client_id,
            SyncEntry.entry_type == entry.entry_type,
        )
    )
    return SyncEntryOut.model_validate(row) if row else None


# ── Pull ──────────────────────────────────────────────────────────────────────


async def pull_entries(
    db: AsyncSession,
    user_id: str,
    after_ts: int,
    limit: int,
    entry_type: str,
    max_format: int = 2,
) -> tuple[list[SyncEntryOut], list[SpaceEntryRemoval], int | None]:
    uid = uuid.UUID(user_id)

    # A device pulls its own user's entries plus anything shared into a space it
    # belongs to. Without the space arm, entries shared by another member only
    # ever arrive over the live WebSocket fan-out — so a member who was offline
    # when they were pushed would never receive them at all.
    visible = [and_(SyncEntry.user_id == uid, SyncEntry.server_ts > after_ts)]

    memberships = (
        await db.scalars(select(SpaceMembership).where(SpaceMembership.user_id == uid))
    ).all()
    for m in memberships:
        arm = and_(
            SyncEntry.space_ids.overlap([m.space_id]),
            SyncEntry.server_ts > after_ts,
        )
        # `history_from_ts` is the owner's share-history choice resolved at join
        # time; NULL means no floor. Applied per membership because the caller may
        # have full history in one space and post-join-only in another.
        if m.history_from_ts is not None:
            arm = and_(arm, SyncEntry.server_ts >= m.history_from_ts)
        visible.append(arm)

    # An app that cannot read v3 is not sent any. It pulls from the start once updated.
    q = select(SyncEntry).where(or_(*visible), SyncEntry.format <= max_format)
    if entry_type in ("clipboard", "note"):
        q = q.where(SyncEntry.entry_type == entry_type)

    rows, entries_next = await _page(db, q, SyncEntry, limit)
    member_spaces = {m.space_id for m in memberships}
    out = [entry_view(r, uid, member_spaces) for r in rows]

    removals, removals_next = await _pull_removals(db, memberships, after_ts, limit, entry_type)

    return out, removals, merge_cursors(entries_next, removals_next)


def entry_view(row: SyncEntry, reader: uuid.UUID, reader_spaces: set[uuid.UUID]) -> SyncEntryOut:
    """A row as one reader may see it.

    The author sees their row whole. Anyone else reached it through a space, and
    sees only the spaces they are in and the wraps for those spaces: the other
    spaces an entry went to, and the personal wrap under the author's UMK, are
    the author's business.
    """
    out = SyncEntryOut.model_validate(row)
    if row.user_id == reader:
        return out
    shown = [s for s in (row.space_ids or []) if s in reader_spaces]
    try:
        keys: Any = json.loads(row.wrapped_keys or "{}")
    except json.JSONDecodeError:
        keys = {}
    kept = {str(s): keys[str(s)] for s in shown if str(s) in keys} if isinstance(keys, dict) else {}
    shares = {str(s): row.shares[str(s)] for s in shown if str(s) in row.shares}
    return out.model_copy(update={"space_ids": shown, "wrapped_keys": json.dumps(kept), "shares": shares})


def merge_cursors(entries_next: int | None, removals_next: int | None) -> int | None:
    """One watermark over two streams.

    A pull now returns two independently paginated streams against a single
    cursor, so the cursor may only advance to a point *both* are complete to.
    Taking the entry stream's position while the removal stream was truncated
    earlier steps the device past removals it never received - and a missed
    removal is the one fact in this system that nothing else recovers, which is
    the entire reason the removals stream exists.

    So: the lower of the two truncation points, and `None` (meaning "caught up")
    only when neither stream was truncated. Erring low re-sends part of the
    un-truncated stream on the next round, which costs bytes and nothing else -
    entries merge last-write-wins and a removal for an entry you no longer hold
    is a no-op, so both are safe to apply twice.
    """
    truncations = [c for c in (entries_next, removals_next) if c is not None]
    return min(truncations) if truncations else None


async def _page[T: (SyncEntry, SpaceEntryRemoval)](
    db: AsyncSession, q: Select[tuple[T]], model: type[T], limit: int
) -> tuple[list[T], int | None]:
    """One page of `q`, and the cursor to resume from - never splitting a timestamp.

    The cursor is a bare `server_ts` and the next pull asks for `> cursor`, so a
    page that stopped in the middle of a run of rows sharing one `server_ts` would
    skip the rest of that run for good. Rows do share one: a removal stamps every
    row it strips with the same time, and a batch push lands many rows in one
    millisecond. So a page ends on the last complete timestamp, and when a single
    timestamp holds more than a whole page, that timestamp is returned whole.
    """
    ordered = q.order_by(model.server_ts.asc(), model.id.asc())
    rows = list((await db.scalars(ordered.limit(limit + 1))).all())
    if len(rows) <= limit:
        return rows, None
    boundary = rows[limit].server_ts
    page = rows[:limit]
    if page[-1].server_ts != boundary:
        return page, page[-1].server_ts
    page = [r for r in page if r.server_ts < boundary]
    if page:
        return page, page[-1].server_ts
    whole = list((await db.scalars(q.where(model.server_ts == boundary).order_by(model.id.asc()))).all())
    return whole, boundary


async def _pull_removals(
    db: AsyncSession,
    memberships: Sequence[SpaceMembership],
    after_ts: int,
    limit: int,
    entry_type: str,
) -> tuple[list[SpaceEntryRemoval], int | None]:
    """Entries that left this caller's spaces since their cursor.

    The second half of a pull, and the only way a device that was not connected
    at the time can learn a withdrawal happened: removing an entry from a space
    strips the space id from `space_ids`, and the entries query above matches on
    exactly that, so the row it would need to notice is not in the result set at
    all - it is absent, which is indistinguishable from an entry that never
    existed.

    `history_from_ts` is applied the same way it is for entries, so a member who
    joined after a withdrawal is not told about content they never held.
    """
    if not memberships:
        return [], None

    arms = []
    for m in memberships:
        arm = and_(
            SpaceEntryRemoval.space_id == m.space_id,
            SpaceEntryRemoval.server_ts > after_ts,
        )
        if m.history_from_ts is not None:
            arm = and_(arm, SpaceEntryRemoval.server_ts >= m.history_from_ts)
        arms.append(arm)

    q = select(SpaceEntryRemoval).where(or_(*arms))
    if entry_type in ("clipboard", "note"):
        q = q.where(SpaceEntryRemoval.entry_type == entry_type)
    return await _page(db, q, SpaceEntryRemoval, limit)


# ── Cursor ────────────────────────────────────────────────────────────────────


async def update_cursor(db: AsyncSession, device_id: str, user_id: str, last_server_ts: int) -> None:
    """Advance this device's cursor. Forward only, and only on the caller's row.

    The table's key is `device_id` alone, so the conflict target stays that; the
    `user_id` condition is what stops a write naming another account's device id
    from moving that account's cursor.
    """
    did = uuid.UUID(device_id)
    uid = uuid.UUID(user_id)

    stmt = (
        pg_insert(SyncCursor)
        .values(device_id=did, user_id=uid, last_server_ts=last_server_ts)
        .on_conflict_do_update(
            index_elements=["device_id"],
            set_={"last_server_ts": last_server_ts},
            where=and_(SyncCursor.user_id == uid, SyncCursor.last_server_ts < last_server_ts),
        )
    )
    await db.execute(stmt)
    await db.commit()


# ── Breakdown ─────────────────────────────────────────────────────────────────


async def account_breakdown(db: AsyncSession, user_id: str) -> BreakdownOut:
    """Live-row counts for the account, split by entry_type and kind.

    One `GROUP BY` over the `(user_id)` index instead of paging every row down to
    the client to tally there. Tombstones are excluded (`deleted_at IS NULL`), so
    this matches the account screen's "synced items" count. `text` absorbs every
    clipboard kind that is not image / file / html — including a legacy row with a
    null kind — so `text + image + file + html == clipboard` always holds.
    """
    uid = uuid.UUID(user_id)
    rows = await db.execute(
        select(SyncEntry.entry_type, SyncEntry.kind, func.count())
        .where(SyncEntry.user_id == uid, SyncEntry.deleted_at.is_(None))
        .group_by(SyncEntry.entry_type, SyncEntry.kind)
    )

    notes = 0
    named = {"image": 0, "file": 0, "html": 0}
    clipboard = 0
    for entry_type, kind, count in rows:
        if entry_type == "note":
            notes += count
            continue
        clipboard += count
        if kind in named:
            named[kind] += count

    text_rows = clipboard - named["image"] - named["file"] - named["html"]
    return BreakdownOut(
        clipboard=clipboard,
        notes=notes,
        total=clipboard + notes,
        text=text_rows,
        image=named["image"],
        file=named["file"],
        html=named["html"],
    )
