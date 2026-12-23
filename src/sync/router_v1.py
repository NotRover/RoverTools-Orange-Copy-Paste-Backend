import time
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import get_db
from src.dependencies import get_current_user_id, get_redis
from src.limiter import limiter
from src.operating_settings import rate
from src import metrics
from src import realtime as rt
from src.sync import service
from src.sync.schemas_v1 import (
    BreakdownOut,
    CursorUpdateRequest,
    PullResponse,
    PushRequest,
    PushResponse,
    RemovalOut,
)
from src.tracing.catalogue import log_step

router = APIRouter(prefix="/sync", tags=["sync"])


# The client honours `Retry-After` on a 429 and requeues what did not go, so a limit
# costs time and never data.
@router.post("/push", response_model=PushResponse)
@limiter.limit(rate("rate_push"))
async def push(
    request: Request,
    body: PushRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Push local sync entries; returns accepted entries and any conflicts.

    Requires: Bearer token + X-Device-Id header.
    Emits `sync:entry` to the user channel and each entry's space channels, and
    `space:entry_removed` to any space an entry was un-shared from.
    """
    user_id, device_id = current
    result = await service.push_entries(db, user_id, device_id, body.entries)
    started = time.perf_counter()

    # Un-share carries no fan-out of its own: the push only reaches the spaces
    # the entry still lists, and pull matches the same array, so members would
    # keep a withdrawn entry forever.
    for w in result.withdrawals:
        for space_id in w.space_ids:
            await rt.publish_space_entry_removed(
                redis, space_id, w.client_id, w.entry_type, user_id,
                removed_by=user_id, origin_device=device_id, trace_id=str(w.trace_id), removal=w.removals.get(space_id),
            )

    # Every channel gets the whole row; the hub trims it to what each socket may see
    # (`realtime._trim_entry_for`).
    for entry in result.saved:
        await rt.publish_sync_entry(
            redis, user_id, device_id, entry.model_dump(mode="json"), [str(s) for s in entry.space_ids]
        )
        log_step("published", trace_id=str(entry.trace_id), spaces=len(entry.space_ids))
    if result.saved:
        metrics.push_ms.observe((time.perf_counter() - started) * 1000, stage="publish")

    return PushResponse(accepted=result.accepted, conflicts=result.conflicts)


@router.get("/pull", response_model=PullResponse)
@limiter.limit(rate("rate_pull"))
async def pull(
    request: Request,
    after_ts: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    entry_type: Annotated[str, Query()] = "all",
    max_format: Annotated[int, Query(ge=2, le=3)] = 2,
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Pull sync entries changed after a timestamp, with pagination cursor.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, _ = current
    entries, removed, next_cursor = await service.pull_entries(
        db, user_id, after_ts, limit, entry_type, max_format
    )
    return PullResponse(
        entries=entries,
        removals=[RemovalOut.model_validate(r) for r in removed],
        next_cursor=next_cursor,
        removals_incomplete=service.removals_incomplete(after_ts),
    )


@router.post("/cursor", status_code=204)
@limiter.limit(rate("rate_cursor"))
async def update_cursor(
    request: Request,
    body: CursorUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Advance the calling device's sync cursor to the given server timestamp.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, device_id = current
    await service.update_cursor(db, device_id, user_id, body.last_server_ts)


@router.get("/breakdown", response_model=BreakdownOut)
async def breakdown(
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Live-row counts for the account, split by kind, from one aggregate query.

    Requires: Bearer token + X-Device-Id header.
    Answers the account screen's cloud bar without paging every row down to the
    client to count there. Own rows only; tombstones excluded.
    """
    user_id, _ = current
    return await service.account_breakdown(db, user_id)

