import json
import secrets
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src import realtime as rt
from src import signed_objects as objects
from src.auth.models import Profile
from src.keys import service as keys
from src.signed_objects import BadObject
from src.groups.models import (
    Group,
    GroupComment,
    GroupEntryRemoval,
    GroupInvite,
    GroupJoinRequest,
    GroupMembership,
)
from src.groups.schemas_v1 import (
    CommentCountOut,
    CreateCommentRequest,
    CreateGroupRequest,
    DistributeKeysRequest,
    MemberOut,
    GroupOut,
    UpdateGroupRequest,
)
from src.sync.models import SyncEntry
from src.tracing.models import SyncAction

_INVITE_TTL_HOURS = 72

# Human-typeable invite alphabet: no I/L/O/0/1, so a code survives being read
# aloud or retyped from a screenshot. 8 chars of 31 symbols ≈ 8.5e11 codes —
# ample for short-lived, rate-limited, single-group secrets.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 8


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def new_invite_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))


def _new_invite_expiry() -> int:
    return int((datetime.now(UTC) + timedelta(hours=_INVITE_TTL_HOURS)).timestamp() * 1000)


def normalize_invite_code(raw: str) -> str:
    """Canonicalize user input for the short code format: strip separators and
    uppercase. Anything longer than the short format is a legacy
    `token_urlsafe` code, which is case-sensitive — returned untouched."""
    stripped = raw.strip().replace("-", "").replace(" ", "")
    if len(stripped) == _CODE_LENGTH and stripped.isalnum():
        return stripped.upper()
    return raw.strip()


def format_invite_code(code: str) -> str:
    """Display form of a short code (`KX7Q2M4X` → `KX7Q-2M4X`); legacy codes
    pass through unchanged."""
    if len(code) == _CODE_LENGTH and code.isalnum():
        return f"{code[:4]}-{code[4:]}"
    return code


def may_approve(s: Group, role: str | None) -> bool:
    """Who may answer the door: the owner always, members if the owner said so.

    `role` is None for a caller who is not a member at all. One function, one
    definition - `GroupOut.i_can_approve` is this call, which is why no client
    re-implements the rule and none of them can disagree with the server.
    """
    if role is None:
        return False
    return role == "owner" or s.members_can_approve


async def create_group(db: AsyncSession, user_id: str, req: CreateGroupRequest) -> tuple[Group, str]:
    uid = uuid.UUID(user_id)
    invite_code = new_invite_code()

    group = Group(
        owner_id=uid,
        name=req.name,
        invite_code=invite_code,
        invite_expires_at=_new_invite_expiry(),
        share_history=req.share_history,
        created_at=_now_ms(),
    )
    db.add(group)
    await db.flush()

    membership = GroupMembership(
        group_id=group.id,
        user_id=uid,
        role="owner",
        # The owner always sees the full group history — they authored it.
        history_from_ts=None,
        joined_at=_now_ms(),
    )
    db.add(membership)
    await db.commit()
    await db.refresh(group)
    return group, invite_code


async def list_groups(db: AsyncSession, redis: Redis, user_id: str) -> list[GroupOut]:
    uid = uuid.UUID(user_id)
    memberships = await db.scalars(select(GroupMembership).where(GroupMembership.user_id == uid))
    group_ids = [m.group_id for m in memberships.all()]

    out = []
    for sid in group_ids:
        s = await db.scalar(select(Group).where(Group.id == sid))
        if s:
            out.append(await _group_to_out(db, redis, s, uid))
    return out


async def get_group(db: AsyncSession, redis: Redis, group_id: uuid.UUID, user_id: str) -> GroupOut:
    uid = uuid.UUID(user_id)
    s = await db.scalar(select(Group).where(Group.id == group_id))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")

    member = await db.scalar(
        select(GroupMembership).where(GroupMembership.group_id == group_id, GroupMembership.user_id == uid)
    )
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member")

    return await _group_to_out(db, redis, s, uid)


