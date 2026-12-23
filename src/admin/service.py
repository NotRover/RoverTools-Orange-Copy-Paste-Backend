"""Totals for the whole service, and erasing one account. Everything else an admin does
to an account is in `users.py`.
"""

import logging
import uuid
from typing import Awaitable, cast

from redis.asyncio import Redis
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src import realtime, supabase_admin
from src.accounts.models import AccountOverride
from src.admin.schemas_v1 import StatsResponse
from src.announcements.models import Announcement
from src.auth.models import Device, Profile
from src.blobs.models import Blob
from src.user_settings.models import UserSettings
from src.spaces.models import (
    Space,
    SpaceComment,
    SpaceEntryRemoval,
    SpaceInvite,
    SpaceJoinRequest,
    SpaceMembership,
)
from src.spaces.service import require_rekey
from src.sync.models import SyncCursor, SyncEntry
from src.tracing.models import SyncAction, SyncDelivery
from src.keys.models import AccountKeys

logger = logging.getLogger(__name__)


# ── Stats ─────────────────────────────────────────────────────────────────────


async def _online_device_count(redis: Redis) -> int:
    """Cluster-wide online devices, summed from Redis presence sets."""
    total = 0
    try:
        async for key in redis.scan_iter(match="user:*:devices", count=200):
            total += await cast("Awaitable[int]", redis.scard(key))
    except Exception:
        return 0
    return total


async def get_stats(db: AsyncSession, redis: Redis) -> StatsResponse:
    users_total = (await db.scalar(select(func.count()).select_from(Profile))) or 0
    devices_total = (await db.scalar(select(func.count()).select_from(Device))) or 0
    devices_active = (await db.scalar(select(func.count()).select_from(Device).where(Device.revoked.is_(False)))) or 0
    entries_total = (await db.scalar(select(func.count()).select_from(SyncEntry))) or 0
    entries_deleted = (
        await db.scalar(select(func.count()).select_from(SyncEntry).where(SyncEntry.deleted_at.isnot(None)))
    ) or 0
    blobs_total = (await db.scalar(select(func.count()).select_from(Blob))) or 0
    blobs_confirmed = (await db.scalar(select(func.count()).select_from(Blob).where(Blob.confirmed.is_(True)))) or 0
    storage_bytes = (
        await db.scalar(select(func.coalesce(func.sum(Blob.size_bytes), 0)).where(Blob.confirmed.is_(True)))
    ) or 0

    redis_memory: int | None = None
    try:
        info = await redis.info("memory")
        redis_memory = info.get("used_memory")
    except Exception:
        pass

    return StatsResponse(
        users_total=users_total,
        devices_total=devices_total,
        devices_active=devices_active,
        devices_online=await _online_device_count(redis),
        entries_total=entries_total,
        entries_deleted=entries_deleted,
        blobs_total=blobs_total,
        blobs_confirmed=blobs_confirmed,
        storage_bytes_used=storage_bytes,
        redis_memory_bytes=redis_memory,
    )


# ── Erasing an account ────────────────────────────────────────────────────────


async def delete_user(db: AsyncSession, redis: Redis, user_id: uuid.UUID) -> None:
    """Delete everything an account owns here, then its Supabase login.

    Order matters. Entries point at devices and spaces point at their owner, so
    both go before the profile; deleting the profile first is what used to fail for
    anybody who had ever synced. One transaction, so a failure leaves the account
    whole. Safe to run again: if only the Supabase call failed, the second run finds
    no profile and goes straight to it.

    Spaces the account owns close, because nobody else can manage them. In spaces it
    only joined, its items go and the owner's app is told to replace the Space Key.
    """
    supabase_admin.require_config()  # refuse now, not after the data has gone
    owned = (await db.scalars(select(Space).where(Space.owner_id == user_id))).all()
    owned_ids = {s.id for s in owned}
    joined = (
        await db.scalars(
            select(Space)
            .join(SpaceMembership, SpaceMembership.space_id == Space.id)
            .where(SpaceMembership.user_id == user_id, Space.owner_id != user_id)
        )
    ).all()
    # Read now: the rows are gone by the time their members are told.
    audience = (
        await db.execute(
            select(SpaceMembership.space_id, SpaceMembership.user_id).where(
                SpaceMembership.space_id.in_(owned_ids), SpaceMembership.user_id != user_id
            )
        )
    ).all()

    await db.execute(delete(SpaceMembership).where(SpaceMembership.user_id == user_id))
    for space in joined:
        await require_rekey(db, space)
    await db.flush()

    # blobs outlive the profile: unconfirming them hands each R2 object to the
    # hourly reaper, which needs the row to find it.
    await db.execute(update(Blob).where(Blob.user_id == user_id).values(confirmed=False))
    for stmt in (
        delete(SyncEntry).where(SyncEntry.user_id == user_id),
        delete(SyncAction).where(SyncAction.user_id == user_id),
        delete(SyncDelivery).where(SyncDelivery.user_id == user_id),
        delete(SyncCursor).where(SyncCursor.user_id == user_id),
        delete(AccountOverride).where(AccountOverride.user_id == user_id),
        delete(AccountKeys).where(AccountKeys.user_id == user_id),
        delete(UserSettings).where(UserSettings.user_id == user_id),
        delete(SpaceComment).where(SpaceComment.author_id == user_id),
        delete(SpaceEntryRemoval).where(
            or_(SpaceEntryRemoval.author_id == user_id, SpaceEntryRemoval.space_id.in_(owned_ids))
        ),
        delete(SpaceJoinRequest).where(SpaceJoinRequest.user_id == user_id),
        delete(SpaceInvite).where(
            or_(SpaceInvite.inviter_id == user_id, SpaceInvite.invitee_user_id == user_id)
        ),
        delete(Announcement).where(Announcement.user_id == user_id),
        # Memberships, invites, requests and comments of these spaces cascade.
        delete(Space).where(Space.owner_id == user_id),
        delete(Device).where(Device.user_id == user_id),
        delete(Profile).where(Profile.id == user_id),
    ):
        await db.execute(stmt)
    await db.commit()
    logger.info(
        "account deleted",
        extra={"fields": {"user_id": str(user_id), "spaces_closed": len(owned), "spaces_left": len(joined)}},
    )

    for space_id, member_id in audience:
        await realtime.publish_membership_changed_to_user(redis, str(member_id), str(space_id), "deleted")
    for space in joined:
        await realtime.publish_space_membership_changed(redis, str(space.id), "left", str(user_id))
    await supabase_admin.delete_user(str(user_id))
