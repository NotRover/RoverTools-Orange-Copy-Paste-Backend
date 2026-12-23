"""Managing one account: find it, see it, help it, limit it, close it.

None of this can read an item, or recover one for somebody who lost both their
password and their recovery code. The server does not have the key.
"""

import time
import uuid

import httpx
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import String, cast, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src import realtime, operating_settings, supabase_admin
from src.accounts import service as accounts
from src.accounts.models import AccountOverride, Plan
from src.admin import service
from src.admin.access import Actor, audit
from src.admin.models import AdminAudit, AdminUser
from src.admin.schemas_v1 import (
    AuditOut,
    DeletionPreview,
    DeviceAdminOut,
    LimitOut,
    UserDetail,
    UserRow,
    UsersPage,
)
from src.auth.models import Device, Profile
from src.blobs.models import Blob
from src.dependencies import forget_device
from src.spaces.models import Space, SpaceMembership
from src.sync.models import SyncEntry
from src.tracing.models import SyncAction
from src.tracing.schemas_v1 import ActionOut

_DAY_MS = 24 * 3600 * 1000


def _now_ms() -> int:
    return int(time.time() * 1000)


async def _profile(db: AsyncSession, user_id: uuid.UUID, *, lock: bool = False) -> Profile:
    q = select(Profile).where(Profile.id == user_id)
    p = await db.scalar(q.with_for_update() if lock else q)
    if p is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return p


async def find(db: AsyncSession, search: str | None, offset: int, limit: int) -> UsersPage:
    """By email, name, account id or device id. One query, counts included."""
    used = (
        select(func.coalesce(func.sum(Blob.size_bytes), 0))
        .where(Blob.user_id == Profile.id, Blob.confirmed.is_(True)).scalar_subquery()
    )
    items = (
        select(func.count()).select_from(SyncEntry)
        .where(SyncEntry.user_id == Profile.id, SyncEntry.deleted_at.is_(None)).scalar_subquery()
    )
    devices = (
        select(func.count()).select_from(Device)
        .where(Device.user_id == Profile.id, Device.revoked.is_(False)).scalar_subquery()
    )
    q = select(Profile, used, items, devices)
    total = select(func.count()).select_from(Profile)
    if search:
        term = search.strip()
        # `%` and `_` typed into a search box are characters, not wildcards.
        match = or_(
            Profile.email.icontains(term, autoescape=True),
            Profile.display_name.icontains(term, autoescape=True),
            cast(Profile.id, String) == term.lower(),
            Profile.id.in_(select(Device.user_id).where(cast(Device.id, String) == term.lower())),
        )
        q, total = q.where(match), total.where(match)
    rows = (await db.execute(q.order_by(Profile.created_at.desc()).offset(offset).limit(limit))).all()
    return UsersPage(
        users=[
            UserRow(
                id=p.id, display_name=p.display_name, email=p.email, plan=p.plan_key, created_at=p.created_at,
                suspended=p.suspended_at is not None, delete_after=p.delete_after,
                storage_bytes=b, items=i, devices=d,
            )
            for p, b, i, d in rows
        ],
        total=await db.scalar(total) or 0,
    )


async def _email_confirmed(user_id: uuid.UUID) -> bool | None:
    """Supabase's answer. None when it is not configured or does not answer: the rest
    of the page is worth having without it."""
    if not supabase_admin.configured():
        return None
    try:
        account = await supabase_admin.get_user(str(user_id))
    except httpx.HTTPError:
        return None
    return bool(account and account.get("email_confirmed_at"))


