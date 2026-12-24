"""A group's signed member lists, and the Group Key wraps that go with them (v3).

Two owner devices can no longer both replace a Group Key. A new list has to follow the
current one exactly, the check and the write happen under a lock on the group, and the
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
from src.groups.models import Group, GroupMemberList, GroupMembership
from src.groups.schemas_v1 import AdmitIn, ApprovalOut, ChainIn, ChainOut, RingWrapIn

_LISTS_PER_PAGE = 100


def _conflict(reason: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=reason)


async def _membership(db: AsyncSession, group_id: uuid.UUID, uid: uuid.UUID) -> GroupMembership:
    m = await db.get(GroupMembership, (group_id, uid))
    if m is None:
        # The same answer whether or not the group exists.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")
    return m


async def _current_list(db: AsyncSession, group: Group) -> objects.MemberList | None:
    if not group.list_revision:
        return None
    text = await db.scalar(
        select(GroupMemberList.body).where(
            GroupMemberList.group_id == group.id, GroupMemberList.revision == group.list_revision
        )
    )
    return objects.member_list(text, None) if text else None


async def read_chain(db: AsyncSession, group_id: uuid.UUID, user_id: str, after_revision: int) -> ChainOut:
    me = await _membership(db, group_id, uuid.UUID(user_id))
    group = await db.get_one(Group, group_id)
    rows = (
        await db.scalars(
            select(GroupMemberList)
            .where(GroupMemberList.group_id == group_id, GroupMemberList.revision > after_revision)
            .order_by(GroupMemberList.revision).limit(_LISTS_PER_PAGE)
        )
    ).all()
    current = await _current_list(db, group)
    listed = current.members if current else {}
    members = (await db.scalars(select(GroupMembership).where(GroupMembership.group_id == group_id))).all()
    return ChainOut(
        lists=[r.body for r in rows],
        next_after=rows[-1].revision if rows and rows[-1].revision < group.list_revision else None,
        ring_wrap=me.ring_wrap,
        approvals=[
            ApprovalOut(user_id=m.user_id, approval=m.approval)
            for m in members if m.approval and m.user_id not in listed
        ],
        waiting=[m.user_id for m in members if m.ring_key_number < group.key_number],
    )


async def publish_list(db: AsyncSession, group_id: uuid.UUID, user_id: str, body: ChainIn) -> int:
    """Save the owner's next list and the key wraps that go with it. Returns its revision."""
    uid = uuid.UUID(user_id)
    group = await db.scalar(select(Group).where(Group.id == group_id).with_for_update())
    if group is None or group.owner_id != uid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")
    try:
        signer = await identity_of(db, uid)
        new = objects.member_list(body.member_list, signer)
        if new.group_id != group_id:
            raise BadObject("another group")
        if new.revision != group.list_revision + 1:
            raise _conflict("list_changed")
        objects.check_follows(new, await _current_list(db, group))
        members = {
            m.user_id: m for m in
            (await db.scalars(select(GroupMembership).where(GroupMembership.group_id == group_id))).all()
        }
        codes: dict[uuid.UUID, str] = dict(
            (await db.execute(select(AccountKeys.user_id, AccountKeys.code).where(AccountKeys.user_id.in_(members))))
            .tuples().all()
        )
        for member, (code, _) in new.members.items():
            # Somebody left, or reset their account, while the list was being made.
            if member not in members or codes.get(member) != code.hex():
                raise _conflict("members_changed")
        db.add(GroupMemberList(group_id=group_id, revision=new.revision, key_number=new.key_number, body=body.member_list))
        if new.key_number != group.key_number:
            # Approvals end with the key they were given for.
            for m in members.values():
                m.approval = None
            group.rekey_requested_at = None
        # The signed list decides these. The columns follow, for the routes that read them.
        group.members_can_approve, group.share_history = new.members_can_approve, new.share_history
        group.list_revision, group.key_number = new.revision, new.key_number
        for m_id in new.members:
            members[m_id].approval = None
        _store_wraps(body.wraps, signer, group, members, set(new.members), overwrite=True)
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
    wraps: Sequence[RingWrapIn], signer: Identity, group: Group,
    members: dict[uuid.UUID, GroupMembership], allowed: set[uuid.UUID], *, overwrite: bool,
) -> list[uuid.UUID]:
    written = []
    for w in wraps:
        parsed = objects.ring_wrap(w.ring_wrap, signer)
        if (parsed.group_id, parsed.key_number, parsed.recipient) != (group.id, group.key_number, w.user_id):
            raise BadObject("a wrap for another group, key or person")
        m = members.get(w.user_id)
        if m is None or w.user_id not in allowed or (not overwrite and m.ring_key_number >= group.key_number):
            continue
        m.ring_wrap, m.ring_key_number = w.ring_wrap, group.key_number
        written.append(w.user_id)
    return written


async def send_wraps(
    db: AsyncSession, group_id: uuid.UUID, user_id: str, wraps: Sequence[RingWrapIn]
) -> list[uuid.UUID]:
    """Fill gaps: any member holding the current key may send it to one who does not.
    Only the owner can replace a wrap somebody already has."""
    uid = uuid.UUID(user_id)
    await _membership(db, group_id, uid)
    # Shares the lock with publish_list, so a wrap cannot land for a key just replaced.
    group = await db.scalar(select(Group).where(Group.id == group_id).with_for_update())
    current = await _current_list(db, group) if group else None
    if group is None or current is None:
        raise _conflict("no_list")
    members = {
        m.user_id: m for m in
        (await db.scalars(select(GroupMembership).where(GroupMembership.group_id == group_id))).all()
    }
    allowed = set(current.members) | {u for u, m in members.items() if m.approval}
    # Admitted by an approval is enough to receive the key, not to pass it on.
    if uid not in current.members:
        raise _conflict("not_on_the_list")
    try:
        done = _store_wraps(
            wraps, await identity_of(db, uid), group, members, allowed, overwrite=uid == group.owner_id
        )
    except BadObject as exc:
        await db.rollback()
        raise objects.refusal(exc) from exc
    await db.commit()
    return done


async def check_admission(
    db: AsyncSession, group: Group, approver: uuid.UUID, admitted: uuid.UUID, body: AdmitIn
) -> None:
    """An approval and key wrap that let `admitted` into `group` right now."""
    current = await _current_list(db, group)
    if current is None:
        raise _conflict("no_list")
    if approver != current.owner and not (current.members_can_approve and approver in current.members):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permission")
    code = await db.scalar(select(AccountKeys.code).where(AccountKeys.user_id == admitted))
    try:
        signer = await identity_of(db, approver)
        a, w = objects.approval(body.approval, signer), objects.ring_wrap(body.ring_wrap, signer)
        if a.group_id != group.id or a.user_id != admitted or a.code.hex() != code:
            raise BadObject("an approval for somebody else")
        if w.group_id != group.id or w.recipient != admitted or w.recipient_code != a.code:
            raise BadObject("a wrap for somebody else")
    except BadObject as exc:
        raise objects.refusal(exc) from exc
    if a.key_number != group.key_number or w.key_number != group.key_number or a.revision > current.revision:
        raise _conflict("list_changed")
