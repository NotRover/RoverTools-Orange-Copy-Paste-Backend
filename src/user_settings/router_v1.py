from fastapi import APIRouter, Depends, HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import get_db
from src.dependencies import get_current_user_id, get_redis
from src.limiter import limiter
from src import realtime as rt
from src.user_settings import service
from src.user_settings.schemas_v1 import SettingsOut, SettingsPutRequest, SettingsPutResponse

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("", response_model=SettingsOut)
async def get_settings(
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Return the current user's encrypted settings blob.

    Requires: Bearer token + X-Device-Id header. Returns 404 if none stored yet.
    """
    user_id, _ = current
    row = await service.get_settings(db, user_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No settings stored yet")
    return SettingsOut(encrypted_blob=row.encrypted_blob, updated_at=row.updated_at)


@router.put("", response_model=SettingsPutResponse)
@limiter.limit("60/minute")
async def put_settings(
    request: Request,
    body: SettingsPutRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Store the encrypted settings blob.

    Without `base_updated_at`, last-write-wins by `updated_at`. With it, writes only
    over the stored blob the client merged from. A refused write answers
    `winner="server"` with the stored blob.

    Requires: Bearer token + X-Device-Id header.
    Emits `settings:updated` to the user channel when the client write wins.
    """
    user_id, device_id = current
    result = await service.put_settings(db, user_id, body)

    if result.winner == "client":
        # Notify other devices that settings changed
        await rt.publish_settings_updated(redis, user_id, result.updated_at)

    return result
