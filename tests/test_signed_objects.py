"""The server half of v3. Objects are built here from FORMAT.md, and the parser is also
run on `signed_objects.json`, the app's own fixed examples, so the two sides cannot drift."""

import asyncio
import base64
import json
import os
import time
import uuid
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src import operating_settings
from src.accounts import service as accounts
from src.auth.models import Profile
from src import signed_objects as o
from src.keys import service as keys
from src.groups import member_lists
from src.groups.models import Group, GroupMemberList, GroupMembership
from src.groups.schemas_v1 import ChainIn
from tests.conftest import make_token

GOLDEN = {
    k: base64.b64encode(bytes.fromhex(v)).decode() if k not in ("comparison_code",) else v
    for k, v in json.loads((Path(__file__).parent / "signed_objects.json").read_text()).items()
}
P = "/api/v1"


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(operating_settings, "_stored", {"v3_enabled": True})
    accounts.forget()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _n(value: int, size: int) -> bytes:
    return value.to_bytes(size, "big")


class Person:
    """An account that can sign, and the HTTP headers of one of its devices."""

    def __init__(self) -> None:
        self.id = uuid.uuid4()
        self.key = Ed25519PrivateKey.generate()
        self.kem = os.urandom(1216)
        self.headers: dict = {}

    def _sign(self, label: str, body: bytes) -> str:
        return _b64(body + self.key.sign(o._label(label) + body))

    @property
    def bundle(self) -> str:
        pub = self.key.public_key().public_bytes_raw()
        return self._sign("sig/identity-bundle", bytes([3, 1]) + self.id.bytes + pub + self.kem)

    @property
    def code(self) -> bytes:
        return o.identity(self.bundle).code

    def signed(self, kind: int, body: bytes) -> str:
        return self._sign(o._SIG_LABEL[kind], bytes([3, kind]) + self.id.bytes + self.code + body)

    def list(self, group, key: int, revision: int, members, previous: bytes = bytes(32), approve: int = 1) -> str:
        rows = b"".join(
            m.id.bytes + m.code + bytes([1 if m is self else 2]) for m in sorted(members, key=lambda m: m.id.bytes)
        )
        return self.signed(o.LIST, group.bytes + _n(key, 4) + _n(revision, 8) + bytes([approve, 1])
                           + bytes([key]) * 32 + previous + _n(len(members), 2) + rows)

    def wrap(self, group, key: int, to: Person) -> dict:
        body = group.bytes + _n(key, 4) + to.id.bytes + to.code + os.urandom(1120 + 36 + 32 * key + 16)
        return {"user_id": str(to.id), "ring_wrap": self.signed(o.RING, body)}

    def approve(self, group, key: int, revision: int, who: Person) -> str:
        return self.signed(o.APPROVAL, group.bytes + _n(key, 4) + _n(revision, 8) + who.id.bytes + who.code + _n(1, 8))

    def item(self, item_id=None, base=0, groups=(), content=b"sealed", delete=False, key=1, now=None, seq=1, **over) -> dict:
        item_id, now = item_id or uuid.uuid4(), now or int(time.time() * 1000)
        head = item_id.bytes + bytes([1, 1]) + _n(now, 8) + _n(now, 8) + _n(base, 8)
        if delete:
            record = self.signed(o.TOMBSTONE, head + bytes([0, 1]) + bytes(136))
        else:
            commitment = b"\x07" * 32
            record = self.signed(o.ITEM, head + bytes([0, 0]) + bytes(40) + commitment
                                 + o.content_hash(content) + o.metadata_hash(b"meta"))
        shares = {} if delete else {
            str(s): self.signed(o.SHARE, s.bytes + _n(key, 4) + item_id.bytes + b"\x01" + b"\x07" * 32
                                + _n(seq, 8) + os.urandom(60))
            for s in groups
        }
        return {
            "client_id": str(item_id), "entry_type": "clipboard", "kind": "text", "format": 3,
            "encrypted_content": "" if delete else _b64(content), "encrypted_metadata": None if delete else _b64(b"meta"),
            "created_at": now, "updated_at": now, "deleted_at": now if delete else None,
            "group_ids": [str(s) for s in groups], "record": record, "shares": shares,
            "wrapped_keys": json.dumps({"personal": "eA=="}), **over,
        }

    def remove(self, group, author: Person, item_id: uuid.UUID, seq=1) -> str:
        return self.signed(o.REMOVAL, group.bytes + author.id.bytes + author.code + item_id.bytes + b"\x01"
                           + _n(seq, 8) + _n(1, 8))


