"""Recording what became of each action, and answering "did it arrive?"."""

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src import metrics
from src.auth.models import Device
from src.database import AsyncSessionLocal
from src.groups.models import GroupMembership
from src.tracing.catalogue import log_step
from src.tracing.models import SyncAction, SyncDelivery
from src.tracing.schemas_v1 import ActionOut, DeviceOutcome, OthersOut, Receipt, TraceOut

logger = logging.getLogger(__name__)

# Live updates that went down a connection, waiting to be written in one insert.
# Losing them (a crash, a full buffer) loses a trace detail, never an item.
_delivered: list[dict] = []
_DELIVERED_MAX = 5000
_FLUSH_SECONDS = 1.0


def _now_ms() -> int:
    return int(time.time() * 1000)


def note_delivered(trace_id: str | None, user_id: str, device_id: str) -> None:
    """Called by the hub once a socket has taken an item. Never blocks it."""
    if not trace_id or len(_delivered) >= _DELIVERED_MAX:
        return
    try:
        row = {"trace_id": uuid.UUID(trace_id), "device_id": uuid.UUID(device_id), "user_id": uuid.UUID(user_id)}
    except ValueError:
        return
    now = _now_ms()
    _delivered.append({**row, "at": now, "delivered_at": now})


async def flush_delivered(db: AsyncSession) -> int:
    if not _delivered:
        return 0
    # The last one wins: one statement may not touch the same row twice.
    rows = {(r["trace_id"], r["device_id"]): r for r in _delivered}
    _delivered.clear()
    stmt = pg_insert(SyncDelivery).values(list(rows.values()))
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["trace_id", "device_id"], set_={"delivered_at": stmt.excluded.delivered_at}
        )
    )
    await db.commit()
    for r in rows.values():
        log_step("delivered", trace_id=str(r["trace_id"]), device_id=str(r["device_id"]), user_id=str(r["user_id"]))
    return len(rows)


async def run_flusher(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=_FLUSH_SECONDS)
        except TimeoutError:
            pass
        if not _delivered:
            continue
        try:
            async with AsyncSessionLocal() as db:
                await flush_delivered(db)
        except Exception:
            logger.exception("could not write delivery records")


async def record_receipts(db: AsyncSession, user_id: str, device_id: str, receipts: Sequence[Receipt]) -> int:
    """Store what this device did with each item. Returns how many were kept.

    A receipt counts only for an action the caller could have received: their own, or
    one shared into a group they are in. Anything else is dropped without saying so,
    so the route does not reveal which trace ids exist.
    """
    uid, did = uuid.UUID(user_id), uuid.UUID(device_id)
    wanted = {r.trace_id: r for r in receipts}
    if not wanted:
        return 0
    mine = select(GroupMembership.group_id).where(GroupMembership.user_id == uid)
    actions = (
        await db.scalars(
            select(SyncAction).where(
                SyncAction.trace_id.in_(wanted),
                SyncAction.result == "accepted",
                or_(SyncAction.user_id == uid, SyncAction.group_ids.overlap(func.array(mine.scalar_subquery()))),
            )
        )
    ).all()
    now = _now_ms()
    rows = {}
    for action in actions:
        r = wanted[action.trace_id]
        applied_at = now - r.age_ms
        rows[action.trace_id] = {
            "trace_id": action.trace_id, "device_id": did, "user_id": uid, "at": now,
            "confirmed_at": applied_at, "result": r.result, "reason": r.reason,
            "ms": max(0, min(applied_at - action.at + (action.ms or 0), 2**31 - 1)),
        }
    if not rows:
        return 0
    stmt = pg_insert(SyncDelivery).values(list(rows.values()))
    stored = await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["trace_id", "device_id"],
            set_={k: stmt.excluded[k] for k in ("confirmed_at", "result", "reason", "ms")},
            # Seen again in a later pull, an item reports "already have it". That must not
            # hide that it was applied, or when.
            where=SyncDelivery.result.is_distinct_from("applied"),
        ).returning(SyncDelivery.result, SyncDelivery.delivered_at, SyncDelivery.ms)
    )
    for result, delivered_at, ms in stored.all():
        # Only live deliveries are timed. A laptop opened on Monday did not take
        # two days to sync.
        if result == "applied" and delivered_at is not None and ms is not None:
            metrics.deliver_ms.observe(ms)
    await db.commit()
    for trace_id, row in rows.items():
        metrics.receipts.inc(result=row["result"], reason=row["reason"] or "")
        log_step(
            row["result"], trace_id=str(trace_id), user_id=user_id, device_id=device_id,
            reason=row["reason"], ms=row["ms"],
        )
    return len(rows)


async def find_actions(
    db: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
    trace_id: uuid.UUID | None = None,
    item_id: str | None = None,
    device_id: uuid.UUID | None = None,
    result: str | None = None,
    before: int | None = None,
    limit: int = 50,
) -> Sequence[SyncAction]:
    q = select(SyncAction).order_by(SyncAction.id.desc()).limit(limit)
    for column, value in (
        (SyncAction.user_id, user_id), (SyncAction.trace_id, trace_id), (SyncAction.item_id, item_id),
        (SyncAction.device_id, device_id), (SyncAction.result, result),
    ):
        if value is not None:
            q = q.where(column == value)
    if before is not None:
        q = q.where(SyncAction.id < before)
    return (await db.scalars(q)).all()


async def trace(db: AsyncSession, action: SyncAction) -> TraceOut:
    """One action, and what each device it was meant for did with it.

    The account's own devices are named one by one, including those that have not been
    seen since. Other people's devices are only counted: which devices they own is
    not the author's business.
    """
    out = TraceOut(action=ActionOut.model_validate(action), devices=[], others=OthersOut())
    if action.result != "accepted":
        return out
    rows = {
        d.device_id: d
        for d in (await db.scalars(select(SyncDelivery).where(SyncDelivery.trace_id == action.trace_id))).all()
    }
    devices = await db.scalars(
        select(Device).where(
            Device.user_id == action.user_id, Device.revoked.is_(False), Device.created_at <= action.at
        )
    )
    for d in devices.all():
        if d.id == action.device_id:
            continue
        row = rows.get(d.id)
        out.devices.append(
            DeviceOutcome(
                device_id=d.id, device_name=d.device_name, state=_state(row),
                reason=row.reason if row else None, ms=row.ms if row else None,
            )
        )
    for row in rows.values():
        if row.user_id == action.user_id:
            continue
        out.others.reached += 1
        if row.result == "applied":
            out.others.applied += 1
        elif row.result == "rejected":
            out.others.rejected += 1
    return out


def _state(row: SyncDelivery | None) -> str:
    if row is None:
        return "waiting"
    return row.result or "delivered"


async def prune(db: AsyncSession, action_days: int, delivery_days: int) -> None:
    now = _now_ms()
    day = 24 * 3600 * 1000
    await db.execute(delete(SyncAction).where(SyncAction.at < now - action_days * day))
    await db.execute(delete(SyncDelivery).where(SyncDelivery.at < now - delivery_days * day))
    await db.commit()
