"""The routes for addressed invites. What an invite is, and how it ends, is in `invites.py`."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import realtime as rt
from src.database import get_db
from src.limiter import limiter
from src.dependencies import get_active_claims, get_current_user_id, get_redis
from src.keys import service as keys
from src.spaces import invites, member_lists
from src.spaces import service as spaces_service
from src.spaces.models import Space, SpaceInvite
from src.spaces.schemas_v1 import AcceptResponse, AdmitIn, AttachKeyRequest, InviteListResponse

router = APIRouter(prefix="/invites", tags=["invites"])


@router.get("", response_model=InviteListResponse)
async def list_invites(
    db: AsyncSession = Depends(get_db),
    claims: dict = Depends(get_active_claims),
):
    """List the caller's pending received invites and their sent invites.

    Received invites match by resolved user id or by the token's email claim;
    sent invites include recent non-pending ones so the inviter sees outcomes.

    Requires: Bearer token (Supabase JWT).
    """
    uid = uuid.UUID(claims["sub"])
    caller_email = (claims.get("email") or "").lower()
    now = invites.now_ms()

    received_rows = (
        await db.scalars(
            select(SpaceInvite).where(
                SpaceInvite.status == "pending",
                SpaceInvite.expires_at > now,
                (SpaceInvite.invitee_user_id == uid)
                | (SpaceInvite.invitee_email == caller_email if caller_email else False),
            )
        )
    ).all()

    sent_rows = (
        await db.scalars(
            select(SpaceInvite)
            .where(SpaceInvite.inviter_id == uid)
            .order_by(SpaceInvite.created_at.desc())
            .limit(50)
        )
    ).all()

    return InviteListResponse(
        sent=[await invites.invite_to_out(db, i, for_inviter=True) for i in sent_rows],
        received=[await invites.invite_to_out(db, i) for i in received_rows],
    )


@router.put("/{invite_id}/key", status_code=204)
async def attach_invite_key(
    invite_id: uuid.UUID,
    body: AttachKeyRequest,
    db: AsyncSession = Depends(get_db),
    claims: dict = Depends(get_active_claims),
):
    """Attach the Space Key, wrapped for the invitee, to a pending invite.

    The inviter's client calls this right after creating the invite, using the
    `invitee_identity_pubkey` the create returned. The wrap moves into the
    membership row when the invite is accepted, which is what lets a new member
    read the space immediately rather than waiting for another member's app to be
    running.

    Inviter only, and only while the invite is pending: a spent invite has already
    handed over whatever it carried.

    Requires: Bearer token (Supabase JWT).
    """
    uid = uuid.UUID(claims["sub"])
    inv = await db.scalar(select(SpaceInvite).where(SpaceInvite.id == invite_id))
    if not inv:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found")
    if inv.inviter_id != uid:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your invite")
    if inv.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"Invite already {inv.status}"
        )
    inv.wrapped_space_keys = body.wrapped_space_keys
    await db.commit()


@router.put("/{invite_id}/admission", status_code=204, dependencies=[Depends(keys.require_enabled)])
async def attach_admission(
    invite_id: uuid.UUID,
    body: AdmitIn,
    db: AsyncSession = Depends(get_db),
    claims: dict = Depends(get_active_claims),
):
    """The v3 counterpart of `/key`. Inviter only, while the invite is pending, and only
    once the invitee has an account with an identity.

    409 `list_changed` when the space moved on: read its chain and sign again.

    Requires: Bearer token (Supabase JWT).
    """
    uid = uuid.UUID(claims["sub"])
    inv = await db.scalar(select(SpaceInvite).where(SpaceInvite.id == invite_id, SpaceInvite.inviter_id == uid))
    if inv is None or inv.invitee_user_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found")
    if inv.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Invite already {inv.status}")
    space = await db.get_one(Space, inv.space_id)
    await member_lists.check_admission(db, space, uid, inv.invitee_user_id, body)
    inv.approval, inv.ring_wrap, inv.ring_key_number = body.approval, body.ring_wrap, space.key_number
    await db.commit()


@router.post("/{invite_id}/accept", response_model=AcceptResponse)
@limiter.limit("30/minute")
async def accept_invite(
    request: Request,
    invite_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    claims: dict = Depends(get_active_claims),
):
    """Accept an invite addressed to the caller and join its space.

    Emits the same events as an invite-code join (`space:membership_changed`)
    plus `invite:updated` to the inviter.

    403 `email_unverified` when the token says the address is not verified: an
    invite is addressed to an email, and an account that has not proven it owns
    that address is not yet the person it was sent to.

    Requires: Bearer token (Supabase JWT).
    """
    if claims.get("email_verified") is False:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="email_unverified")
    inv = await invites.get_invite_for_invitee(db, invite_id, claims)
    uid = uuid.UUID(claims["sub"])

    s = await db.scalar(select(Space).where(Space.id == inv.space_id))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Space no longer exists")

    # The inviter may have wrapped the keyring for this account already, in which
    # case the membership starts with a key and this member can read the space
    # straight away - nobody else has to be online.
    await spaces_service.add_membership(
        db, s, uid, wrapped_space_keys=inv.wrapped_space_keys, wrapped_by=inv.inviter_id,
        # A wrap for a key replaced since is no use, and its approval has ended with it.
        admission=(inv.approval, inv.ring_wrap)
        if inv.approval and inv.ring_wrap and inv.ring_key_number == s.key_number else None,
    )
    inv.status = "accepted"
    inv.invitee_user_id = uid
    # The wrap has moved to the membership row; leaving a copy on a spent invite
    # keeps key material around for no reason.
    inv.wrapped_space_keys = inv.approval = inv.ring_wrap = None
    await db.commit()

    user_id = str(uid)
    await rt.publish_space_membership_changed(redis, str(s.id), "joined", user_id)
    await rt.publish_membership_changed_to_user(redis, user_id, str(s.id), "joined")
    await rt.publish_invite_updated(redis, str(inv.inviter_id), str(inv.id), "accepted", str(s.id))

    return AcceptResponse(space_id=s.id, name=s.name)


@router.post("/{invite_id}/decline", status_code=204)
async def decline_invite(
    invite_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    claims: dict = Depends(get_active_claims),
):
    """Decline an invite addressed to the caller.

    Emits `invite:updated` to the inviter.

    Requires: Bearer token (Supabase JWT).
    """
    inv = await invites.get_invite_for_invitee(db, invite_id, claims)
    inv.status = "declined"
    inv.invitee_user_id = uuid.UUID(claims["sub"])
    await db.commit()
    await rt.publish_invite_updated(redis, str(inv.inviter_id), str(inv.id), "declined", str(inv.space_id))


@router.delete("/{invite_id}", status_code=204)
async def revoke_invite(
    invite_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Revoke a pending invite the caller sent.

    Emits `invite:updated` to the invitee when they're a known user.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, _ = current
    inv = await db.scalar(select(SpaceInvite).where(SpaceInvite.id == invite_id))
    if not inv:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found")
    if str(inv.inviter_id) != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your invite")
    if inv.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Invite already {inv.status}")
    inv.status = "revoked"
    await db.commit()
    if inv.invitee_user_id:
        await rt.publish_invite_updated(
            redis, str(inv.invitee_user_id), str(inv.id), "revoked", str(inv.space_id)
        )
