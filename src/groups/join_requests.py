"""Join requests - what redeeming a group's invite code produces now.

The code is a multi-use bearer capability: one per group, eight characters, no
rotate route. Redeeming it used to grant membership outright, so a forwarded mail
or a screenshot in a group chat was a silent join and the owner found out by
noticing a name in the member list. The code was doing two jobs, introduction and
authorisation. This module is the second one.

Addressed invites do not come through here. The owner naming an email *is* the
approval, and that path already pre-wraps the key.

Approval is what makes this faster rather than slower. A code-joiner always had
to wait for somebody's app to wrap a Group Key for them - they just waited inside
the group, looking at nothing. Whoever approves is by definition online and
holding the ring at that instant, so the wrap goes out with the decision and the
requester lands able to read.

Status lifecycle: pending -> approved | declined. A declined row is kept: with the
unique index on (group_id, user_id) it is what stops somebody who still holds the
code from knocking again.
"""

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.models import Profile
from src.keys import service as keys
from src.groups import member_lists
from src.groups import service as groups_service
from src.groups.models import Group, GroupJoinRequest, GroupMembership
from src.groups.schemas_v1 import AdmitIn, JoinRequestOut, MyJoinRequestOut


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


# ── Policy ──────────────────────────────────────────────────────────────


async def _role_of(db: AsyncSession, group_id: uuid.UUID, uid: uuid.UUID) -> str | None:
    return await db.scalar(
        select(GroupMembership.role).where(
            GroupMembership.group_id == group_id, GroupMembership.user_id == uid
        )
    )


async def _require_approver(db: AsyncSession, group_id: uuid.UUID, uid: uuid.UUID) -> Group:
    s = await db.scalar(select(Group).where(Group.id == group_id))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")
    if not groups_service.may_approve(s, await _role_of(db, group_id, uid)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the owner can approve join requests for this group",
        )
    return s


# ── Service ─────────────────────────────────────────────────────────────


async def _to_out(db: AsyncSession, r: GroupJoinRequest, s: Group) -> JoinRequestOut:
    p = await db.scalar(select(Profile).where(Profile.id == r.user_id))
    return JoinRequestOut(
        id=r.id,
        group_id=r.group_id,
        group_name=s.name,
        user_id=r.user_id,
        display_name=p.display_name if p else "",
        avatar_url=p.avatar_url if p else None,
        status=r.status,
        created_at=r.created_at,
        identity_pubkey=p.identity_pubkey if p else None,
    )


async def request_join(
    db: AsyncSession, user_id: str, invite_code: str
) -> tuple[Group, GroupJoinRequest | None, str]:
    """Redeem an invite code as a request to join, not as a join.

    Returns the group, the request row when one is now pending, and the status
    to report. Four answers, and only one of them is new work:

    - already a member: `"member"`, and no row. Re-pasting a code you already
      used should be a no-op, not an error.
    - a pending row exists: `"pending"`, that row, and nothing published. The
      unique index makes this the collision case rather than a second knock.
    - a declined row exists: `"declined"`. The row is left exactly as it is,
      which is the point of keeping it.
    - otherwise: a fresh pending row.
    """
    uid = uuid.UUID(user_id)
    code = groups_service.normalize_invite_code(invite_code)
    s = await db.scalar(select(Group).where(Group.invite_code == code))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid invite code")

    if s.invite_expires_at and s.invite_expires_at < _now_ms():
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="Invite code expired")

    if await _role_of(db, s.id, uid) is not None:
        return s, None, "member"

    existing = await db.scalar(
        select(GroupJoinRequest).where(
            GroupJoinRequest.group_id == s.id, GroupJoinRequest.user_id == uid
        )
    )
    if existing:
        if existing.status == "pending":
            return s, existing, "pending"
        if existing.status == "declined":
            return s, None, "declined"
        # 'approved' without a membership means the member left afterwards.
        # Leaving them locked out of a code they hold would be a dead end, so
        # the spent row is reopened rather than duplicated.
        existing.status = "pending"
        existing.wrapped_group_keys = None
        existing.wrapped_by = None
        existing.decided_at = None
        existing.decided_by = None
        existing.created_at = _now_ms()
        await db.commit()
        return s, existing, "pending"

    row = GroupJoinRequest(group_id=s.id, user_id=uid, status="pending", created_at=_now_ms())
    db.add(row)
    await db.commit()
    return s, row, "pending"