async def _person(client) -> Person:
    p = Person()
    p.headers = {"Authorization": f"Bearer {make_token(str(p.id))}"}
    assert (await client.post(f"{P}/auth/bootstrap", json={}, headers=p.headers)).status_code == 200
    r = await client.post(f"{P}/auth/devices", json={"platform": "windows"}, headers=p.headers)
    p.headers["X-Device-Id"] = r.json()["device_id"]
    r = await client.put(f"{P}/account/keys/bundle", json={"bundle": p.bundle}, headers=p.headers)
    assert r.status_code == 204, r.text
    return p


async def _group(client, db, owner: Person, *members: Person) -> uuid.UUID:
    r = await client.post(f"{P}/groups", json={"name": "s"}, headers=owner.headers)
    sid = uuid.UUID(r.json()["group_id"])
    for m in members:
        db.add(GroupMembership(group_id=sid, user_id=m.id, role="member", joined_at=0))
    await db.commit()
    body = {"member_list": owner.list(sid, 1, 1, [owner, *members]),
            "wraps": [owner.wrap(sid, 1, m) for m in (owner, *members)]}
    r = await client.post(f"{P}/groups/{sid}/chain", json=body, headers=owner.headers)
    assert r.status_code == 204, r.text
    return sid


async def _push(client, who: Person, *entries: dict):
    return await client.post(f"{P}/sync/push", json={"entries": list(entries)}, headers=who.headers)


async def _refused(client, who, entry) -> str:
    return (await _push(client, who, entry)).json()["conflicts"][0]["reason"]


# ── The two sides agree on the bytes ──────────────────────────────────────────


def test_the_apps_own_examples_are_accepted():
    alice = o.identity(GOLDEN["bundle"])
    assert alice.code.hex() == json.loads((Path(__file__).parent / "signed_objects.json").read_text())["identity_code"]
    one, two = o.member_list(GOLDEN["member_list_1"], None), o.member_list(GOLDEN["member_list_2"], None)
    o.check_follows(one, None)
    o.check_follows(two, one)
    assert (one.revision, two.revision) == (1, 2)
    signer = alice
    record = o.item_record(GOLDEN["item_record"], signer)
    assert record.content_hash == o.content_hash(o.decode(GOLDEN["content"]))
    assert record.metadata_hash == o.metadata_hash(o.decode(GOLDEN["metadata"]))
    assert o.share(GOLDEN["group_share"], signer).key_commitment == record.key_commitment
    assert o.item_record(GOLDEN["tombstone"], signer).deleted
    assert o.pin_store(GOLDEN["pin_store"], signer.user_id) >= 1
    assert o.settings(GOLDEN["settings"], signer.user_id) >= 1
    o.marker(GOLDEN["account_marker"], signer)


@pytest.mark.parametrize("name", ["item_record", "tombstone", "group_share"])
def test_one_changed_byte_is_refused(name):
    alice, raw = o.identity(GOLDEN["bundle"]), o.decode(GOLDEN[name])
    read = o.share if name == "group_share" else o.item_record
    for i in range(len(raw)):
        broken = raw[:i] + bytes([raw[i] ^ 1]) + raw[i + 1 :]
        with pytest.raises(o.BadObject):
            read(_b64(broken), alice)
    for cut in (0, 1, 50, len(raw) - 1):
        with pytest.raises(o.BadObject):
            read(_b64(raw[:cut]), alice)


# ── Identities ────────────────────────────────────────────────────────────────


