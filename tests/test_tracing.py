"""One order for changes, edits that name their base, and following an item."""

import asyncio
import json
import logging
import time
import uuid

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src import metrics
from src import realtime as rt
from src.logs import JsonFormatter
from src.sync import service as sync
from src.sync.schemas_v1 import PushEntry
from src.tracing import catalogue, service
from src.tracing.models import SyncAction, SyncDelivery


def _now() -> int:
    return int(time.time() * 1000)


def _entry(**over) -> dict:
    now = _now()
    return {"client_id": str(uuid.uuid4()), "entry_type": "clipboard", "kind": "text", "encrypted_content": "eA==",
            "created_at": now, "updated_at": now, **over}


def _h(auth: dict) -> dict:
    return {k: v for k, v in auth.items() if not k.startswith("_")}


async def _device(client: AsyncClient, headers: dict, name: str) -> dict:
    r = await client.post("/api/v1/auth/devices", json={"device_name": name, "platform": "windows"}, headers=headers)
    return {**headers, "X-Device-Id": r.json()["device_id"]}


# ── One order ─────────────────────────────────────────────────────────────────


async def test_a_change_never_appears_behind_one_already_visible(migrated_engine):
    """The skipped-change bug. Many accounts save at once while a reader keeps asking
    for the highest number it can see; every later commit must be above it."""
    stop, looking = asyncio.Event(), asyncio.Event()
    seen: list[tuple[int, int]] = []

    async def writer() -> None:
        uid, did = str(uuid.uuid4()), str(uuid.uuid4())
        async with migrated_engine.begin() as conn:
            await conn.execute(text(
                "INSERT INTO profiles (id, display_name, kdf_salt, created_at, updated_at) VALUES (:u, '', '', 0, 0)"
            ), {"u": uid})
            await conn.execute(text(
                "INSERT INTO devices (id, user_id, device_name, platform, app_version, revoked, last_seen_at, created_at) "
                "VALUES (:d, :u, '', '', '', false, 0, 0)"
            ), {"d": did, "u": uid})
        for _ in range(12):
            async with AsyncSession(migrated_engine, autoflush=False) as db:
                await sync.push_entries(db, uid, did, [PushEntry(**_entry()) for _ in range(3)])

    async def reader() -> None:
        async with migrated_engine.connect() as conn:
            while not stop.is_set():
                row = (await conn.execute(text("SELECT count(*), coalesce(max(server_ts), 0) FROM sync_entries"))).one()
                seen.append((row[0], row[1]))
                looking.set()
                await conn.rollback()

    watching = asyncio.create_task(reader())
    await looking.wait()
    await asyncio.gather(*(writer() for _ in range(4)))
    stop.set()
    await watching

    async with migrated_engine.connect() as conn:
        for highest, count in {h: c for c, h in seen}.items():
            at_or_below = await conn.scalar(
                text("SELECT count(*) FROM sync_entries WHERE server_ts <= :h"), {"h": highest}
            )
            assert at_or_below == count, "a change showed up behind the reader's position"
        total, distinct = (await conn.execute(
            text("SELECT count(server_ts), count(DISTINCT server_ts) FROM sync_entries WHERE trace_id IS NOT NULL")
        )).one()
    assert total == distinct
    assert len({h for _, h in seen}) > 5, "the reader has to have looked while saves were landing"


# ── Edits name their base ─────────────────────────────────────────────────────


async def test_an_edit_of_an_old_version_is_refused_with_the_new_one(client, auth_headers):
    laptop = _h(auth_headers)
    pc = await _device(client, laptop, "PC")
    note = _entry(entry_type="note")
    first = (await client.post("/api/v1/sync/push", json={"entries": [note]}, headers=laptop)).json()["accepted"][0]
    base = first["server_ts"]

    # Both edited the same version. The PC's clock is an hour slow, which used to
    # decide the matter.
    edit_a = {**note, "encrypted_content": "YQ==", "updated_at": note["updated_at"] - 3_600_000, "base_ts": base}
    edit_b = {**note, "encrypted_content": "Yg==", "updated_at": _now(), "base_ts": base}
    a = (await client.post("/api/v1/sync/push", json={"entries": [edit_a]}, headers=pc)).json()
    assert len(a["accepted"]) == 1, "an edit of the current version is accepted whatever its clock says"
    b = (await client.post("/api/v1/sync/push", json={"entries": [edit_b]}, headers=laptop)).json()
    assert b["conflicts"][0]["reason"] == "newer_version"
    assert b["conflicts"][0]["current"]["encrypted_content"] == "YQ=="

    merged = {**edit_b, "base_ts": b["conflicts"][0]["current"]["server_ts"]}
    assert (await client.post("/api/v1/sync/push", json={"entries": [merged]}, headers=laptop)).json()["accepted"]