async def detail(db: AsyncSession, redis: Redis, user_id: uuid.UUID) -> UserDetail:
    p = await _profile(db, user_id)
    standing = await accounts.standing(db, str(user_id))
    overrides = {
        o.key: o for o in
        (await db.scalars(select(AccountOverride).where(AccountOverride.user_id == user_id))).all()
    }
    now = _now_ms()
    page = await find(db, str(user_id), 0, 1)
    devices = (await db.scalars(
        select(Device).where(Device.user_id == user_id).order_by(Device.last_seen_at.desc())
    )).all()
    online = {str(d.id) for d in devices if await redis.exists(realtime.presence_key(str(user_id), str(d.id)))}
    actions = select(SyncAction).where(SyncAction.user_id == user_id).order_by(SyncAction.id.desc())
    refused = (await db.scalars(actions.where(SyncAction.result == "refused").limit(20))).all()
    history = await db.scalars(
        select(AdminAudit).where(AdminAudit.target == str(user_id)).order_by(AdminAudit.id.desc()).limit(50)
    )
    return UserDetail(
        **page.users[0].model_dump(),
        plan_name=standing.plan_name, plan_until=standing.plan_until, plan_in_grace=standing.in_grace,
        suspended_reason=p.suspended_reason, email_confirmed=await _email_confirmed(user_id),
        limits=[
            LimitOut(
                key=k, value=v,
                source="account" if (o := overrides.get(k)) and (o.expires_at is None or o.expires_at > now)
                else "plan or server",
                reason=o.reason if o else None, expires_at=o.expires_at if o else None,
            )
            for k, v in standing.limits.items()
        ],
        device_list=[
            DeviceAdminOut(
                id=d.id, device_name=d.device_name, platform=d.platform, app_version=d.app_version,
                revoked=d.revoked, online=str(d.id) in online, last_seen_at=d.last_seen_at, created_at=d.created_at,
            )
            for d in devices
        ],
        last_sync_at=await db.scalar(
            select(func.max(SyncAction.at)).where(SyncAction.user_id == user_id, SyncAction.result == "accepted")
        ),
        recent_refusals=[ActionOut.model_validate(a) for a in refused],
        admin_history=[AuditOut.model_validate(a) for a in history.all()],
    )


async def _cut_off(db: AsyncSession, redis: Redis, user_id: uuid.UUID) -> None:
    """Make a refusal take effect now: drop the cached device checks and close every
    live connection."""
    for device_id in (await db.scalars(select(Device.id).where(Device.user_id == user_id))).all():
        await forget_device(redis, str(user_id), str(device_id))
    await realtime.publish_account_closed(redis, str(user_id))


async def set_suspended(
    db: AsyncSession, redis: Redis, actor: Actor, user_id: uuid.UUID, suspend: bool, reason: str
) -> None:
    """Ours to enforce as well as Supabase's: a ban there stops new sign-ins, but a
    token already issued stays valid until it expires."""
    p = await _profile(db, user_id, lock=True)
    audit(db, actor, "user.suspend" if suspend else "user.restore", str(user_id), reason,
          {"suspended": p.suspended_at is not None}, {"suspended": suspend})
    p.suspended_at = _now_ms() if suspend else None
    p.suspended_reason = reason if suspend else None
    await db.commit()
    if suspend:
        await _cut_off(db, redis, user_id)
    if supabase_admin.configured():
        await supabase_admin.set_banned(str(user_id), suspend)


async def sign_out(
    db: AsyncSession, redis: Redis, actor: Actor, user_id: uuid.UUID, device_id: uuid.UUID | None, reason: str
) -> int:
    """One device, or all of them. Each signs itself out and needs the password again."""
    await _profile(db, user_id)
    q = update(Device).where(Device.user_id == user_id, Device.revoked.is_(False))
    if device_id is not None:
        q = q.where(Device.id == device_id)
    gone = (await db.scalars(q.values(revoked=True, wrapped_umk=None).returning(Device.id))).all()
    if device_id is not None and not gone:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    audit(db, actor, "user.sign_out", str(user_id), reason, None, {"devices": [str(d) for d in gone]})
    await db.commit()
    for d in gone:
        await forget_device(redis, str(user_id), str(d))
        await realtime.publish_device_revoked(redis, str(user_id), str(d))
    return len(gone)


async def _announce_account(redis: Redis, user_id: uuid.UUID) -> None:
    accounts.forget(str(user_id))
    await operating_settings.announce(redis, f"account:{user_id}")