async def test_an_identity_cannot_be_replaced_or_borrowed(client):
    alice, mallory = await _person(client), Person()
    mallory.id = alice.id  # a stolen token, without the master key
    r = await client.put(f"{P}/account/keys/bundle", json={"bundle": mallory.bundle}, headers=alice.headers)
    assert (r.status_code, r.json()["detail"]) == (409, "identity_exists")
    r = await client.put(f"{P}/account/keys/bundle", json={"bundle": Person().bundle}, headers=alice.headers)
    assert r.status_code == 422


async def test_bundles_are_found_by_account_id(client):
    alice, bob = [await _person(client) for _ in range(2)]
    ask = {"user_ids": [str(alice.id), str(uuid.uuid4())]}
    r = await client.post(f"{P}/identities/lookup", json=ask, headers=bob.headers)
    assert r.json() == [{"user_id": str(alice.id), "bundle": alice.bundle}]
    assert (await client.post(f"{P}/identities/lookup", json=ask)).status_code in (401, 403)


async def test_an_invite_tells_the_inviter_whom_to_approve(client, db):
    alice, bob = [await _person(client) for _ in range(2)]
    sid = await _group(client, db, alice)
    await db.execute(update(Profile).where(Profile.id == bob.id).values(email="bob@example.com"))
    await db.commit()
    ask = {"email": "bob@example.com"}
    inv = (await client.post(f"{P}/groups/{sid}/invites", json=ask, headers=alice.headers)).json()
    assert inv["invitee_user_id"] == str(bob.id)
    seen = (await client.get(f"{P}/invites", headers=bob.headers)).json()["received"]
    assert [i["invitee_user_id"] for i in seen] == [None]


@pytest.mark.parametrize("name,kind,size", [("pins", 10, 96), ("settings", 13, 40)])
async def test_pins_and_settings_only_move_one_revision(client, name, kind, size):
    alice = await _person(client)

    def store(rev: int) -> dict:
        return {name: _b64(bytes([3, kind]) + alice.id.bytes + _n(rev, 8) + os.urandom(28 + size))}

    url = f"{P}/account/keys/{name}"
    codes = [(await client.put(url, json=store(n), headers=alice.headers)).status_code for n in (1, 1, 3, 2)]
    assert codes == [204, 409, 409, 204]
    assert (await client.get(url, headers=alice.headers)).json()["revision"] == 2


# ── Groups ────────────────────────────────────────────────────────────────────


async def test_two_owner_devices_cannot_both_change_the_key(migrated_engine):
    """On real connections at the same moment, so the lock is what is being tested."""
    owner = Person()
    sid = uuid.uuid4()
    async with migrated_engine.begin() as conn:
        for sql in (
            "INSERT INTO profiles (id, display_name, kdf_salt, created_at, updated_at) VALUES (:u, '', '', 0, 0)",
            "INSERT INTO groups (id, owner_id, name, created_at) VALUES (:s, :u, '', 0)",
            "INSERT INTO group_memberships (group_id, user_id, role, joined_at) VALUES (:s, :u, 'owner', 0)",
            "INSERT INTO account_keys (user_id, bundle, code) VALUES (:u, :b, :c)",
        ):
            values = {"u": owner.id, "s": sid, "b": owner.bundle, "c": owner.code.hex()}
            await conn.execute(text(sql), {k: v for k, v in values.items() if f":{k}" in sql})

    together = asyncio.Barrier(1)

    async def publish(body: ChainIn) -> str:
        async with AsyncSession(migrated_engine) as db:
            await db.execute(text("SELECT 1"))  # connected before anybody starts
            await together.wait()
            try:
                return str(await member_lists.publish_list(db, sid, str(owner.id), body))
            except Exception as exc:
                return getattr(exc, "detail", repr(exc))

    first = owner.list(sid, 1, 1, [owner])
    assert await publish(ChainIn(member_list=first)) == "1"
    previous = o.member_list(first, None).hash
    bodies = [
        ChainIn.model_validate({"member_list": owner.list(sid, 2, 2, [owner], previous),
                                "wraps": [owner.wrap(sid, 2, owner)]}) for _ in range(4)
    ]
    together = asyncio.Barrier(4)
    assert sorted(await asyncio.gather(*map(publish, bodies))) == ["2", *["list_changed"] * 3]
    async with migrated_engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM group_member_lists WHERE group_id = :s"), {"s": sid}) == 2
        stored = await conn.scalar(text("SELECT ring_wrap FROM group_memberships WHERE group_id = :s"), {"s": sid})
    assert stored in {b.wraps[0].ring_wrap for b in bodies}, "the wrap belongs to the list that won"


