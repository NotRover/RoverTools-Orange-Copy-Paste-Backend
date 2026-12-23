"""An account's public identity, and what it keeps sealed under its own master key: the
identities it has pinned, its settings, and the marker that it moved to v3."""

import uuid
from collections.abc import Iterable, Sequence

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from src import operating_settings
from src import signed_objects as objects
from src.auth.models import Profile
from src.auth.service import enforce_umk_proof
from src.keys.models import AccountKeys
from src.signed_objects import BadObject, Identity
from src.spaces.models import SpaceMembership


def require_enabled() -> None:
    if not operating_settings.get("v3_enabled"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="v3_disabled")


async def identity_of(db: AsyncSession, user_id: uuid.UUID) -> Identity:
    bundle = await db.scalar(select(AccountKeys.bundle).where(AccountKeys.user_id == user_id))
    if bundle is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="no_identity")
    return objects.identity(bundle)


async def set_identity(db: AsyncSession, user_id: str, bundle: str, proof: str | None) -> None:
    """First write wins, as it does for the v2 key: every device of an account derives
    the same bundle, so a different one comes from somebody without the master key."""
    uid = uuid.UUID(user_id)
    try:
        ident = objects.identity(bundle)
    except BadObject as exc:
        raise objects.refusal(exc) from exc
    if ident.user_id != uid:
        raise objects.refusal(BadObject("another account"))
    profile = await db.scalar(select(Profile).where(Profile.id == uid).with_for_update())
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found")
    enforce_umk_proof(profile, proof)
    await db.execute(
        pg_insert(AccountKeys)
        .values(user_id=uid, bundle=bundle, code=ident.code.hex())
        .on_conflict_do_nothing()
    )
    stored = await db.scalar(select(AccountKeys.code).where(AccountKeys.user_id == uid))
    if stored != ident.code.hex():
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="identity_exists")
    await db.commit()


async def own_keys(db: AsyncSession, user_id: str) -> AccountKeys | None:
    return await db.get(AccountKeys, uuid.UUID(user_id))


async def lookup(db: AsyncSession, wanted: Iterable[uuid.UUID]) -> Sequence[AccountKeys]:
    """Bundles by account id. They are public keys and the ids cannot be guessed, so
    knowing one is reason enough. Former members are needed too, to check old items."""
    return (await db.scalars(select(AccountKeys).where(AccountKeys.user_id.in_(list(wanted))))).all()


async def set_pins(db: AsyncSession, user_id: str, pins: str) -> None:
    """The next revision only, so two devices cannot drop each other's pins."""
    uid = uuid.UUID(user_id)
    with objects.refusing_bad():
        revision = objects.pin_store(pins, uid)
    await _next_revision(
        db, uid, AccountKeys.pins_revision, revision, {"pins": pins, "pins_revision": revision}, "pins_changed"
    )


async def set_settings(db: AsyncSession, user_id: str, settings: str) -> None:
    uid = uuid.UUID(user_id)
    with objects.refusing_bad():
        revision = objects.settings(settings, uid)
    await _next_revision(
        db, uid, AccountKeys.settings_revision, revision,
        {"settings": settings, "settings_revision": revision}, "settings_changed",
    )


async def _next_revision(
    db: AsyncSession, uid: uuid.UUID, column: InstrumentedAttribute[int], revision: int, values: dict, reason: str
) -> None:
    saved = await db.scalar(
        update(AccountKeys)
        .where(AccountKeys.user_id == uid, column == revision - 1).values(**values)
        .returning(AccountKeys.user_id)
    )
    await db.commit()
    if saved is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=reason)


async def set_marker(db: AsyncSession, user_id: str, marker: str) -> None:
    uid = uuid.UUID(user_id)
    try:
        objects.marker(marker, await identity_of(db, uid))
    except BadObject as exc:
        raise objects.refusal(exc) from exc
    # Once set it stays: it is what stops an old app writing the old format again.
    await db.execute(
        update(AccountKeys).where(AccountKeys.user_id == uid, AccountKeys.marker.is_(None)).values(marker=marker)
    )
    await db.commit()


async def forget_account(db: AsyncSession, uid: uuid.UUID) -> None:
    """The master key was replaced. Does not commit."""
    keys = await db.get(AccountKeys, uid)
    if keys is not None:
        await db.delete(keys)
    await db.execute(
        update(SpaceMembership)
        .where(SpaceMembership.user_id == uid)
        .values(ring_wrap=None, ring_key_number=0, approval=None)
    )
