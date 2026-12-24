import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query, Request, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import realtime as rt
from src.database import get_db
from src.dependencies import get_current_user_id, get_redis
from src.keys import service as keys
from src.limiter import limiter
from src.groups import invites as invites_module
from src.groups import join_requests as join_requests_module
from src.groups import member_lists, service
from src.groups.models import Group
from src.groups.schemas_v1 import (
    ApproveJoinRequest,
    ChainIn,
    ChainOut,
    CommentCountOut,
    CommentOut,
    CreateCommentRequest,
    CreateInviteRequest,
    CreateGroupRequest,
    CreateGroupResponse,
    DistributeKeysRequest,
    InviteOut,
    JoinRequest,
    JoinRequestOut,
    JoinResponse,
    MyJoinRequestOut,
    RemovalIn,
    GroupOut,
    UpdateGroupRequest,
    WrapsIn,
)
from src.sync.schemas_v1 import CLIENT_ID_PATTERN

EntryType = Literal["clipboard", "note"]

router = APIRouter(prefix="/groups", tags=["groups"])


@router.post("", response_model=CreateGroupResponse, status_code=201)
@limiter.limit("30/hour")
async def create_group(
    request: Request,
    body: CreateGroupRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Create a new group owned by the current user and return its invite code.

    Requires: Bearer token + X-Device-Id header.

    Emits `group:membership_changed` to the creator's own channel, which is
    what puts their open socket on the new group channel - a socket resolves
    its channel set at connect and re-resolves when a membership event for that
    user goes past. Creation used to publish nothing, so the owner stayed deaf
    to their own group until the next reconnect: no entries other members
    shared, no comments, no presence, not even the "someone joined" event,
    which is published to the very channel they were missing from. Restarting
    the app was the only cure.
    """
    user_id, _ = current
    group, invite_code = await service.create_group(db, user_id, body)
    await rt.publish_membership_changed_to_user(redis, user_id, str(group.id), "joined")
    return CreateGroupResponse(group_id=group.id, invite_code=invite_code)


@router.get("", response_model=list[GroupOut])
async def list_groups(
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """List all groups the current user is a member of, with live member presence.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, _ = current
    return await service.list_groups(db, redis, user_id)


@router.get(
    "/my-join-requests", response_model=list[MyJoinRequestOut]
)
async def list_my_join_requests(
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Groups the caller has asked to join and is still waiting on.

    Declared above `/{group_id}` deliberately: that route takes a UUID, so a
    literal path segment declared after it is shadowed into a 422.

    A pending request is not a membership, so none of these groups appear in
    `GET /groups`. This is the only thing standing between the requester and a
    blank screen while they wait.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, _ = current
    return await join_requests_module.list_my_requests(db, user_id)


@router.get("/{group_id}", response_model=GroupOut)
async def get_group(
    group_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Return details for a single group the current user belongs to.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, _ = current
    return await service.get_group(db, redis, group_id, user_id)


@router.patch("/{group_id}", response_model=GroupOut)
async def update_group(
    group_id: uuid.UUID,
    body: UpdateGroupRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Change a group's owner-only settings (owner action).

    Independent fields: whether joiners see the back catalogue, whether members
    may approve join requests or only the owner, and the group's tile (icon and
    colour). All are optional, so setting one never clobbers another.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:history_opened` when the change gave members access to entries
    from before they joined - their pull cursor is past those rows, so nothing
    would fetch them otherwise. Emits `group:updated` when the tile changed, so
    every member redraws the group.
    """
    user_id, _ = current
    _, opened, restyled = await service.update_group(db, group_id, user_id, body)
    if opened:
        await rt.publish_group_history_opened(redis, str(group_id))
    if restyled:
        await rt.publish_group_updated(redis, str(group_id))
    return await service.get_group(db, redis, group_id, user_id)


@router.post("/join", response_model=JoinResponse)
@limiter.limit("20/minute")
async def join_group(
    request: Request,
    body: JoinRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Ask to join a group using its invite code.

    The code introduces a group; it does not authorise entry to one. This raises
    a join request that somebody already inside approves, and the approval is
    what hands over the Group Key. Re-pasting a code you already used is a no-op,
    and a code you were already turned down on stays turned down.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:join_requested` to whoever may approve it.
    """
    user_id, _ = current
    group, row, outcome = await join_requests_module.request_join(db, user_id, body.invite_code)

    if outcome == "member":
        # Nothing to announce: they are already in. Reported as pending because
        # from the caller's side there is nothing left to wait for either way,
        # and the next group list will show them the group.
        return JoinResponse(status="pending", group_name=group.name)
    if outcome == "declined":
        return JoinResponse(status="declined", group_name=group.name)

    if row is not None:
        # Only the people who can act on it, which is why the channel is chosen
        # here rather than inside the publisher.
        channel = (
            f"group:{group.id}" if group.members_can_approve else f"user:{group.owner_id}"
        )
        await rt.publish_join_requested(
            redis,
            channel,
            {
                "group_id": str(group.id),
                "request_id": str(row.id),
                "user_id": str(row.user_id),
            },
        )

    return JoinResponse(status="pending", group_name=group.name)


@router.get("/{group_id}/join-requests", response_model=list[JoinRequestOut])
async def list_join_requests(
    group_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Pending join requests on this group.

    Anyone who may approve, which is the owner and - if the owner said so -
    members. Each row carries the requester's identity public key, so the
    approval can wrap the Group Key in the same action.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, _ = current
    return await join_requests_module.list_requests(db, group_id, user_id)


@router.post("/{group_id}/join-requests/{request_id}/approve", status_code=204)
async def approve_join_request(
    group_id: uuid.UUID,
    request_id: uuid.UUID,
    body: ApproveJoinRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Let the requester in, handing over the Group Key in the same call.

    The approver is holding the keyring at this moment - they are the one
    clicking - so the membership is created with a key already in it and the new
    member can read the group straight away.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:membership_changed` to the group and the new member, and
    `group:join_decided` to them as well.
    """
    user_id, _ = current
    _, row = await join_requests_module.approve(
        db, group_id, request_id, user_id, body.wrapped_group_keys, body.admission
    )
    joiner = str(row.user_id)
    await rt.publish_group_membership_changed(redis, str(group_id), "joined", joiner)
    # Their socket isn't subscribed to the group channel yet - channel sets are
    # resolved at connect time - so both of these go to them directly.
    await rt.publish_membership_changed_to_user(redis, joiner, str(group_id), "joined")
    await rt.publish_join_decided(redis, joiner, str(group_id), "approved")


@router.post("/{group_id}/join-requests/{request_id}/decline", status_code=204)
async def decline_join_request(
    group_id: uuid.UUID,
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Turn a join request down.

    The row is kept rather than deleted: together with the one-row-per-person
    rule it is what stops somebody who still holds the code from knocking again.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:join_decided` to the requester.
    """
    user_id, _ = current
    _, row = await join_requests_module.decline(db, group_id, request_id, user_id)
    await rt.publish_join_decided(redis, str(row.user_id), str(group_id), "declined")


@router.delete("/{group_id}/members/{member_user_id}", status_code=204)
async def remove_member(
    group_id: uuid.UUID,
    member_user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Remove a member from a group (owner action) or leave it (self action).

    Clears every remaining member's wrapped keyring so the owner's client
    rotates the Group Key — the departed member must not read new entries.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:membership_changed` to the group channel and to the removed member.
    """
    user_id, _ = current
    removed = await service.remove_member(db, group_id, member_user_id, user_id)
    if not removed:
        # Nobody left, so there is nothing to announce - and announcing it would
        # let a non-member put a "left" event on a group channel.
        return
    await rt.publish_group_membership_changed(redis, str(group_id), "left", str(member_user_id))
    # Removed members are (or may be) no longer on the group channel — notify
    # them directly so their client drops the group and resubscribes.
    await rt.publish_membership_changed_to_user(redis, str(member_user_id), str(group_id), "left")


@router.delete("/{group_id}/entries/{client_id}", status_code=204)
async def remove_group_entry(
    group_id: uuid.UUID,
    client_id: Annotated[str, Path(pattern=CLIENT_ID_PATTERN)],
    entry_type: EntryType = "clipboard",
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Take a shared entry down from a group.

    Allowed for the group owner (any entry) and for a current member who shared
    it (their own). Anyone else gets 404, whether or not the entry exists. Moderation, not deletion: the group id and its wrapped key copy
    are dropped from the entry. The author keeps their personal copy.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:entry_removed` to the group channel.
    """
    user_id, device_id = current
    author_id, trace_id = await service.remove_entry_from_group(
        db, group_id, client_id, entry_type, user_id, device_id
    )
    # This device already dropped its copy when it issued the call.
    await rt.publish_group_entry_removed(
        redis,
        str(group_id),
        client_id,
        entry_type,
        author_id,
        removed_by=user_id,
        origin_device=device_id,
        trace_id=str(trace_id),
    )


@router.post(
    "/{group_id}/entries/{client_id}/remove", status_code=204, dependencies=[Depends(keys.require_enabled)]
)
async def remove_signed_entry(
    group_id: uuid.UUID,
    client_id: Annotated[str, Path(pattern=CLIENT_ID_PATTERN)],
    body: RemovalIn,
    entry_type: EntryType = "clipboard",
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """The v3 form of the route above, carrying the removal the remover signed.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:entry_removed` to the group channel, with the signed removal.
    """
    user_id, device_id = current
    await service.check_signed_removal(db, group_id, client_id, entry_type, user_id, body.removal)
    author_id, trace_id = await service.remove_entry_from_group(
        db, group_id, client_id, entry_type, user_id, device_id, signed=body.removal
    )
    await rt.publish_group_entry_removed(
        redis, str(group_id), client_id, entry_type, author_id, removed_by=user_id,
        origin_device=device_id, trace_id=str(trace_id), removal=body.removal,
    )


@router.delete("/{group_id}", status_code=204)
async def delete_group(
    group_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Delete a group the current user owns.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:membership_changed` (action `deleted`) before the row goes away,
    while the group channel still has subscribers - and only once the caller is
    known to be the owner.
    """
    user_id, _ = current
    await service.require_owned_group(db, group_id, user_id)
    # Publish before deleting: after the delete commits, nobody is left on the channel.
    await rt.publish_group_membership_changed(redis, str(group_id), "deleted", user_id)
    await service.delete_group(db, group_id, user_id)


@router.post("/{group_id}/invites", response_model=InviteOut, status_code=201)
@limiter.limit("30/hour")
async def send_group_invite(
    request: Request,
    group_id: uuid.UUID,
    body: CreateInviteRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Send an addressed invite to join this group (owner action).

    Requires: Bearer token + X-Device-Id header.
    Emits `invite:received` to the invitee when they're a known user, and
    queues a best-effort invite email carrying the group's short code.
    """
    user_id, _ = current
    s = await db.scalar(select(Group).where(Group.id == group_id))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")
    if str(s.owner_id) != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Owner only")
    return await invites_module.create_invite(db, redis, background, s, user_id, body.email)


@router.post("/{group_id}/keys", status_code=204)
@limiter.limit("60/minute")
async def distribute_keys(
    request: Request,
    group_id: uuid.UUID,
    body: DistributeKeysRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Distribute per-member wrapped keyrings after a membership or rekey event.

    Any member of the group may call this, not only the owner - see
    `service.distribute_keys` for why that costs nothing and what it fixes. The
    fingerprint in the body is still owner-only.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:rekey` to each target member's user channel.
    """
    user_id, _ = current
    written = await service.distribute_keys(db, group_id, user_id, body)
    # Announce only what was stored. A keyring for someone who has since left is
    # dropped by the service, and telling them to reconcile would send them
    # looking for a group they are no longer in.
    stored = {str(u) for u in written}
    for entry in body.wrapped_keyrings:
        if str(entry.user_id) in stored:
            await rt.publish_group_rekey(
                redis, str(group_id), str(entry.user_id), entry.wrapped_group_keys
            )


# ── Comments ──────────────────────────────────────────────────────────────────


@router.post("/{group_id}/comments", response_model=CommentOut, status_code=201)
@limiter.limit("60/minute")
async def add_group_comment(
    request: Request,
    group_id: uuid.UUID,
    body: CreateCommentRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Comment on an entry shared into a group. Any member may comment.

    The body arrives encrypted and leaves encrypted: it is stored as given and
    echoed to the group channel as given, so the fan-out costs no extra fetch
    and the server learns nothing either way.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:comment` (action `created`) to the group channel.
    """
    user_id, device_id = current
    row = await service.add_comment(db, group_id, user_id, body)
    out = CommentOut.model_validate(row)
    # The posting device already has it on screen.
    await rt.publish_group_comment(redis, str(group_id), "created", out.model_dump(mode="json"), device_id)
    return out


@router.get("/{group_id}/comments", response_model=list[CommentOut])
async def list_group_comments(
    group_id: uuid.UUID,
    client_id: Annotated[str, Query(pattern=CLIENT_ID_PATTERN)],
    entry_type: EntryType = "clipboard",
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """One entry's thread, oldest first.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, _ = current
    rows = await service.list_comments(db, group_id, user_id, client_id, entry_type)
    return [CommentOut.model_validate(r) for r in rows]


@router.get("/{group_id}/comments/counts", response_model=list[CommentCountOut])
async def list_group_comment_counts(
    group_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Comment tallies for every commented-on entry in the group, so a feed can
    draw its chips in one request instead of one per card.

    Requires: Bearer token + X-Device-Id header.
    """
    user_id, _ = current
    return await service.comment_counts(db, group_id, user_id)


@router.delete("/{group_id}/comments/{comment_id}", status_code=204)
async def delete_group_comment(
    group_id: uuid.UUID,
    comment_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Delete a comment: its author, or the group owner as moderator.

    Requires: Bearer token + X-Device-Id header.
    Emits `group:comment` (action `deleted`) to the group channel.
    """
    user_id, device_id = current
    row = await service.delete_comment(db, group_id, comment_id, user_id)
    await rt.publish_group_comment(
        redis,
        str(group_id),
        "deleted",
        {
            "id": str(row.id),
            "group_id": str(row.group_id),
            "client_id": row.client_id,
            "entry_type": row.entry_type,
            "author_id": str(row.author_id),
            "deleted_by": user_id,
        },
        device_id,
    )


@router.get("/{group_id}/chain", response_model=ChainOut, dependencies=[Depends(keys.require_enabled)])
async def read_chain(
    group_id: uuid.UUID,
    after_revision: Annotated[int, Query(ge=0)] = 0,
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """The group's signed member lists after a revision, and the caller's key wrap."""
    return await member_lists.read_chain(db, group_id, current[0], after_revision)


@router.post("/{group_id}/chain", status_code=204, dependencies=[Depends(keys.require_enabled)])
@limiter.limit("60/minute")
async def publish_list(
    request: Request,
    group_id: uuid.UUID,
    body: ChainIn,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Owner only. The next member list, and wraps of its key, saved together.

    409 `list_changed` when another device published first, `members_changed` when the
    membership moved. Either way: read the chain again and start over.
    """
    revision = await member_lists.publish_list(db, group_id, current[0], body)
    await rt.publish(redis, f"group:{group_id}", "group:chain_changed",
                     {"group_id": str(group_id), "revision": revision}, origin_device=current[1])


@router.post("/{group_id}/wraps", status_code=204, dependencies=[Depends(keys.require_enabled)])
@limiter.limit("60/minute")
async def send_wraps(
    request: Request,
    group_id: uuid.UUID,
    body: WrapsIn,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """Give the current key to members who are waiting for it."""
    for user_id in await member_lists.send_wraps(db, group_id, current[0], body.wraps):
        await rt.publish(redis, f"user:{user_id}", "group:chain_changed", {"group_id": str(group_id), "revision": None})