async def test_lists_that_do_not_follow_are_refused(client, db):
    owner, bob, eve = [await _person(client) for _ in range(3)]
    sid = await _group(client, db, owner, bob)
    chain = (await client.get(f"{P}/groups/{sid}/chain", headers=bob.headers)).json()
    prev = o.member_list(chain["lists"][0], None).hash
    cases = {
        "removed without a new key": (owner.list(sid, 1, 2, [owner], prev), 422),
        "skipped key number": (owner.list(sid, 3, 2, [owner, bob], prev), 422),
        "wrong previous list": (owner.list(sid, 2, 2, [owner, bob], b"\x01" * 32), 422),
        "replayed": (chain["lists"][0], 409),
        "a stranger on it": (owner.list(sid, 1, 2, [owner, bob, eve], prev), 409),
        "signed by a member": (bob.list(sid, 2, 2, [bob], prev), 422),
    }
    for name, (body, code) in cases.items():
        r = await client.post(f"{P}/groups/{sid}/chain", json={"member_list": body}, headers=owner.headers)
        assert r.status_code == code, f"{name}: {r.text}"
    ok = owner.list(sid, 2, 2, [owner, bob], prev)
    assert (await client.post(f"{P}/groups/{sid}/chain", json={"member_list": ok}, headers=owner.headers)).status_code == 204
    assert (await client.post(f"{P}/groups/{sid}/chain", json={"member_list": ok}, headers=bob.headers)).status_code == 404


async def test_a_member_without_the_key_waits_and_any_member_can_help(client, db):
    owner, bob, carol = [await _person(client) for _ in range(3)]
    sid = await _group(client, db, owner, bob, carol)
    prev = o.member_list((await client.get(f"{P}/groups/{sid}/chain", headers=bob.headers)).json()["lists"][0], None).hash
    body = {"member_list": owner.list(sid, 2, 2, [owner, bob, carol], prev),
            "wraps": [owner.wrap(sid, 2, owner), owner.wrap(sid, 2, bob)]}
    assert (await client.post(f"{P}/groups/{sid}/chain", json=body, headers=owner.headers)).status_code == 204
    waiting = (await client.get(f"{P}/groups/{sid}/chain", headers=bob.headers)).json()["waiting"]
    assert waiting == [str(carol.id)]
    await client.post(f"{P}/groups/{sid}/wraps", json={"wraps": [bob.wrap(sid, 2, carol), bob.wrap(sid, 2, owner)]},
                      headers=bob.headers)
    chain = (await client.get(f"{P}/groups/{sid}/chain", headers=owner.headers)).json()
    assert chain["waiting"] == []
    assert chain["ring_wrap"] == body["wraps"][0]["ring_wrap"], "a member may fill a gap, not replace a wrap"


async def test_a_join_request_is_let_in_with_a_signed_approval(client, db):
    owner, bob, eve = [await _person(client) for _ in range(3)]
    sid = await _group(client, db, owner)
    code = (await client.get(f"{P}/groups/{sid}", headers=owner.headers)).json()["invite_code"]
    await client.post(f"{P}/groups/join", json={"invite_code": code}, headers=bob.headers)
    request = (await client.get(f"{P}/groups/{sid}/join-requests", headers=owner.headers)).json()[0]["id"]
    url = f"{P}/groups/{sid}/join-requests/{request}/approve"
    wrong = {"approval": owner.approve(sid, 1, 1, eve), "ring_wrap": owner.wrap(sid, 1, eve)["ring_wrap"]}
    assert (await client.post(url, json={"admission": wrong}, headers=owner.headers)).status_code == 422
    good = {"approval": owner.approve(sid, 1, 1, bob), "ring_wrap": owner.wrap(sid, 1, bob)["ring_wrap"]}
    r = await client.post(url, json={"admission": good}, headers=owner.headers)
    assert r.status_code == 204, r.text
    chain = (await client.get(f"{P}/groups/{sid}/chain", headers=bob.headers)).json()
    assert chain["ring_wrap"] == good["ring_wrap"]
    assert chain["approvals"] == [{"user_id": str(bob.id), "approval": good["approval"]}]
    r = await client.post(f"{P}/groups/{sid}/wraps", json={"wraps": [bob.wrap(sid, 1, owner)]}, headers=bob.headers)
    assert r.json()["detail"] == "not_on_the_list", "let in, but not yet able to pass the key on"