async def _group_to_out(
    db: AsyncSession, redis: Redis, s: Group, requesting_user_id: uuid.UUID
) -> GroupOut:
    # Include each member's identity public key so the owner's client can wrap the
    # Group Key for them, and a live presence snapshot so member lists can show
    # who is reachable. Only public key material is exposed — never the wrapped
    # keyrings themselves, which are per-member secrets.
    rows = (
        await db.execute(
            select(
                GroupMembership,
                Profile.identity_pubkey,
                Profile.display_name,
                Profile.avatar_url,
            )
            .outerjoin(Profile, Profile.id == GroupMembership.user_id)
            .where(GroupMembership.group_id == s.id)
        )
    ).all()
    # One batched presence read for the whole group, not one per member: this
    # runs for every group in a list, and a snapshot is never worth a round trip
    # per person. An unreachable presence store reports everyone offline rather
    # than failing a list Postgres already answered in full.
    online = await rt.presence_for_users(redis, [str(m.user_id) for m, _, _, _ in rows])
    members = [
        MemberOut(
            user_id=m.user_id,
            display_name=display_name or "",
            avatar_url=avatar_url,
            role=m.role,
            joined_at=m.joined_at,
            identity_pubkey=pubkey,
            has_group_key=m.wrapped_group_keys is not None,
            ring_key_number=m.ring_key_number,
            online=str(m.user_id) in online,
        )
        for m, pubkey, display_name, avatar_url in rows
    ]
    mine = next((m for m, _, _, _ in rows if m.user_id == requesting_user_id), None)
    i_can_approve = may_approve(s, mine.role if mine else None)
    # Counted only for somebody who could act on it: a member who cannot approve
    # has no use for the number, and it is not theirs to see.
    pending = 0
    if i_can_approve:
        pending = (
            await db.scalar(
                select(func.count())
                .select_from(GroupJoinRequest)
                .where(GroupJoinRequest.group_id == s.id, GroupJoinRequest.status == "pending")
            )
        ) or 0
    return GroupOut(
        id=s.id,
        owner_id=s.owner_id,
        name=s.name,
        invite_code=s.invite_code,
        invite_expires_at=s.invite_expires_at,
        share_history=s.share_history,
        icon=s.icon,
        color=s.color,
        created_at=s.created_at,
        members=members,
        my_wrapped_group_keys=mine.wrapped_group_keys if mine else None,
        my_wrapped_by=mine.wrapped_by if mine else None,
        key_fingerprint=s.key_fingerprint,
        key_number=s.key_number,
        list_revision=s.list_revision,
        rekey_requested_at=s.rekey_requested_at,
        members_can_approve=s.members_can_approve,
        i_can_approve=i_can_approve,
        pending_join_requests=pending,
    )