async def test_a_delete_wins_over_a_newer_version(client, auth_headers):
    laptop = _h(auth_headers)
    pc = await _device(client, laptop, "PC")
    note = _entry(entry_type="note")
    base = (await client.post("/api/v1/sync/push", json={"entries": [note]}, headers=laptop)).json()["accepted"][0]["server_ts"]
    await client.post("/api/v1/sync/push", json={"entries": [{**note, "base_ts": base}]}, headers=pc)
    gone = {**note, "deleted_at": _now(), "base_ts": base}
    assert (await client.post("/api/v1/sync/push", json={"entries": [gone]}, headers=laptop)).json()["accepted"]


# ── Following an item ─────────────────────────────────────────────────────────


async def test_trace_shows_who_has_it_and_who_does_not(client, auth_headers, db):
    laptop = _h(auth_headers)
    office = await _device(client, laptop, "Office PC")
    home = await _device(client, laptop, "Home PC")
    trace_id = str(uuid.uuid4())
    entry = _entry(trace_id=trace_id, ms=12)
    await client.post("/api/v1/sync/push", json={"entries": [entry]}, headers=laptop)

    receipt = {"receipts": [{"trace_id": trace_id, "result": "applied", "age_ms": 0}]}
    assert (await client.post("/api/v1/sync/receipts", json=receipt, headers=office)).status_code == 204
    # Seen again in a later pull: it was still applied.
    again = {"receipts": [{"trace_id": trace_id, "result": "skipped", "reason": "already_have"}]}
    assert (await client.post("/api/v1/sync/receipts", json=again, headers=office)).status_code == 204

    body = (await client.get(f"/api/v1/sync/traces/{trace_id}", headers=laptop)).json()
    assert body["action"]["action"] == "save" and body["action"]["result"] == "accepted"
    states = {d["device_name"]: d["state"] for d in body["devices"]}
    assert states == {"Office PC": "applied", "Home PC": "waiting"}
    # A pull carries the same trace, so a device that was away confirms the same action.
    pulled = (await client.get("/api/v1/sync/pull", headers=home)).json()["entries"][0]
    assert pulled["trace_id"] == trace_id


async def test_refusals_are_recorded_even_when_the_batch_is_undone(client, auth_headers):
    h = _h(auth_headers)
    bad = _entry(space_ids=[str(uuid.uuid4())], trace_id=str(uuid.uuid4()))
    assert (await client.post("/api/v1/sync/push", json={"entries": [_entry(), bad]}, headers=h)).status_code == 422
    actions = (await client.get("/api/v1/sync/actions", headers=h)).json()["actions"]
    assert {(a["result"], a["reason"]) for a in actions} == {("refused", "not_a_member")}


async def test_strangers_cannot_read_or_confirm_a_trace(client, auth_headers, db):
    from tests.conftest import make_token

    trace_id = str(uuid.uuid4())
    await client.post("/api/v1/sync/push", json={"entries": [_entry(trace_id=trace_id)]}, headers=_h(auth_headers))
    token = {"Authorization": f"Bearer {make_token(str(uuid.uuid4()))}"}
    await client.post("/api/v1/auth/bootstrap", json={}, headers=token)
    stranger = await _device(client, token, "X")
    assert (await client.get(f"/api/v1/sync/traces/{trace_id}", headers=stranger)).status_code == 404
    receipt = {"receipts": [{"trace_id": trace_id, "result": "applied"}]}
    assert (await client.post("/api/v1/sync/receipts", json=receipt, headers=stranger)).status_code == 204
    assert await db.scalar(select(func.count()).select_from(SyncDelivery)) == 0


@pytest.mark.parametrize("bad", [
    {"result": "applied", "reason": "the text was: hello"}, {"result": "hello"},
])
async def test_receipts_take_codes_only(client, auth_headers, bad):
    body = {"receipts": [{"trace_id": str(uuid.uuid4()), **bad}]}
    assert (await client.post("/api/v1/sync/receipts", json=body, headers=_h(auth_headers))).status_code == 422


async def test_no_content_reaches_a_log_a_table_or_a_metric(client, auth_headers, db, caplog):
    marker = "TUFSS0VS" * 3
    with caplog.at_level(logging.DEBUG):
        await client.post("/api/v1/sync/push", headers=_h(auth_headers), json={"entries": [
            _entry(encrypted_content=marker, encrypted_metadata=marker, wrapped_keys=json.dumps({"personal": marker})),
        ]})
        await client.post("/api/v1/sync/push", headers=_h(auth_headers), json={"entries": [
            _entry(encrypted_content=marker, blob_key=f"{uuid.uuid4()}/{'a' * 32}"),
        ]})
    lines = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    assert '"accepted"' in lines and '"refused"' in lines
    assert marker not in lines
    assert marker not in "\n".join(metrics.render())
    rows = (await db.execute(select(func.row_to_json(SyncAction.__table__.table_valued())))).scalars().all()
    assert rows and marker not in json.dumps(rows, default=str)


def test_an_unlisted_field_cannot_be_logged():
    with pytest.raises(ValueError):
        catalogue.log_step("accepted", label="my password")


# ── The live path ─────────────────────────────────────────────────────────────