# ── Items ─────────────────────────────────────────────────────────────────────


async def test_an_item_reaches_a_member_with_only_their_share(client, db):
    owner, bob = [await _person(client) for _ in range(2)]
    shared, private = await _group(client, db, owner, bob), await _group(client, db, owner)
    entry = owner.item(groups=[shared, private])
    assert (await _push(client, owner, entry)).json()["accepted"]
    pull = f"{P}/sync/pull"
    assert (await client.get(pull, headers=bob.headers)).json()["entries"] == [], "an old app is not sent v3"
    got = (await client.get(pull, params={"max_format": 3}, headers=bob.headers)).json()["entries"][0]
    assert (got["format"], got["version"], got["record"]) == (3, 1, entry["record"])
    assert got["shares"] == {str(shared): entry["shares"][str(shared)]}
    assert got["wrapped_keys"] == "{}"
    mine = (await client.get(pull, params={"max_format": 3}, headers=owner.headers)).json()["entries"][0]
    assert set(mine["shares"]) == {str(shared), str(private)}


async def test_versions(client):
    alice = await _person(client)
    first = alice.item()
    iid = uuid.UUID(first["client_id"])
    assert (await _push(client, alice, first)).json()["accepted"]
    assert (await _push(client, alice, first)).json()["accepted"], "a retry after a lost answer is not an error"
    # Two devices edit version 1. The clocks point the wrong way and do not matter.
    a = alice.item(iid, base=1, content=b"a", now=1000)
    b = alice.item(iid, base=1, content=b"b")
    assert (await _push(client, alice, a)).json()["accepted"]
    conflict = (await _push(client, alice, b)).json()["conflicts"][0]
    assert (conflict["reason"], conflict["current"]["version"]) == ("newer_version", 2)
    assert await _refused(client, alice, alice.item(iid, base=1, delete=True)) == "newer_version"
    assert (await _push(client, alice, alice.item(iid, base=2, delete=True))).json()["accepted"]
    assert await _refused(client, alice, first) == "newer_version", "a replay does not bring it back"


async def test_what_the_record_does_not_say_is_refused(client):
    alice, mallory = [await _person(client) for _ in range(2)]
    good = alice.item()
    cases = {
        "content": {"encrypted_content": _b64(b"swapped")}, "metadata": {"encrypted_metadata": _b64(b"x")},
        "pin": {"pinned": True}, "kind": {"kind": "html"}, "id": {"client_id": str(uuid.uuid4())},
        "time": {"updated_at": good["updated_at"] + 1}, "deleted": {"deleted_at": good["updated_at"]},
        "unsigned": {"record": None}, "somebody else's": {"record": mallory.item()["record"]},
        "file size": {"blob_size": 5}, "share for no group": {"shares": {str(uuid.uuid4()): "eA=="}},
    }
    for name, change in cases.items():
        r = await _push(client, alice, {**good, **change})
        assert r.status_code == 422 and r.json()["detail"].startswith("bad_object"), f"{name}: {r.text}"


