"""The routes the admin dashboard (`src/web/dashboard/`) stands on. Mounted under `/internal/v1/admin`.

Every write needs a reason and leaves an audit record. Looking somebody up leaves one
too: the people with this access should be able to answer for it.
"""

import time
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import realtime, operating_settings, supabase_admin
from src.accounts import service as accounts
from src.accounts.models import Plan
from src.admin import docker, host, users
from src.admin.access import Actor, audit, require
from src.admin.models import AdminAudit, AdminUser
from src.admin.schemas_v1 import (
    AdminOut,
    AdminUpsert,
    AuditOut,
    AuditPage,
    DeletionPreview,
    DeletionScheduled,
    DockerOut,
    LimitRequest,
    PlanOut,
    PlanRequest,
    PlanUpsert,
    ReasonCount,
    ReasonRequest,
    ServerOut,
    SettingOut,
    SettingRequest,
    SignedOut,
    SignOutRequest,
    SyncHealth,
    UserDetail,
    UsersPage,
    WhoAmI,
)
from src.auth.models import Profile
from src.database import get_db
from src.dependencies import get_redis
from src.tracing import service as tracing
from src.tracing.models import SyncAction, SyncDelivery
from src.tracing.schemas_v1 import ActionOut, ActionsPage, TraceOut

router = APIRouter()

Db = Annotated[AsyncSession, Depends(get_db)]
Cache = Annotated[Redis, Depends(get_redis)]


@router.get("/me", response_model=WhoAmI)
async def me(actor: Actor = Depends(require("view"))):
    return WhoAmI(name=actor.name, role=actor.role)


# ── Users ─────────────────────────────────────────────────────────────────────


