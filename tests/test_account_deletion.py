"""Deleting an account, against the schema the migrations really build."""

import json
import time
import uuid

import pytest
from fakeredis.aioredis import FakeRedis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src import supabase_admin
from src.admin import service
from src.auth.models import Device, Profile
from src.blobs.models import Blob
from src.spaces.models import Space, SpaceMembership
from src.sync.models import SyncEntry

NOW = int(time.time() * 1000)


@pytest.fixture
def supabase_calls(monkeypatch) -> list[str]:
    calls: list[str] = []

    async def fake_delete(user_id: str) -> None:
        calls.append(user_id)

    monkeypatch.setattr(supabase_admin, "delete_user", fake_delete)
    monkeypatch.setattr(supabase_admin, "require_config", lambda: ("", {}))
    return calls


async def _account(db: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    uid, did = uuid.uuid4(), uuid.uuid4()
    db.add(Profile(id=uid, kdf_salt="s", created_at=NOW, updated_at=NOW))
    await db.flush()
    db.add(Device(id=did, user_id=uid, platform="windows", created_at=NOW, last_seen_at=NOW))
    await db.flush()
    return uid, did


def _entry(uid: uuid.UUID, did: uuid.UUID, spaces: list[uuid.UUID], blob: str | None = None) -> SyncEntry:
    return SyncEntry(
        client_id=str(uuid.uuid4()), user_id=uid, device_id=did, entry_type="clipboard",
        encrypted_content="x", created_at=NOW, updated_at=NOW, server_ts=NOW, space_ids=spaces, blob_key=blob,
    )


async def test_deletes_an_account_that_synced_uploaded_and_shared(migrated_engine, supabase_calls):
    redis = FakeRedis(decode_responses=True)
    async with AsyncSession(migrated_engine, expire_on_commit=False, autoflush=False) as db:
        uid, did = await _account(db)
        friend, friend_dev = await _account(db)
        owned = Space(owner_id=uid, name="mine", created_at=NOW)
        joined = Space(owner_id=friend, name="theirs", created_at=NOW)
        db.add_all([owned, joined])
        await db.flush()
        third, _ = await _account(db)
        db.add_all([
            SpaceMembership(space_id=owned.id, user_id=uid, role="owner", joined_at=NOW),
            SpaceMembership(space_id=owned.id, user_id=friend, joined_at=NOW),
            SpaceMembership(space_id=joined.id, user_id=friend, role="owner", wrapped_space_keys="o", joined_at=NOW),
            SpaceMembership(space_id=joined.id, user_id=uid, wrapped_space_keys="w", joined_at=NOW),
            SpaceMembership(space_id=joined.id, user_id=third, wrapped_space_keys="t", joined_at=NOW),
            Blob(key=f"{uid}/k", user_id=uid, mime_type="i", size_bytes=1, checksum="c", confirmed=True, created_at=NOW),
            _entry(uid, did, [joined.id], f"{uid}/k"),
        ])
        kept = _entry(friend, friend_dev, [])
        db.add(kept)
        await db.commit()

        channel = redis.pubsub()
        await channel.subscribe(f"user:{friend}")
        await service.delete_user(db, redis, uid)

        for table, column in (
            ("profiles", "id"), ("devices", "user_id"), ("sync_entries", "user_id"),
            ("space_memberships", "user_id"), ("spaces", "owner_id"),
        ):
            left = await db.scalar(text(f"SELECT count(*) FROM {table} WHERE {column} = :u"), {"u": uid})
            assert left == 0, table
        assert supabase_calls == [str(uid)]
        # The reaper still has what it needs to delete the file.
        assert await db.scalar(select(Blob.confirmed).where(Blob.user_id == uid)) is False
        # Somebody else's data is untouched, and the space they own must replace its key.
        assert await db.scalar(select(SyncEntry.id).where(SyncEntry.id == kept.id)) == kept.id
        await db.refresh(joined)
        assert joined.rekey_requested_at is not None
        wraps = dict(
            (await db.execute(
                select(SpaceMembership.user_id, SpaceMembership.wrapped_space_keys)
                .where(SpaceMembership.space_id == joined.id)
            )).tuples().all()
        )
        assert wraps == {friend: "o", third: "t"}, "they keep the old key until the new one comes"

        told = []
        while (m := await channel.get_message(timeout=0.2)) is not None:
            if m["type"] == "message":
                told.append(json.loads(m["data"]))
        assert [t["payload"]["action"] for t in told] == ["deleted"]


async def test_running_it_twice_is_safe(migrated_engine, supabase_calls):
    async with AsyncSession(migrated_engine, expire_on_commit=False, autoflush=False) as db:
        uid, _ = await _account(db)
        await db.commit()
        redis = FakeRedis(decode_responses=True)
        await service.delete_user(db, redis, uid)
        await service.delete_user(db, redis, uid)
        assert supabase_calls == [str(uid), str(uid)]