async def update_group(
    db: AsyncSession, group_id: uuid.UUID, requesting_user_id: str, req: UpdateGroupRequest
) -> tuple[Group, bool, bool]:
    """Change a group's owner-only settings: history policy, approval policy,
    and its tile (icon and colour).

    Returns the group, whether this call opened the back catalogue, and whether
    the tile changed. The caller uses those to decide what members need to be
    told: to go and fetch older entries, or to redraw the group.

    Both fields are optional and applied independently, so a client can flip one
    without having to restate the other and risk clobbering it.

    Turning it on clears every current member's floor as well as setting the
    policy for future joiners: an owner who says "share the history" means the
    people already in the group, and they are the only ones who were stuck.
    Turning it off leaves existing floors alone - a member who can already read
    the history keeps it, and revoking that is not something a pull filter could
    enforce anyway once the entries are on their device.
    """
    s = await db.scalar(select(Group).where(Group.id == group_id))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")
    if s.owner_id != uuid.UUID(requesting_user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can change this")

    if req.members_can_approve is not None:
        s.members_can_approve = req.members_can_approve
    if req.share_history is not None:
        s.share_history = req.share_history
    before = (s.icon, s.color)
    # "" clears back to the client's automatic pick.
    if req.icon is not None:
        s.icon = req.icon or None
    if req.color is not None:
        s.color = req.color or None
    restyled = (s.icon, s.color) != before
    # Whether a floor actually comes off, not whether the flag changed: only then
    # does anyone have older entries to go and fetch. Read first so the answer is
    # a plain list rather than a driver-specific row count.
    floored = []
    if req.share_history:
        floored = list(
            await db.scalars(
                select(GroupMembership.user_id).where(
                    GroupMembership.group_id == group_id,
                    GroupMembership.history_from_ts.is_not(None),
                )
            )
        )
        if floored:
            await db.execute(
                update(GroupMembership)
                .where(GroupMembership.group_id == group_id, GroupMembership.history_from_ts.is_not(None))
                .values(history_from_ts=None)
            )
    opened = bool(floored)
    await db.commit()
    await db.refresh(s)
    return s, opened, restyled


async def add_membership(
    db: AsyncSession,
    s: Group,
    uid: uuid.UUID,
    wrapped_group_keys: str | None = None,
    wrapped_by: uuid.UUID | None = None,
    admission: tuple[str, str] | None = None,
) -> None:
    """Idempotently add `uid` to `s`, resolving the owner's history policy at
    join time (so later policy changes don't retroactively expand what an
    existing member sees). Shared by the invite-code join and the
    addressed-invite accept paths.

    `wrapped_group_keys` is the accept path handing over a ring the inviter
    wrapped before this member existed in the group. Setting it here is what makes
    a new member able to read the group the moment they join, instead of waiting
    for somebody else's app to be running. `admission` is the same for a v3 group: the
    signed approval and the key wrap, both already checked.
    """
    now = _now_ms()

    existing = await db.scalar(
        select(GroupMembership).where(GroupMembership.group_id == s.id, GroupMembership.user_id == uid)
    )
    if existing:
        return

    membership = GroupMembership(
        group_id=s.id,
        user_id=uid,
        role="member",
        wrapped_group_keys=wrapped_group_keys,
        wrapped_by=wrapped_by,
        history_from_ts=None if s.share_history else now,
        joined_at=now,
    )
    if admission is not None:
        membership.approval, membership.ring_wrap = admission
        membership.ring_key_number = s.key_number
    db.add(membership)
    await db.commit()


async def remove_member(
    db: AsyncSession, group_id: uuid.UUID, target_user_id: uuid.UUID, requesting_user_id: str
) -> bool:
    """Returns whether a membership was actually deleted. Leaving a group you are
    not in is a no-op, and the caller announces nothing for it."""
    rid = uuid.UUID(requesting_user_id)
    s = await db.scalar(select(Group).where(Group.id == group_id))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")

    is_owner = s.owner_id == rid
    is_self = target_user_id == rid
    if not is_owner and not is_self:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permission")
    if target_user_id == s.owner_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Owner cannot leave; delete the group")

    m = await db.scalar(
        select(GroupMembership).where(
            GroupMembership.group_id == group_id, GroupMembership.user_id == target_user_id
        )
    )
    if not m:
        return False

    await db.delete(m)
    await require_rekey(db, s)
    await db.commit()
    return True


async def require_rekey(db: AsyncSession, s: Group) -> None:
    """Ask the owner's app for a new Group Key. Does not commit.

    The members keep their wraps of the current key until `distribute_keys` stores
    the new one. The person who left also has that key, but the server no longer
    serves them this group. Without the wraps, a member who restarted while the
    owner was away could not read the group at all.
    """
    s.rekey_requested_at = _now_ms()


async def require_owned_group(db: AsyncSession, group_id: uuid.UUID, user_id: str) -> Group:
    """The group, if the caller owns it; 404 / 403 otherwise."""
    s = await db.scalar(select(Group).where(Group.id == group_id))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")
    if s.owner_id != uuid.UUID(user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Owner only")
    return s


async def delete_group(db: AsyncSession, group_id: uuid.UUID, user_id: str) -> None:
    s = await require_owned_group(db, group_id, user_id)
    await db.delete(s)
    await db.commit()


async def distribute_keys(
    db: AsyncSession, group_id: uuid.UUID, user_id: str, req: DistributeKeysRequest
) -> list[uuid.UUID]:
    """Store per-member wrapped keyrings. Returns the members actually written.

    Any member may hand the key over, not only the owner. Every member already
    holds the Group Key in memory and could pass it on by other means, so
    owner-only was never a boundary against a member who wanted to leak - only
    against one who never intended to, at the cost of leaving a newcomer blocked
    whenever the owner's app was closed.

    What the caller may not do is decide what the key *is*: `key_fingerprint` is
    honoured only from the owner, who is the only one that mints one. A member
    relaying a ring has nothing new to declare, and writing here would let it
    redefine what everyone else verifies against - which is the check that catches
    a bad ring in the first place. A member may name the key it relays. If the owner
    has replaced that key meanwhile, nothing is written.

    Nor may a member overwrite a wrap somebody already holds: a non-owner writes
    only onto a member row whose `wrapped_group_keys` is NULL, and never onto the
    owner's. Filling a gap is all a relay is for, and an overwrite is how a
    member would swap a working ring for one that is not this group's - the
    owner's wrap especially, since it is the owner's only copy of the ring across
    a restart. The owner may write any row. Rows the caller may not write are
    skipped, like rows for people who are not members, rather than failing the
    batch: a reconcile racing another keyholder is ordinary.

    `wrapped_by` records the caller so the recipient knows whose public key to
    compute its shared secret against.
    """
    uid = uuid.UUID(user_id)
    # Locked, so a member cannot relay the old key just after the owner replaced it.
    s = await db.scalar(select(Group).where(Group.id == group_id).with_for_update())
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")

    caller = await db.scalar(
        select(GroupMembership).where(
            GroupMembership.group_id == group_id, GroupMembership.user_id == uid
        )
    )
    if not caller:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member")

    is_owner = s.owner_id == uid
    another_key = bool(req.key_fingerprint) and req.key_fingerprint != s.key_fingerprint
    if not is_owner and another_key and s.key_fingerprint:
        return []
    if is_owner and another_key:
        s.key_fingerprint = req.key_fingerprint
        if s.rekey_requested_at is not None:
            s.rekey_requested_at = None
            await _drop_old_wraps(db, s)

    written: list[uuid.UUID] = []
    for entry in req.wrapped_keyrings:
        m = await db.scalar(
            select(GroupMembership).where(
                GroupMembership.group_id == group_id,
                GroupMembership.user_id == entry.user_id,
            )
        )
        if not m:
            continue
        if not is_owner and (m.user_id == s.owner_id or m.wrapped_group_keys is not None):
            continue
        m.wrapped_group_keys = entry.wrapped_group_keys
        m.wrapped_by = uid
        written.append(m.user_id)

    await db.commit()
    return written


async def _drop_old_wraps(db: AsyncSession, s: Group) -> None:
    """Forget wraps of the key the owner just replaced. Whoever is not in the owner's
    request is then waiting, and any member with the new key can send it. The owner's
    own wrap stays: it is their only copy of the older keys across a restart."""
    await db.execute(
        update(GroupMembership)
        .where(GroupMembership.group_id == s.id, GroupMembership.user_id != s.owner_id)
        .values(wrapped_group_keys=None, wrapped_by=None)
    )
    await db.execute(update(GroupInvite).where(GroupInvite.group_id == s.id).values(wrapped_group_keys=None))


async def next_change_ts(db: AsyncSession) -> int:
    """This change's place in the one order. Commit straight after (`src/sync/sql.py`)."""
    return (await db.execute(select(func.next_change_ts()))).scalar_one()


async def record_group_removals(
    db: AsyncSession,
    *,
    group_ids: Sequence[uuid.UUID],
    client_id: str,
    entry_type: str,
    author_id: uuid.UUID,
    removed_by: uuid.UUID,
    server_ts: int,
    removal: str | None = None,
) -> None:
    """Write the durable record that an entry left these groups.

    **Deliberately does not commit.** Both call sites strip the group id from
    the entry in a transaction of their own, and the record has to land in that
    same transaction or it is not a guarantee - a commit here would open a window
    where the entry has left the group and nothing says so, which is the exact
    state this table exists to make impossible.

    Upsert rather than insert, against the unique index on
    (group_id, client_id, entry_type): an entry can be shared, withdrawn,
    re-shared and withdrawn again, and only the latest withdrawal is a fact
    anyone needs. `server_ts` moves forward so a device that already saw the
    first one still picks up the second.
    """
    if not group_ids:
        return
    stmt = pg_insert(GroupEntryRemoval).values(
        [
            {
                "id": uuid.uuid4(),
                "group_id": group_id,
                "client_id": client_id,
                "entry_type": entry_type,
                "author_id": author_id,
                "removed_by": removed_by,
                "server_ts": server_ts,
                "removal": removal,
            }
            for group_id in group_ids
        ]
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["group_id", "client_id", "entry_type"],
            set_={
                "author_id": stmt.excluded.author_id,
                "removed_by": stmt.excluded.removed_by,
                "server_ts": stmt.excluded.server_ts,
                "removal": stmt.excluded.removal,
            },
        )
    )


async def check_signed_removal(
    db: AsyncSession, group_id: uuid.UUID, client_id: str, entry_type: str, user_id: str, text: str
) -> None:
    """The removal must name the item it is sent for. Whether the caller may remove it is
    decided in `remove_entry_from_group`."""
    author = await db.scalar(
        select(SyncEntry.user_id).where(
            SyncEntry.client_id == client_id, SyncEntry.entry_type == entry_type,
            SyncEntry.group_ids.overlap([group_id]), SyncEntry.format == 3,
        ).limit(1)
    )
    try:
        gone = objects.removal(text, await keys.identity_of(db, uuid.UUID(user_id)))
    except BadObject as exc:
        raise objects.refusal(exc) from exc
    if (gone.group_id, str(gone.item_id), gone.entry_type) != (group_id, client_id, entry_type) or (
        author is not None and author != gone.author
    ):
        raise objects.refusal(BadObject("a removal of something else"))


async def remove_entry_from_group(
    db: AsyncSession, group_id: uuid.UUID, client_id: str, entry_type: str, user_id: str, device_id: str,
    signed: str | None = None,
) -> tuple[str, uuid.UUID]:
    """Take a shared entry down from a group. Returns the recorded author id and the
    trace id of the removal. `signed` is the v3 removal, already checked.

    Two callers, one effect. The group owner may take down anything in the group
    (moderation); any current member may take down what they themselves shared
    (unsharing). Nobody else gets to touch it, and a non-member gets the same
    404 whether or not the entry is there.

    Moderation, not deletion: the group id and its wrapped copy of the CEK are
    dropped from the entry, so the group stops carrying it and future members
    cannot decrypt it. The author's own row survives — they keep their personal
    copy, which is wrapped under their UMK and unaffected.

    Pull's group arm matches on `group_ids` overlap, so a row that just lost the
    group is invisible to members from here on. The `group:entry_removed` event
    is what tells the members already holding a copy to drop it.

    The returned id is the one recorded as the author, which is a choice rather
    than a lookup when the owner clears rows from several accounts at once - see
    the comment at the selection below.
    """
    uid = uuid.UUID(user_id)
    # One answer for every way this can miss - no such group, not a member of
    # it, no such entry in it - so the route cannot be used to learn which
    # groups exist or what is in a group the caller cannot see.
    not_found = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That item is no longer in this group. Refresh the group to update the list.")
    s = await db.scalar(select(Group).where(Group.id == group_id))
    if not s:
        raise not_found
    if s.owner_id != uid:
        member = await db.scalar(
            select(GroupMembership.user_id).where(
                GroupMembership.group_id == group_id, GroupMembership.user_id == uid
            )
        )
        if member is None:
            raise not_found

    rows = await db.scalars(
        select(SyncEntry).where(
            SyncEntry.client_id == client_id,
            SyncEntry.entry_type == entry_type,
            SyncEntry.group_ids.overlap([group_id]),
        )
        .order_by(SyncEntry.id)
        # Locked before the change clock is taken; see `src/sync/sql.py`.
        .with_for_update()
    )
    matched = rows.all()
    if not matched:
        raise not_found

    # A non-owner may only take down rows they wrote. Narrowing rather than
    # rejecting outright keeps the owner path untouched: they still clear every
    # row carrying this client_id, whoever wrote it.
    if s.owner_id != uid:
        matched = [row for row in matched if row.user_id == uid]
        if not matched:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the group owner or the member who shared this item can remove it.",
            )

    # Whose entry this was. Rows are keyed `(user_id, client_id, entry_type)`, so
    # several accounts can hold a row under one `client_id` - a client build that
    # pushed an entry it had received produced exactly that, and those rows are
    # still on the server. The owner path clears every one of them, while
    # `group_entry_removals` has a unique index on (group_id, client_id,
    # entry_type) and therefore room for a single author. So when the rows
    # disagree, one of them has to be named.
    #
    # It used to be whichever the database returned first, which is unordered:
    # an owner removing their own item could have the removal recorded against
    # another member's row, and a client computing "did the author remove this"
    # from `author_id == removed_by` then told the owner a group owner had
    # moderated them. Prefer the remover's own row when there is one - the only
    # reading that is true of the person the record is about - and otherwise the
    # lowest id, so repeated calls at least agree with each other.
    #
    # Clients should not decide "was this the author" from this field: it
    # describes one author and a member holds one copy, which may be another's.
    # The copy they hold is what answers it, and they already know who wrote it.
    authors = sorted({str(row.user_id) for row in matched})
    author_id = user_id if user_id in authors else authors[0]
    server_ts = await next_change_ts(db)
    if signed is None and any(row.format == 3 for row in matched):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="unsigned_removal")
    for row in matched:
        row.shares = {k: v for k, v in row.shares.items() if k != str(group_id)}
        row.group_ids = [sid for sid in row.group_ids if sid != group_id]
        try:
            keys = json.loads(row.wrapped_keys or "{}")
        except json.JSONDecodeError:
            keys = {}
        if isinstance(keys, dict) and keys.pop(str(group_id), None) is not None:
            row.wrapped_keys = json.dumps(keys)
        row.server_ts = server_ts

    trace_id = uuid.uuid4()
    db.add(
        SyncAction(
            trace_id=trace_id, at=_now_ms(), user_id=uid, device_id=uuid.UUID(device_id),
            action="unshare" if author_id == user_id else "moderate", item_id=client_id, entry_type=entry_type,
            group_ids=[group_id], result="accepted", server_ts=server_ts, size_bytes=0,
        )
    )
    # Same transaction as the strip above. Pull's group arm matches on
    # `group_ids`, so the moment that array loses the id the row is invisible to
    # members - this row is the only thing a device that was offline at the time
    # can ever learn the removal from.
    await record_group_removals(
        db,
        group_ids=[group_id],
        client_id=client_id,
        entry_type=entry_type,
        author_id=uuid.UUID(author_id),
        removed_by=uid,
        server_ts=server_ts,
        removal=signed,
    )
    await db.commit()
    return author_id, trace_id