@router.get("/users", response_model=UsersPage, dependencies=[Depends(require("view"))])
async def list_users(
    db: Db,
    search: Annotated[str | None, Query(max_length=320)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """By email, name, account id or device id."""
    return await users.find(db, search, offset, limit)


@router.get("/users/{user_id}", response_model=UserDetail, dependencies=[Depends(require("view", "user.view"))])
async def get_user(user_id: uuid.UUID, db: Db, redis: Cache):
    return await users.detail(db, redis, user_id)


@router.post("/users/{user_id}/suspend", status_code=204)
async def suspend(user_id: uuid.UUID, body: ReasonRequest, db: Db, redis: Cache, actor: Actor = Depends(require("support"))):
    """Takes effect on the next request, and closes live connections now."""
    await users.set_suspended(db, redis, actor, user_id, True, body.reason)


@router.post("/users/{user_id}/restore", status_code=204)
async def restore(user_id: uuid.UUID, body: ReasonRequest, db: Db, redis: Cache, actor: Actor = Depends(require("support"))):
    await users.set_suspended(db, redis, actor, user_id, False, body.reason)


@router.post("/users/{user_id}/sign-out", response_model=SignedOut)
async def sign_out(user_id: uuid.UUID, body: SignOutRequest, db: Db, redis: Cache, actor: Actor = Depends(require("support"))):
    return SignedOut(devices=await users.sign_out(db, redis, actor, user_id, body.device_id, body.reason))


@router.post("/users/{user_id}/resend-confirmation", status_code=204,
             dependencies=[Depends(require("support", "user.resend_confirmation"))])
async def resend_confirmation(user_id: uuid.UUID, db: Db):
    email = await db.scalar(select(Profile.email).where(Profile.id == user_id))
    if not email:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No email on this account")
    await supabase_admin.resend_confirmation(email)


@router.put("/users/{user_id}/limits/{key}", status_code=204)
async def set_limit(
    user_id: uuid.UUID, key: str, body: LimitRequest, db: Db, redis: Cache, actor: Actor = Depends(require("support"))
):
    await users.set_override(db, redis, actor, user_id, key, body.value, body.reason, body.expires_at)


@router.post("/users/{user_id}/limits/{key}/clear", status_code=204)
async def clear_limit(
    user_id: uuid.UUID, key: str, body: ReasonRequest, db: Db, redis: Cache, actor: Actor = Depends(require("support"))
):
    await users.set_override(db, redis, actor, user_id, key, None, body.reason, None)


@router.put("/users/{user_id}/plan", status_code=204)
async def set_plan(user_id: uuid.UUID, body: PlanRequest, db: Db, redis: Cache, actor: Actor = Depends(require("operate"))):
    await users.set_plan(db, redis, actor, user_id, body.plan, body.until, body.reason)


@router.get("/users/{user_id}/deletion", response_model=DeletionPreview, dependencies=[Depends(require("view"))])
async def preview_deletion(user_id: uuid.UUID, db: Db):
    return await users.deletion_preview(db, user_id)


@router.post("/users/{user_id}/deletion", response_model=DeletionScheduled)
async def schedule_deletion(user_id: uuid.UUID, body: ReasonRequest, db: Db, redis: Cache, actor: Actor = Depends(require("operate"))):
    """Closes the account now and erases it after `account_delete_days`."""
    return DeletionScheduled(delete_after=await users.schedule_deletion(db, redis, actor, user_id, body.reason))


@router.post("/users/{user_id}/deletion/cancel", status_code=204)
async def cancel_deletion(user_id: uuid.UUID, body: ReasonRequest, db: Db, actor: Actor = Depends(require("operate"))):
    await users.cancel_deletion(db, actor, user_id, body.reason)


# ── Plans ─────────────────────────────────────────────────────────────────────


@router.get("/plans", response_model=list[PlanOut], dependencies=[Depends(require("view"))])
async def list_plans(db: Db):
    counts = dict((await db.execute(select(Profile.plan_key, func.count()).group_by(Profile.plan_key))).tuples().all())
    return [
        PlanOut(key=p.key, name=p.name, limits=p.limits, accounts=counts.get(p.key, 0))
        for p in (await db.scalars(select(Plan).order_by(Plan.key))).all()
    ]


@router.put("/plans/{key}", status_code=204)
async def put_plan(key: str, body: PlanUpsert, db: Db, redis: Cache, actor: Actor = Depends(require("operate"))):
    if not key.replace("-", "").isalnum() or len(key) > 32 or key != key.lower():
        raise HTTPException(status_code=422, detail="A plan key is lowercase letters, digits and hyphens")
    for limit_key, value in body.limits.items():
        if limit_key not in accounts.PER_ACCOUNT:
            raise HTTPException(status_code=422, detail=f"{limit_key} is not a per-account limit")
        try:
            operating_settings.REGISTRY[limit_key].check(value)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{limit_key} {exc}") from exc
    row = await db.get(Plan, key)
    before = {"name": row.name, "limits": row.limits} if row else None
    if row:
        row.name, row.limits = body.name, body.limits
    else:
        db.add(Plan(key=key, name=body.name, limits=body.limits))
    audit(db, actor, "plan.set", key, body.reason, before, {"name": body.name, "limits": body.limits})
    await db.commit()
    accounts.forget()
    await operating_settings.announce(redis, "settings")


# ── Settings ──────────────────────────────────────────────────────────────────


@router.get("/settings", response_model=list[SettingOut], dependencies=[Depends(require("view"))])
async def list_settings():
    numeric = {k: not s.choices and s.high > 0 for k, s in operating_settings.REGISTRY.items()}
    return [
        SettingOut(
            key=k, about=s.about, value=operating_settings.get(k), default=operating_settings.default(k),
            locked=operating_settings.locked(k), per_account=s.per_account, low=s.low if numeric[k] else None,
            high=s.high if numeric[k] else None, choices=list(s.choices),
        )
        for k, s in operating_settings.REGISTRY.items()
    ]


@router.put("/settings/{key}", status_code=204)
async def put_setting(key: str, body: SettingRequest, db: Db, redis: Cache, actor: Actor = Depends(require("operate"))):
    """Applies at once, in every process. To undo one, send the `before` value from its
    audit record; null restores the default."""
    spec = operating_settings.REGISTRY.get(key)
    if spec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such setting")
    if operating_settings.locked(key):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Set in the server's environment")
    row = await db.get(operating_settings.OperatingSetting, key)
    before = {"value": row.value if row else None}
    if body.value is None:
        if row:
            await db.delete(row)
    else:
        try:
            value = spec.check(body.value)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        now = int(time.time() * 1000)
        if row:
            row.value, row.updated_at, row.updated_by = value, now, actor.name
        else:
            db.add(operating_settings.OperatingSetting(key=key, value=value, updated_at=now, updated_by=actor.name))
    audit(db, actor, "setting.set", key, body.reason, before, {"value": body.value})
    await db.commit()
    await operating_settings.refresh(db)
    await operating_settings.announce(redis)


# ── Following an item, and overall health ─────────────────────────────────────


@router.get("/actions", response_model=ActionsPage)
async def find_actions(
    request: Request,
    db: Db,
    user_id: uuid.UUID | None = None,
    device_id: uuid.UUID | None = None,
    trace_id: uuid.UUID | None = None,
    item_id: Annotated[str | None, Query(max_length=36)] = None,
    result: Annotated[str | None, Query(pattern="^(accepted|refused)$")] = None,
    before: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    actor: Actor = Depends(require("view")),
):
    rows = await tracing.find_actions(
        db, user_id=user_id, device_id=device_id, trace_id=trace_id, item_id=item_id,
        result=result, before=before, limit=limit,
    )
    out = ActionsPage(
        actions=[ActionOut.model_validate(r) for r in rows], next_before=rows[-1].id if len(rows) == limit else None
    )
    # Ids only, so the filters are safe to keep. The audited target is the account.
    audit(db, actor, "actions.search", str(user_id) if user_id else None, after=dict(request.query_params))
    await db.commit()
    return out


@router.get("/traces/{trace_id}", response_model=list[TraceOut], dependencies=[Depends(require("view", "trace.view"))])
async def get_trace(trace_id: uuid.UUID, db: Db):
    """Every action under one trace id, and which devices have the result."""
    rows = await tracing.find_actions(db, trace_id=trace_id, limit=20)
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trace not found")
    return [await tracing.trace(db, r) for r in rows]


@router.get("/health/sync", response_model=SyncHealth, dependencies=[Depends(require("view"))])
async def sync_health(db: Db, hours: Annotated[int, Query(ge=1, le=72)] = 24):
    now = int(time.time() * 1000)
    since = now - hours * 3600 * 1000
    groups = (await db.execute(
        select(SyncAction.result, SyncAction.action, SyncAction.reason, func.count())
        .where(SyncAction.at >= since).group_by(SyncAction.result, SyncAction.action, SyncAction.reason)
    )).tuples().all()
    live = (SyncDelivery.at >= since, SyncDelivery.delivered_at.is_not(None))
    p50, p95 = (await db.execute(
        select(
            func.percentile_cont(0.5).within_group(SyncDelivery.ms),
            func.percentile_cont(0.95).within_group(SyncDelivery.ms),
        ).where(*live, SyncDelivery.result == "applied")
    )).one()
    rejected = (await db.execute(
        select(func.coalesce(SyncDelivery.reason, ""), func.count())
        .where(SyncDelivery.at >= since, SyncDelivery.result == "rejected").group_by(SyncDelivery.reason)
    )).tuples().all()
    return SyncHealth(
        hours=hours,
        accepted=sum(n for result, _, _, n in groups if result == "accepted"),
        refused=[ReasonCount(action=a, reason=r or "", count=n) for result, a, r, n in groups if result == "refused"],
        # A minute's grace: confirmations are sent in batches.
        unconfirmed=await db.scalar(
            select(func.count()).select_from(SyncDelivery)
            .where(*live, SyncDelivery.result.is_(None), SyncDelivery.delivered_at < now - 60_000)
        ) or 0,
        rejected=[ReasonCount(action="receive", reason=r, count=n) for r, n in rejected],
        apply_ms_p50=round(p50) if p50 is not None else None,
        apply_ms_p95=round(p95) if p95 is not None else None,
        live_connections=realtime.live_connections(),
    )


# ── The server itself ─────────────────────────────────────────────────────────


@router.get("/server", response_model=ServerOut, dependencies=[Depends(require("view"))])
async def server(redis: Cache):
    try:
        now = host.read()
    except OSError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="server_stats_unavailable") from exc
    now.history = await host.history(redis)
    return now


@router.get("/docker", response_model=DockerOut, dependencies=[Depends(require("view"))])
async def docker_overview():
    return await docker.overview()


# ── Admins and the audit log ──────────────────────────────────────────────────


@router.get("/admins", response_model=list[AdminOut], dependencies=[Depends(require("view"))])
async def list_admins(db: Db):
    return [AdminOut.model_validate(a) for a in (await db.scalars(select(AdminUser).order_by(AdminUser.name))).all()]


@router.put("/admins/{user_id}", status_code=204)
async def put_admin(user_id: uuid.UUID, body: AdminUpsert, db: Db, actor: Actor = Depends(require("operate"))):
    row = await db.get(AdminUser, user_id)
    if row and row.role == "operate" and body.role != "operate":
        await _keep_one_operator(db)
    before = {"role": row.role, "name": row.name} if row else None
    if row:
        row.role, row.name = body.role, body.name
    else:
        db.add(AdminUser(user_id=user_id, role=body.role, name=body.name, created_at=int(time.time() * 1000)))
    audit(db, actor, "admin.grant", str(user_id), body.reason, before, {"role": body.role, "name": body.name})
    await db.commit()


@router.post("/admins/{user_id}/remove", status_code=204)
async def remove_admin(user_id: uuid.UUID, body: ReasonRequest, db: Db, actor: Actor = Depends(require("operate"))):
    row = await db.get(AdminUser, user_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not an admin")
    if row.role == "operate":
        await _keep_one_operator(db)
    audit(db, actor, "admin.remove", str(user_id), body.reason, {"role": row.role, "name": row.name}, None)
    await db.delete(row)
    await db.commit()


async def _keep_one_operator(db: AsyncSession) -> None:
    operators = (await db.scalars(select(AdminUser.user_id).where(AdminUser.role == "operate").with_for_update())).all()
    if len(operators) <= 1:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Name another operator first")


@router.get("/audit", response_model=AuditPage, dependencies=[Depends(require("view"))])
async def audit_log(
    db: Db,
    target: Annotated[str | None, Query(max_length=128)] = None,
    actor_name: Annotated[str | None, Query(max_length=128)] = None,
    before: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    q = select(AdminAudit).order_by(AdminAudit.id.desc()).limit(limit)
    if target:
        q = q.where(AdminAudit.target == target)
    if actor_name:
        q = q.where(AdminAudit.actor == actor_name)
    if before:
        q = q.where(AdminAudit.id < before)
    rows = (await db.scalars(q)).all()
    return AuditPage(
        records=[AuditOut.model_validate(r) for r in rows], next_before=rows[-1].id if len(rows) == limit else None
    )