async def set_override(
    db: AsyncSession, redis: Redis, actor: Actor, user_id: uuid.UUID,
    key: str, value: int | None, reason: str, expires_at: int | None,
) -> None:
    """`value` None removes the override."""
    if key not in accounts.PER_ACCOUNT:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such account limit")
    if value is not None:
        try:
            operating_settings.REGISTRY[key].check(value)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    await _profile(db, user_id, lock=True)
    row = await db.get(AccountOverride, (user_id, key))
    before = {"value": row.value, "expires_at": row.expires_at} if row else None
    if value is None:
        if row:
            await db.delete(row)
    elif row:
        row.value, row.reason, row.expires_at = value, reason, expires_at
    else:
        db.add(AccountOverride(
            user_id=user_id, key=key, value=value, reason=reason, expires_at=expires_at, created_at=_now_ms()
        ))
    after = None if value is None else {"value": value, "expires_at": expires_at}
    audit(db, actor, f"user.limit.{key}", str(user_id), reason, before, after)
    await db.commit()
    await _announce_account(redis, user_id)


async def set_plan(
    db: AsyncSession, redis: Redis, actor: Actor, user_id: uuid.UUID, plan: str, until: int | None, reason: str
) -> None:
    if await db.get(Plan, plan) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such plan")
    p = await _profile(db, user_id, lock=True)
    audit(db, actor, "user.plan", str(user_id), reason,
          {"plan": p.plan_key, "until": p.plan_until}, {"plan": plan, "until": until})
    p.plan_key, p.plan_until = plan, until
    await db.commit()
    await _announce_account(redis, user_id)


# ── Deletion ──────────────────────────────────────────────────────────────────


async def deletion_preview(db: AsyncSession, user_id: uuid.UUID) -> DeletionPreview:
    """What closing this account does to other people. Shown before anybody confirms."""
    await _profile(db, user_id)
    owned = select(Space.id).where(Space.owner_id == user_id)
    return DeletionPreview(
        spaces_closed=await db.scalar(select(func.count()).select_from(owned.subquery())) or 0,
        members_affected=await db.scalar(
            select(func.count(func.distinct(SpaceMembership.user_id)))
            .where(SpaceMembership.space_id.in_(owned), SpaceMembership.user_id != user_id)
        ) or 0,
        items=await db.scalar(
            select(func.count()).select_from(SyncEntry)
            .where(SyncEntry.user_id == user_id, SyncEntry.deleted_at.is_(None))
        ) or 0,
    )


async def schedule_deletion(
    db: AsyncSession, redis: Redis, actor: Actor, user_id: uuid.UUID, reason: str
) -> int:
    """Close the account now and erase it later. Returns when it will be erased."""
    supabase_admin.require_config()  # the last step needs it, so say so on day one
    if await db.get(AdminUser, user_id) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Remove them as an admin first")
    p = await _profile(db, user_id, lock=True)
    due = p.delete_after
    if due is None:
        p.delete_after = due = _now_ms() + operating_settings.get_int("account_delete_days") * _DAY_MS
        audit(db, actor, "user.delete", str(user_id), reason, None, {"delete_after": due})
    await db.commit()
    await _cut_off(db, redis, user_id)
    return due


async def cancel_deletion(db: AsyncSession, actor: Actor, user_id: uuid.UUID, reason: str) -> None:
    p = await _profile(db, user_id, lock=True)
    audit(db, actor, "user.delete.cancel", str(user_id), reason, {"delete_after": p.delete_after}, None)
    p.delete_after = None
    await db.commit()


async def erase_due(db: AsyncSession, redis: Redis) -> int:
    """Hourly, from the maintenance loop. An account that fails stays due and is tried
    again next time; it does not stop the others."""
    due = (await db.scalars(select(Profile.id).where(Profile.delete_after <= _now_ms()))).all()
    done = 0
    for user_id in due:
        try:
            await service.delete_user(db, redis, user_id)
            audit(db, Actor("maintenance", "operate"), "user.erased", str(user_id))
            await db.commit()
            done += 1
        except Exception:
            await db.rollback()
            service.logger.exception("could not erase account %s; will retry", user_id)
    return done