async def list_requests(
    db: AsyncSession, group_id: uuid.UUID, requesting_user_id: str
) -> list[JoinRequestOut]:
    """Pending requests on one group, for somebody who may approve them."""
    uid = uuid.UUID(requesting_user_id)
    s = await _require_approver(db, group_id, uid)
    rows = await db.scalars(
        select(GroupJoinRequest)
        .where(GroupJoinRequest.group_id == group_id, GroupJoinRequest.status == "pending")
        .order_by(GroupJoinRequest.created_at)
    )
    return [await _to_out(db, r, s) for r in rows.all()]


async def list_my_requests(db: AsyncSession, requesting_user_id: str) -> list[MyJoinRequestOut]:
    uid = uuid.UUID(requesting_user_id)
    rows = (
        await db.execute(
            select(GroupJoinRequest, Group.name)
            .join(Group, Group.id == GroupJoinRequest.group_id)
            .where(GroupJoinRequest.user_id == uid, GroupJoinRequest.status == "pending")
            .order_by(GroupJoinRequest.created_at)
        )
    ).all()
    return [
        MyJoinRequestOut(group_id=r.group_id, group_name=name, created_at=r.created_at)
        for r, name in rows
    ]


async def _pending_row(
    db: AsyncSession, group_id: uuid.UUID, request_id: uuid.UUID
) -> GroupJoinRequest:
    r = await db.scalar(
        select(GroupJoinRequest).where(
            GroupJoinRequest.id == request_id, GroupJoinRequest.group_id == group_id
        )
    )
    if not r:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found")
    if r.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"Request already {r.status}"
        )
    return r


async def approve(
    db: AsyncSession,
    group_id: uuid.UUID,
    request_id: uuid.UUID,
    requesting_user_id: str,
    wrapped_group_keys: str | None,
    admission: AdmitIn | None = None,
) -> tuple[Group, GroupJoinRequest]:
    """Let the requester in, handing over the Group Key in the same breath.

    The wrap is what makes this one step instead of two: the approver is holding
    the ring right now - they are the one clicking - so the membership is created
    with a key already in it and the new member can read the group immediately.
    """
    uid = uuid.UUID(requesting_user_id)
    s = await _require_approver(db, group_id, uid)
    r = await _pending_row(db, group_id, request_id)

    if admission is not None:
        keys.require_enabled()
        await member_lists.check_admission(db, s, uid, r.user_id, admission)
    await groups_service.add_membership(
        db,
        s,
        r.user_id,
        admission=(admission.approval, admission.ring_wrap) if admission else None,
        wrapped_group_keys=wrapped_group_keys,
        wrapped_by=uid if wrapped_group_keys else None,
    )
    r.status = "approved"
    r.decided_at = _now_ms()
    r.decided_by = uid
    # The wrap has moved into the membership row; a spent request has no reason
    # to keep key material around.
    r.wrapped_group_keys = None
    r.wrapped_by = None
    await db.commit()
    return s, r


async def decline(
    db: AsyncSession, group_id: uuid.UUID, request_id: uuid.UUID, requesting_user_id: str
) -> tuple[Group, GroupJoinRequest]:
    """Turn a request down. The row stays, which is what keeps the code spent."""
    uid = uuid.UUID(requesting_user_id)
    s = await _require_approver(db, group_id, uid)
    r = await _pending_row(db, group_id, request_id)
    r.status = "declined"
    r.decided_at = _now_ms()
    r.decided_by = uid
    await db.commit()
    return s, r
