import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import get_db
from src.dependencies import get_current_user_id
from src.limiter import limiter
from src.operating_settings import rate
from src.sync.schemas_v1 import CLIENT_ID_PATTERN
from src.tracing import service
from src.tracing.schemas_v1 import ActionOut, ActionsPage, ReceiptsRequest, TraceOut

router = APIRouter(prefix="/sync", tags=["sync"])


@router.post("/receipts", status_code=204)
@limiter.limit(rate("rate_receipts"))
async def receipts(
    request: Request,
    body: ReceiptsRequest,
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
) -> None:
    """Report what this device did with items it received. Codes only, no text.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, device_id = current
    await service.record_receipts(db, user_id, device_id, body.receipts)


@router.get("/actions", response_model=ActionsPage)
@limiter.limit("60/minute")
async def actions(
    request: Request,
    item_id: Annotated[str | None, Query(pattern=CLIENT_ID_PATTERN)] = None,
    before: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """The account's own recent sync actions, newest first.

    Requires: Bearer token + X-Device-Id header.
    """
    rows = await service.find_actions(
        db, user_id=uuid.UUID(current[0]), item_id=item_id, before=before, limit=limit
    )
    return ActionsPage(
        actions=[ActionOut.model_validate(r) for r in rows],
        next_before=rows[-1].id if len(rows) == limit else None,
    )


@router.get("/traces/{trace_id}", response_model=TraceOut)
@limiter.limit("60/minute")
async def trace(
    request: Request,
    trace_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """One of the account's own actions, and which devices have it.

    Requires: Bearer token + X-Device-Id header. 404 for anybody else's trace.
    """
    rows = await service.find_actions(db, user_id=uuid.UUID(current[0]), trace_id=trace_id, limit=1)
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trace not found")
    return await service.trace(db, rows[0])
