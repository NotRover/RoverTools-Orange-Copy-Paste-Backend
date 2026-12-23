"""A space's signed member lists, and the Space Key wraps that go with them (v3).

Two owner devices can no longer both replace a Space Key. A new list has to follow the
current one exactly, the check and the write happen under a lock on the space, and the
key wraps are saved with it. The second device gets 409 `list_changed`, reads the first
one's list and uses that key.
"""

import uuid
from collections.abc import Sequence

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import signed_objects as objects
from src.keys.models import AccountKeys
from src.keys.service import identity_of
from src.signed_objects import BadObject, Identity
from src.spaces.models import Space, SpaceMemberList, SpaceMembership
from src.spaces.schemas_v1 import AdmitIn, ApprovalOut, ChainIn, ChainOut, RingWrapIn

_LISTS_PER_PAGE = 100


def _conflict(reason: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=reason)


async def _membership(db: AsyncSession, space_id: uuid.UUID, uid: uuid.UUID) -> SpaceMembership:
    m = await db.get(SpaceMembership, (space_id, uid))
    if m is None:
        # The same answer whether or not the space exists.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Space not found")
    return m


async def _current_list(db: AsyncSession, space: Space) -> objects.MemberList | None:
    if not space.list_revision:
        return None
    text = await db.scalar(
        select(SpaceMemberList.body).where(
            SpaceMemberList.space_id == space.id, SpaceMemberList.revision == space.list_revision
        )
    )
    return objects.member_list(text, None) if text else None


async def read_chain(db: AsyncSession, space_id: uuid.UUID, user_id: str, after_revision: int) -> ChainOut:
    me = await _membership(db, space_id, uuid.UUID(user_id))
    space = await db.get_one(Space, space_id)
    rows = (
        await db.scalars(
            select(SpaceMemberList)
            .where(SpaceMemberList.space_id == space_id, SpaceMemberList.revision > after_revision)
            .order_by(SpaceMemberList.revision).limit(_LISTS_PER_PAGE)
        )
    ).all()
    current = await _current_list(db, space)
    listed = current.members if current else {}
    members = (await db.scalars(select(SpaceMembership).where(SpaceMembership.space_id == space_id))).all()
    return ChainOut(
        lists=[r.body for r in rows],
        next_after=rows[-1].revision if rows and rows[-1].revision < space.list_revision else None,
        ring_wrap=me.ring_wrap,
        approvals=[
            ApprovalOut(user_id=m.user_id, approval=m.approval)
            for m in members if m.approval and m.user_id not in listed
        ],
        waiting=[m.user_id for m in members if m.ring_key_number < space.key_number],
    )


async def publish_list(db: AsyncSession, space_id: uuid.UUID, user_id: str, body: ChainIn) -> int:
    """Save the owner's next list and the key wraps that go with it. Returns its revision."""
    uid = uuid.UUID(user_id)
    space = await db.scalar(select(Space).where(Space.id == space_id).with_for_update())
    if space is None or space.owner_id != uid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Space not found")
    try:
        signer = await identity_of(db, uid)
        new = objects.member_list(body.member_list, signer)
        if new.space_id != space_id:
            raise BadObject("another space")
        if new.revision != space.list_revision + 1:
            raise _conflict("list_changed")
        objects.check_follows(new, await _current_list(db, space))
        members = {
            m.user_id: m for m in
            (await db.scalars(select(SpaceMembership).where(SpaceMembership.space_id == space_id))).all()
        }
        codes: dict[uuid.UUID, str] = dict(
            (await db.execute(select(AccountKeys.user_id, AccountKeys.code).where(AccountKeys.user_id.in_(members))))
            .tuples().all()
        )
        for member, (code, _) in new.members.items():
            # Somebody left, or reset their account, while the list was being made.
            if member not in members or codes.get(member) != code.hex():
                raise _conflict("members_changed")
        db.add(SpaceMemberList(space_id=space_id, revision=new.revision, key_number=new.key_number, body=body.member_list))
        if new.key_number != space.key_number:
            # Approvals end with the key they were given for.
            for m in members.values():
                m.approval = None
            space.rekey_requested_at = None
        # The signed list decides these. The columns follow, for the routes that read them.
        space.members_can_approve, space.share_history = new.members_can_approve, new.share_history
        space.list_revision, space.key_number = new.revision, new.key_number
        for m_id in new.members:
            members[m_id].approval = None
        _store_wraps(body.wraps, signer, space, members, set(new.members), overwrite=True)
    except BadObject as exc:
        await db.rollback()
        raise objects.refusal(exc) from exc
    except HTTPException:
        await db.rollback()
        raise
    # A listed member without a wrap is waiting. That is not an error, and does not
    # leave the key change unfinished.
    await db.commit()
    return new.revision