# ── Comments ──────────────────────────────────────────────────────────────────


async def _require_member(db: AsyncSession, group_id: uuid.UUID, uid: uuid.UUID) -> Group:
    """The gate every comment route shares: the group exists and this user is in it.

    Membership is the whole permission model for reading and writing comments —
    a group is a room, and everyone in it can talk. Who may *delete* is narrower
    and lives in `delete_comment`.
    """
    s = await db.scalar(select(Group).where(Group.id == group_id))
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")
    member = await db.scalar(
        select(GroupMembership).where(GroupMembership.group_id == group_id, GroupMembership.user_id == uid)
    )
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member")
    return s


async def _check_signed_comment(db: AsyncSession, group_id: uuid.UUID, uid: uuid.UUID, req: CreateCommentRequest) -> None:
    key_number = await db.scalar(select(Group.key_number).where(Group.id == group_id))
    with objects.refusing_bad():
        c = objects.comment(req.encrypted_body, await keys.identity_of(db, uid))
        if (c.group_id, c.id, str(c.item_id), c.entry_type) != (group_id, req.id, req.client_id, req.entry_type):
            raise BadObject("a comment for something else")
    if c.key_number != key_number:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="stale_group_key")


async def add_comment(
    db: AsyncSession, group_id: uuid.UUID, user_id: str, req: CreateCommentRequest
) -> GroupComment:
    """Post a comment on an entry in a group.

    The entry itself is not checked. A member can hold a copy of something that
    has since been taken down, and rejecting the comment then would fail the one
    person who still has the item on screen. An orphaned thread is harmless: it
    is only ever read by asking for that entry's comments.
    """
    uid = uuid.UUID(user_id)
    await _require_member(db, group_id, uid)

    if req.format == 3:
        keys.require_enabled()
        await _check_signed_comment(db, group_id, uid, req)
    row = GroupComment(
        id=req.id or uuid.uuid4(),
        format=req.format,
        group_id=group_id,
        client_id=req.client_id,
        entry_type=req.entry_type,
        author_id=uid,
        encrypted_body=req.encrypted_body,
        wrapped_key=req.wrapped_key,
        created_at=_now_ms(),
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        # Its id is inside the signed comment, so a second one is a replay or a retry.
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="comment_exists") from exc
    await db.refresh(row)
    return row