async def test_a_share_under_an_old_group_key_is_refused(client, db):
    owner = await _person(client)
    sid = await _group(client, db, owner)
    stored = owner.item(groups=[sid])
    await _push(client, owner, stored)
    prev = o.member_list((await client.get(f"{P}/groups/{sid}/chain", headers=owner.headers)).json()["lists"][0], None).hash
    r = await client.post(f"{P}/groups/{sid}/chain", json={"member_list": owner.list(sid, 2, 2, [owner], prev)},
                          headers=owner.headers)
    assert r.status_code == 204
    assert await _refused(client, owner, owner.item(groups=[sid], key=1)) == "stale_group_key"
    assert (await _push(client, owner, owner.item(groups=[sid], key=2))).json()["accepted"]
    assert (await _push(client, owner, stored)).json()["accepted"], "a share already stored stays good"


async def test_leaving_a_group_needs_a_signed_removal(client, db):
    owner, bob = [await _person(client) for _ in range(2)]
    sid = await _group(client, db, owner, bob)
    entry = bob.item(groups=[sid])
    iid = uuid.UUID(entry["client_id"])
    await _push(client, bob, entry)
    out = {**entry, "group_ids": [], "shares": {}}
    r = await _push(client, bob, out)
    assert (r.status_code, r.json()["detail"]) == (422, "unsigned_removal")
    # A device that has not seen the share is told it is behind, not that it did wrong.
    behind = bob.item(iid, version=5, base=4)
    assert await _refused(client, bob, behind) == "newer_version"
    signed = bob.remove(sid, bob, iid)
    assert (await _push(client, bob, {**out, "removals": {str(sid): signed}})).json()["accepted"]
    removals = (await client.get(f"{P}/sync/pull", params={"max_format": 3}, headers=owner.headers)).json()["removals"]
    assert [r["removal"] for r in removals] == [signed]


async def test_somebody_who_left_cannot_write_into_the_group(client, db):
    owner, bob = [await _person(client) for _ in range(2)]
    sid = await _group(client, db, owner, bob)
    entry = bob.item(groups=[sid])
    iid = uuid.UUID(entry["client_id"])
    await _push(client, bob, entry)
    await client.delete(f"{P}/groups/{sid}/members/{bob.id}", headers=owner.headers)
    r = await _push(client, bob, bob.item(iid, base=1, groups=[sid]))
    assert (r.status_code, r.json()["detail"]) == (422, "not_a_member")
    gone = bob.item(iid, base=1, groups=[sid], delete=True)
    assert (await _push(client, bob, gone)).json()["accepted"], "they can still delete their own item"


async def test_a_new_key_answers_the_request_for_one(client, db):
    owner, bob = [await _person(client) for _ in range(2)]
    sid = await _group(client, db, owner, bob)
    await client.delete(f"{P}/groups/{sid}/members/{bob.id}", headers=owner.headers)
    group = await db.get_one(Group, sid, populate_existing=True)
    assert group.rekey_requested_at
    first = await db.scalar(select(GroupMemberList.body).where(GroupMemberList.group_id == sid))
    prev = o.member_list(first, None).hash
    body = {"member_list": owner.list(sid, 2, 2, [owner], prev), "wraps": [owner.wrap(sid, 2, owner)]}
    assert (await client.post(f"{P}/groups/{sid}/chain", json=body, headers=owner.headers)).status_code == 204
    await db.refresh(group)
    assert group.rekey_requested_at is None


async def test_the_owner_takes_an_item_down_with_a_signature(client, db):
    owner, bob = [await _person(client) for _ in range(2)]
    sid = await _group(client, db, owner, bob)
    entry = bob.item(groups=[sid])
    iid = uuid.UUID(entry["client_id"])
    await _push(client, bob, entry)
    assert (await client.delete(f"{P}/groups/{sid}/entries/{iid}", headers=owner.headers)).status_code == 422
    url = f"{P}/groups/{sid}/entries/{iid}/remove"
    forged = {"removal": owner.remove(sid, bob, uuid.uuid4())}
    assert (await client.post(url, json=forged, headers=owner.headers)).status_code == 422
    signed = {"removal": owner.remove(sid, bob, iid)}
    assert (await client.post(url, json=signed, headers=owner.headers)).status_code == 204
    got = (await client.get(f"{P}/sync/pull", params={"max_format": 3}, headers=bob.headers)).json()
    assert got["entries"][0]["shares"] == {} and got["removals"][0]["removal"] == signed["removal"]