class _Socket:
    def __init__(self) -> None:
        self.got: list[dict] = []

    async def send_text(self, raw: str) -> None:
        self.got.append(json.loads(raw))

    async def close(self, code: int = 1000) -> None: ...


class _DeadRedis(FakeRedis):
    async def publish(self, *a, **k):
        from redis.exceptions import ConnectionError
        raise ConnectionError("down")


async def test_an_item_still_arrives_when_redis_is_down_and_is_noted():
    uid, dev, trace_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    ws = _Socket()
    await rt._register(ws, dev, [f"user:{uid}"])  # type: ignore[arg-type]
    service._delivered.clear()
    try:
        await rt.publish_sync_entry(_DeadRedis(), uid, "other", {"trace_id": trace_id, "user_id": uid}, [])
        await rt._tell_everyone_to_catch_up()
        await asyncio.sleep(0.02)
    finally:
        await rt._unregister(ws)  # type: ignore[arg-type]
    assert [m["event"] for m in ws.got] == ["sync:entry", "sync:catch_up"]
    assert [str(d["trace_id"]) for d in service._delivered] == [trace_id]
    service._delivered.clear()


async def test_a_changed_setting_reaches_open_apps(monkeypatch):
    uid, dev = str(uuid.uuid4()), str(uuid.uuid4())
    ws, other = _Socket(), _Socket()
    reloaded = []

    async def reload() -> None:
        reloaded.append(1)

    monkeypatch.setattr(rt.operating_settings, "reload", reload)
    await rt._register(ws, dev, [f"user:{uid}", rt.BROADCAST_CHANNEL])  # type: ignore[arg-type]
    await rt._register(other, dev, [rt.BROADCAST_CHANNEL])  # type: ignore[arg-type]
    try:
        await rt._dispatch(f"config:account:{uid}", "{}")
        await asyncio.sleep(0.02)
        assert ([m["event"] for m in ws.got], other.got, reloaded) == (["config:changed"], [], [])
        await rt._dispatch("config:settings", "{}")
        await asyncio.sleep(0.02)
        assert (len(ws.got), len(other.got), reloaded) == (2, 1, [1])
    finally:
        await rt._unregister(ws)  # type: ignore[arg-type]
        await rt._unregister(other)  # type: ignore[arg-type]


async def test_a_device_that_stops_reading_does_not_hold_up_the_rest(monkeypatch):
    monkeypatch.setattr(rt, "SOCKET_QUEUE", 3)
    uid = str(uuid.uuid4())
    closed = []

    class Stuck(_Socket):
        async def send_text(self, raw: str) -> None:
            await asyncio.sleep(30)

        async def close(self, code: int = 1000) -> None:
            closed.append(code)

    stuck, fine = Stuck(), _Socket()
    await rt._register(stuck, str(uuid.uuid4()), [f"user:{uid}"])  # type: ignore[arg-type]
    await rt._register(fine, str(uuid.uuid4()), [f"user:{uid}"])  # type: ignore[arg-type]
    try:
        started = time.perf_counter()
        for n in range(8):
            await rt._broadcast_local(f"user:{uid}", json.dumps({"event": "x", "n": n}))
            await asyncio.sleep(0.002)
        assert time.perf_counter() - started < 1
        assert [m["n"] for m in fine.got] == list(range(8))
        assert closed == [1011] and stuck not in rt._ws_device
    finally:
        await rt._unregister(stuck)  # type: ignore[arg-type]
        await rt._unregister(fine)  # type: ignore[arg-type]


# ── Files, and devices that were away too long ────────────────────────────────


@pytest.mark.parametrize("size,status", [(100, 200), (101, 422)])
async def test_a_push_confirms_the_file_it_names(client, auth_headers, db, monkeypatch, size, status):
    from src.blobs import s3
    from src.blobs.models import Blob

    uid = auth_headers["_user_id"]
    key = f"{uid}/{uuid.uuid4().hex}"
    db.add(Blob(key=key, user_id=uuid.UUID(uid), mime_type="image/png", size_bytes=100, checksum="a" * 64,
                confirmed=False, created_at=_now()))
    await db.commit()
    monkeypatch.setattr(s3, "head_object", lambda _key: s3.ObjectHead(size_bytes=size, checksum_sha256=None))
    monkeypatch.setattr(s3, "delete_object", lambda _key: None)
    r = await client.post("/api/v1/sync/push", headers=_h(auth_headers),
                          json={"entries": [_entry(kind="image", blob_key=key, blob_size=100)]})
    assert r.status_code == status, r.text
    if status == 200:
        assert await db.scalar(select(Blob.confirmed).where(Blob.key == key)) is True


@pytest.mark.parametrize("days,incomplete", [(None, False), (89, False), (91, True)])
async def test_a_device_away_too_long_is_told_its_removals_are_incomplete(client, auth_headers, days, incomplete):
    after = 0 if days is None else _now() - days * 86_400_000
    body = (await client.get("/api/v1/sync/pull", params={"after_ts": after}, headers=_h(auth_headers))).json()
    assert body["removals_incomplete"] is incomplete