async def list_comments(
    db: AsyncSession, group_id: uuid.UUID, user_id: str, client_id: str, entry_type: str
) -> list[GroupComment]:
    """One entry's thread, oldest first — the order it is read in."""
    uid = uuid.UUID(user_id)
    await _require_member(db, group_id, uid)
    rows = await db.scalars(
        select(GroupComment)
        .where(
            GroupComment.group_id == group_id,
            GroupComment.client_id == client_id,
            GroupComment.entry_type == entry_type,
        )
        .order_by(GroupComment.created_at)
    )
    return list(rows.all())


async def comment_counts(db: AsyncSession, group_id: uuid.UUID, user_id: str) -> list[CommentCountOut]:
    """Every commented-on entry in the group, with its tally and newest comment.

    One request per group rather than one per card: a feed of a hundred items
    would otherwise open a hundred threads just to draw the chips.
    """
    uid = uuid.UUID(user_id)
    await _require_member(db, group_id, uid)
    rows = await db.execute(
        select(
            GroupComment.client_id,
            GroupComment.entry_type,
            func.count().label("n"),
            func.max(GroupComment.created_at).label("latest"),
        )
        .where(GroupComment.group_id == group_id)
        .group_by(GroupComment.client_id, GroupComment.entry_type)
    )
    return [
        CommentCountOut(client_id=cid, entry_type=et, count=n, latest_at=latest)
        for cid, et, n, latest in rows.all()
    ]


async def delete_comment(
    db: AsyncSession, group_id: uuid.UUID, comment_id: uuid.UUID, user_id: str
) -> GroupComment:
    """Delete a comment. Returns the row as it was, for the fan-out event.

    Same two callers as taking an entry down: its author, and the group owner as
    moderator. A hard delete rather than a tombstone — comments are never stored
    locally, so a client that was offline simply never sees it again.
    """
    uid = uuid.UUID(user_id)
    s = await _require_member(db, group_id, uid)

    row = await db.scalar(
        select(GroupComment).where(GroupComment.id == comment_id, GroupComment.group_id == group_id)
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")
    if row.author_id != uid and s.owner_id != uid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group owner or the member who wrote this comment can delete it.",
        )

    # Detached copy: the caller needs the fields after the row is gone.
    snapshot = GroupComment(
        id=row.id,
        group_id=row.group_id,
        client_id=row.client_id,
        entry_type=row.entry_type,
        author_id=row.author_id,
        encrypted_body=row.encrypted_body,
        wrapped_key=row.wrapped_key,
        created_at=row.created_at,
    )
    await db.execute(sa_delete(GroupComment).where(GroupComment.id == comment_id))
    await db.commit()
    return snapshot