async def test_a_comment_is_bound_to_its_item_and_cannot_be_repeated(client, db):
    owner = await _person(client)
    sid, iid, cid = await _group(client, db, owner), uuid.uuid4(), uuid.uuid4()
    body = owner.signed(o.COMMENT, sid.bytes + _n(1, 4) + cid.bytes + owner.id.bytes + owner.code + iid.bytes
                        + b"\x01" + _n(1, 8) + os.urandom(40))
    comment = {"client_id": str(iid), "format": 3, "id": str(cid), "encrypted_body": body}
    url = f"{P}/groups/{sid}/comments"
    moved = {**comment, "client_id": str(uuid.uuid4())}
    codes = [(await client.post(url, json=c, headers=owner.headers)).status_code for c in (moved, comment, comment)]
    assert codes == [422, 201, 409]


# ── Moving over, and turning v2 off ───────────────────────────────────────────


def _v2(entry_id: str | None = None) -> dict:
    now = int(time.time() * 1000)
    return {"client_id": entry_id or str(uuid.uuid4()), "entry_type": "clipboard", "kind": "text",
            "encrypted_content": "eA==", "created_at": now, "updated_at": now}


async def test_an_account_moves_once_and_old_apps_cannot_write_to_it(client):
    alice = await _person(client)
    old = _v2()
    read = (await _push(client, alice, old)).json()["accepted"][0]["server_ts"]
    edit = {**old, "updated_at": old["updated_at"] + 1}
    assert (await _push(client, alice, edit)).json()["accepted"]
    sealed = alice.item(uuid.UUID(old["client_id"]))
    assert await _refused(client, alice, {**sealed, "base_ts": read}) == "newer_version", "made from an older copy"
    assert (await _push(client, alice, sealed)).json()["accepted"], "re-sealed in place"
    assert await _refused(client, alice, _v2(old["client_id"])) == "newer_format"
    assert (await _push(client, alice, _v2())).json()["accepted"], "not marked yet"
    marker = _b64(bytes([3, 11]) + alice.id.bytes + alice.code + _n(1, 8) + os.urandom(32))
    assert (await client.put(f"{P}/account/keys/marker", json={"marker": marker}, headers=alice.headers)).status_code == 204
    assert await _refused(client, alice, _v2()) == "newer_format"


async def test_the_switches(client, monkeypatch):
    alice = await _person(client)
    monkeypatch.setitem(operating_settings._stored, "v3_enabled", False)
    r = await _push(client, alice, alice.item())
    assert (r.status_code, r.json()["detail"]) == (403, "v3_disabled")
    assert (await client.get(f"{P}/account/keys", headers=alice.headers)).status_code == 403
    monkeypatch.setitem(operating_settings._stored, "accept_v2_writes", False)
    assert await _refused(client, alice, _v2()) == "newer_format"
    monkeypatch.setitem(operating_settings._stored, "min_app_version", "0.10.0")
    codes = [
        (await client.get(f"{P}/sync/pull", headers={**alice.headers, **extra})).status_code
        for extra in ({}, {"X-App-Version": "0.9.9"}, {"X-App-Version": "0.10.0-beta.2"}, {"X-App-Version": "1.0.0"})
    ]
    assert codes == [426, 426, 200, 200]


async def test_a_reset_account_starts_again(client, db):
    alice, owner = [await _person(client) for _ in range(2)]
    sid = await _group(client, db, owner, alice)
    await keys.forget_account(db, alice.id)
    await db.commit()
    member = await db.scalar(
        select(GroupMembership).where(GroupMembership.group_id == sid, GroupMembership.user_id == alice.id)
    )
    assert (member.ring_wrap, member.ring_key_number) == (None, 0)
    alice.key = Ed25519PrivateKey.generate()
    r = await client.put(f"{P}/account/keys/bundle", json={"bundle": alice.bundle}, headers=alice.headers)
    assert r.status_code == 204
