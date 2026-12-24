"""Addressed group invites — the persistent counterpart to bearer invite codes.

An invite targets one email. It survives the invitee being offline and gives
the inviter visibility into its fate. Creating one for an address that belongs to
an account publishes `invite:received` to the invitee and sends a best-effort
email carrying the group's short code as the fallback join path. An address
nobody has signed up with gets the same answer and a pending row, but no event
and no email: the response must not tell the inviter whether an address is
registered, and mailing strangers is not something an invite is for. Should that
address sign up later, the row matches their token's email claim like any other.
Accepting joins the group directly by invite id.

Status lifecycle: pending → accepted | declined (invitee) | revoked (inviter).
Expiry is judged against `expires_at` at read/accept time rather than by a
background transition, so no sweeper is needed.
"""

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import BackgroundTasks, HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import email, realtime as rt
from src.auth.models import Profile
from src.keys.models import AccountKeys
from src.groups.models import Group, GroupInvite, GroupMembership
from src.groups.schemas_v1 import InviteOut

_INVITE_TTL_HOURS = 72
# A re-invite inside this window refreshes the row but sends no second email.
_EMAIL_RESEND_COOLDOWN_MS = 10 * 60 * 1000


def now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


# ── Service ─────────────────────────────────────────────────────────────


async def invite_to_out(
    db: AsyncSession, inv: GroupInvite, s: Group | None = None, *, for_inviter: bool = False
) -> InviteOut:
    if s is None:
        s = await db.scalar(select(Group).where(Group.id == inv.group_id))
    inviter = await db.scalar(select(Profile).where(Profile.id == inv.inviter_id))
    invitee_pubkey = invitee_v3 = None
    if for_inviter and inv.invitee_user_id is not None:
        # Only an account with keys to approve. One without looks like no account at all.
        invitee_v3 = await db.scalar(
            select(AccountKeys.user_id).where(AccountKeys.user_id == inv.invitee_user_id)
        )
        invitee_pubkey = await db.scalar(
            select(Profile.identity_pubkey).where(Profile.id == inv.invitee_user_id)
        )
    return InviteOut(
        id=inv.id,
        group_id=inv.group_id,
        group_name=s.name if s else "",
        inviter_id=inv.inviter_id,
        inviter_name=inviter.display_name if inviter else "",
        invitee_email=inv.invitee_email,
        status=inv.status,
        created_at=inv.created_at,
        expires_at=inv.expires_at,
        invitee_identity_pubkey=invitee_pubkey,
        invitee_user_id=invitee_v3,
        has_group_key=inv.wrapped_group_keys is not None,
    )


async def create_invite(
    db: AsyncSession,
    redis: Redis,
    background: BackgroundTasks,
    group: Group,
    inviter_id: str,
    invitee_email: str,
) -> InviteOut:
    """Create (or refresh) a pending invite from `inviter_id` to `invitee_email`
    for `group`. When the address belongs to an account, notify the invitee over
    WS and queue the invite email (not again within the resend cooldown). The
    response is the same shape either way. Callers have already verified the
    inviter may invite."""
    now = now_ms()
    normalized = invitee_email.lower()
    inviter_uuid = uuid.UUID(inviter_id)

    invitee = await db.scalar(select(Profile).where(Profile.email == normalized))
    # An unknown address is not an error: answering differently for it would
    # turn this route into a lookup of who has an account. The row is created
    # the same way; only the event and the email below depend on `invitee`.
    if invitee is not None:
        if invitee.id == inviter_uuid:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="That's your own email")

        already_member = await db.scalar(
            select(GroupMembership).where(
                GroupMembership.group_id == group.id, GroupMembership.user_id == invitee.id
            )
        )
        if already_member:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Already a member")

    # One live invite per (group, email): refresh the pending row instead of
    # stacking duplicates the invitee would see as repeated notifications.
    invite = await db.scalar(
        select(GroupInvite).where(
            GroupInvite.group_id == group.id,
            GroupInvite.invitee_email == normalized,
            GroupInvite.status == "pending",
        )
    )
    expires_at = int((datetime.now(UTC) + timedelta(hours=_INVITE_TTL_HOURS)).timestamp() * 1000)
    # Every refresh pushes `expires_at` a full TTL out, so the last refresh was
    # at `expires_at - TTL`. Pressing "invite" repeatedly must not be a way to
    # mail somebody over and over.
    recently_sent = invite is not None and (
        now - (invite.expires_at - _INVITE_TTL_HOURS * 3600 * 1000) < _EMAIL_RESEND_COOLDOWN_MS
    )
    invitee_id = invitee.id if invitee is not None else None
    if invite:
        invite.expires_at = expires_at
        invite.invitee_user_id = invitee_id
        # A re-invite starts the handover again: the ring may have rotated since,
        # and attaching the new one is the inviter's next call.
        invite.wrapped_group_keys = invite.approval = invite.ring_wrap = None
    else:
        invite = GroupInvite(
            group_id=group.id,
            inviter_id=inviter_uuid,
            invitee_email=normalized,
            invitee_user_id=invitee_id,
            status="pending",
            created_at=now,
            expires_at=expires_at,
        )
        db.add(invite)
    await db.commit()
    await db.refresh(invite)

    out = await invite_to_out(db, invite, group, for_inviter=True)
    if invitee is None:
        return out

    # The invitee's copy does not carry their own public key back to them, nor the
    # inviter's wrap state - both are the inviter's business.
    await rt.publish_invite_received(
        redis,
        str(invitee.id),
        out.model_dump(mode="json", exclude={"invitee_identity_pubkey", "invitee_user_id", "has_group_key"}),
    )

    if recently_sent:
        return out
    inviter = await db.scalar(select(Profile).where(Profile.id == inviter_uuid))
    background.add_task(email.send_sharing_invite, normalized, "", inviter.display_name if inviter else "")
    return out


def _is_expired(inv: GroupInvite) -> bool:
    return inv.expires_at < now_ms()


async def get_invite_for_invitee(db: AsyncSession, invite_id: uuid.UUID, claims: dict) -> GroupInvite:
    inv = await db.scalar(select(GroupInvite).where(GroupInvite.id == invite_id))
    if not inv:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found")
    uid = uuid.UUID(claims["sub"])
    caller_email = (claims.get("email") or "").lower()
    if inv.invitee_user_id != uid and (not caller_email or inv.invitee_email != caller_email):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your invite")
    if inv.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Invite already {inv.status}")
    if _is_expired(inv):
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="Invite expired")
    return inv