def _store_wraps(
    wraps: Sequence[RingWrapIn], signer: Identity, space: Space,
    members: dict[uuid.UUID, SpaceMembership], allowed: set[uuid.UUID], *, overwrite: bool,
) -> list[uuid.UUID]:
    written = []
    for w in wraps:
        parsed = objects.ring_wrap(w.ring_wrap, signer)
        if (parsed.space_id, parsed.key_number, parsed.recipient) != (space.id, space.key_number, w.user_id):
            raise BadObject("a wrap for another space, key or person")
        m = members.get(w.user_id)
        if m is None or w.user_id not in allowed or (not overwrite and m.ring_key_number >= space.key_number):
            continue
        m.ring_wrap, m.ring_key_number = w.ring_wrap, space.key_number
        written.append(w.user_id)
    return written


async def send_wraps(
    db: AsyncSession, space_id: uuid.UUID, user_id: str, wraps: Sequence[RingWrapIn]
) -> list[uuid.UUID]:
    """Fill gaps: any member holding the current key may send it to one who does not.
    Only the owner can replace a wrap somebody already has."""
    uid = uuid.UUID(user_id)
    await _membership(db, space_id, uid)
    # Shares the lock with publish_list, so a wrap cannot land for a key just replaced.
    space = await db.scalar(select(Space).where(Space.id == space_id).with_for_update())
    current = await _current_list(db, space) if space else None
    if space is None or current is None:
        raise _conflict("no_list")
    members = {
        m.user_id: m for m in
        (await db.scalars(select(SpaceMembership).where(SpaceMembership.space_id == space_id))).all()
    }
    allowed = set(current.members) | {u for u, m in members.items() if m.approval}
    # Admitted by an approval is enough to receive the key, not to pass it on.
    if uid not in current.members:
        raise _conflict("not_on_the_list")
    try:
        done = _store_wraps(
            wraps, await identity_of(db, uid), space, members, allowed, overwrite=uid == space.owner_id
        )
    except BadObject as exc:
        await db.rollback()
        raise objects.refusal(exc) from exc
    await db.commit()
    return done


async def check_admission(
    db: AsyncSession, space: Space, approver: uuid.UUID, admitted: uuid.UUID, body: AdmitIn
) -> None:
    """An approval and key wrap that let `admitted` into `space` right now."""
    current = await _current_list(db, space)
    if current is None:
        raise _conflict("no_list")
    if approver != current.owner and not (current.members_can_approve and approver in current.members):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permission")
    code = await db.scalar(select(AccountKeys.code).where(AccountKeys.user_id == admitted))
    try:
        signer = await identity_of(db, approver)
        a, w = objects.approval(body.approval, signer), objects.ring_wrap(body.ring_wrap, signer)
        if a.space_id != space.id or a.user_id != admitted or a.code.hex() != code:
            raise BadObject("an approval for somebody else")
        if w.space_id != space.id or w.recipient != admitted or w.recipient_code != a.code:
            raise BadObject("a wrap for somebody else")
    except BadObject as exc:
        raise objects.refusal(exc) from exc
    if a.key_number != space.key_number or w.key_number != space.key_number or a.revision > current.revision:
        raise _conflict("list_changed")
