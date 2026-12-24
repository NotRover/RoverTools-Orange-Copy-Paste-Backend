"""Groups, short invite codes, addressed invites, rekey-on-remove, shared blobs."""

import asyncio
import json
import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient

from src.blobs.s3 import ObjectHead
from tests.conftest import make_token


def cid(label: str) -> str:
    """A readable test label as the canonical UUID the server requires."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, label))


async def make_user(client: AsyncClient, email: str | None = None) -> dict:
    """Bootstrap a fresh Supabase-style user + device; returns auth headers."""
    user_id = str(uuid.uuid4())
    token = make_token(user_id, email)
    base = {"Authorization": f"Bearer {token}"}

    boot = await client.post("/api/v1/auth/bootstrap", json={"display_name": email or "User"}, headers=base)
    assert boot.status_code == 200, boot.text

    dev = await client.post(
        "/api/v1/auth/devices", json={"device_name": "Test", "platform": "windows"}, headers=base
    )
    assert dev.status_code == 201, dev.text

    return {
        "Authorization": f"Bearer {token}",
        "X-Device-Id": dev.json()["device_id"],
        "_user_id": user_id,
    }


def clean(headers: dict) -> dict:
    return {k: v for k, v in headers.items() if not k.startswith("_")}


async def create_group(client: AsyncClient, headers: dict, name: str = "Test group", **kwargs) -> dict:
    resp = await client.post("/api/v1/groups", json={"name": name, **kwargs}, headers=clean(headers))
    assert resp.status_code == 201, resp.text
    return resp.json()


async def join(
    client: AsyncClient, joiner: dict, group: dict, approver: dict, wrapped: str | None = None
) -> None:
    """Get `joiner` into `group`: ask by code, then have `approver` let them in.

    A code raises a request rather than granting membership, so every test that
    just needs a second member goes through both halves. `wrapped` is the Group
    Key the approval hands over; None is the honest default for tests that never
    look at keys.
    """
    asked = await client.post(
        "/api/v1/groups/join", json={"invite_code": group["invite_code"]}, headers=clean(joiner)
    )
    assert asked.status_code == 200, asked.text
    assert asked.json()["status"] == "pending", asked.text

    pending = await client.get(
        f"/api/v1/groups/{group['group_id']}/join-requests", headers=clean(approver)
    )
    assert pending.status_code == 200, pending.text
    row = next(r for r in pending.json() if r["user_id"] == joiner["_user_id"])

    ok = await client.post(
        f"/api/v1/groups/{group['group_id']}/join-requests/{row['id']}/approve",
        json={"wrapped_group_keys": wrapped},
        headers=clean(approver),
    )
    assert ok.status_code == 204, ok.text


async def distribute(client: AsyncClient, owner: dict, group_id: str, keyrings: dict[str, str]) -> None:
    resp = await client.post(
        f"/api/v1/groups/{group_id}/keys",
        json={
            "wrapped_keyrings": [
                {"user_id": uid, "wrapped_group_keys": blob} for uid, blob in keyrings.items()
            ]
        },
        headers=clean(owner),
    )
    assert resp.status_code == 204, resp.text


# ── Short invite codes ─────────────────────────────────────────────────


async def _next_event(pubsub, timeout: float = 1.0) -> dict:
    """The next published event on a subscription, decoded.

    Reads until a real message arrives. With `ignore_subscribe_messages`, the
    subscribe confirmation still consumes a read and comes back as None, so a
    single read can report "nothing" while the event is next in line.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while (remaining := deadline - asyncio.get_running_loop().time()) > 0:
        msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=remaining)
        if msg is not None:
            return json.loads(msg["data"])
    raise AssertionError("nothing was published")


@pytest.mark.asyncio
async def test_creating_a_group_announces_it_to_the_creators_own_channel(client: AsyncClient, fake_redis):
    """The owner has to be told about their own group, or they never hear it.

    A socket resolves its channel set once, at connect, and re-resolves only
    when the client is told membership changed. Every other membership event is
    published to the group channel *and* to the affected user's own channel,
    for exactly the reason that bites here: you cannot reach someone on a
    channel they are not on yet. Creation was the one path that published
    nothing at all, so an owner who created a group without restarting the app
    sat off their own group channel indefinitely - the entries other members
    shared, their comments, their presence and the "someone joined" event were
    all published to a channel with the owner missing from it.

    This asserts the announcement. That the client answers it with
    `resubscribe`, and that the server then re-resolves, is socket behaviour and
    is only exercised in the running app.
    """
    owner = await make_user(client)
    pubsub = fake_redis.pubsub()
    await pubsub.subscribe(f"user:{owner['_user_id']}")
    try:
        created = await create_group(client, owner)
        event = await _next_event(pubsub)
    finally:
        await pubsub.aclose()

    assert event["event"] == "group:membership_changed"
    assert event["payload"] == {
        "group_id": created["group_id"],
        "action": "joined",
        "user_id": owner["_user_id"],
    }


@pytest.mark.asyncio
async def test_invite_code_is_short_format(client: AsyncClient):
    owner = await make_user(client)
    created = await create_group(client, owner)
    code = created["invite_code"]
    assert len(code) == 8
    assert code.isalnum()
    assert code == code.upper()


@pytest.mark.asyncio
async def test_join_normalizes_code_case_and_dashes(client: AsyncClient):
    owner = await make_user(client)
    created = await create_group(client, owner)
    code = created["invite_code"]
    sloppy = f"{code[:4]}-{code[4:]}".lower()

    joiner = await make_user(client)
    resp = await client.post("/api/v1/groups/join", json={"invite_code": sloppy}, headers=clean(joiner))
    assert resp.status_code == 200, resp.text
    # A code no longer returns a group, because it no longer grants one - only
    # the name of the group now being knocked on.
    assert resp.json() == {"status": "pending", "group_name": "Test group"}


# ── Addressed invites ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_invite_accept_flow(client: AsyncClient):
    owner = await make_user(client, "owner@example.com")
    invitee = await make_user(client, "invitee@example.com")
    created = await create_group(client, owner)

    sent = await client.post(
        f"/api/v1/groups/{created['group_id']}/invites",
        json={"email": "Invitee@Example.com"},
        headers=clean(owner),
    )
    assert sent.status_code == 201, sent.text
    invite = sent.json()
    assert invite["status"] == "pending"
    assert invite["invitee_email"] == "invitee@example.com"

    box = await client.get("/api/v1/invites", headers=clean(invitee))
    assert box.status_code == 200
    received = box.json()["received"]
    assert len(received) == 1
    assert received[0]["id"] == invite["id"]
    assert received[0]["group_name"] == "Test group"

    accepted = await client.post(f"/api/v1/invites/{invite['id']}/accept", headers=clean(invitee))
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["group_id"] == created["group_id"]

    group = await client.get(f"/api/v1/groups/{created['group_id']}", headers=clean(invitee))
    assert group.status_code == 200
    member_ids = {m["user_id"] for m in group.json()["members"]}
    assert invitee["_user_id"] in member_ids

    outbox = await client.get("/api/v1/invites", headers=clean(owner))
    assert outbox.json()["sent"][0]["status"] == "accepted"


@pytest.mark.asyncio
async def test_invite_decline_and_revoke(client: AsyncClient):
    owner = await make_user(client, "owner2@example.com")
    invitee = await make_user(client, "invitee2@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    first = await client.post(
        f"/api/v1/groups/{sid}/invites", json={"email": "invitee2@example.com"}, headers=clean(owner)
    )
    invite_id = first.json()["id"]

    declined = await client.post(f"/api/v1/invites/{invite_id}/decline", headers=clean(invitee))
    assert declined.status_code == 204

    again = await client.post(f"/api/v1/invites/{invite_id}/accept", headers=clean(invitee))
    assert again.status_code == 409

    second = await client.post(
        f"/api/v1/groups/{sid}/invites", json={"email": "invitee2@example.com"}, headers=clean(owner)
    )
    second_id = second.json()["id"]
    assert second_id != invite_id

    revoked = await client.delete(f"/api/v1/invites/{second_id}", headers=clean(owner))
    assert revoked.status_code == 204

    box = await client.get("/api/v1/invites", headers=clean(invitee))
    assert box.json()["received"] == []


@pytest.mark.asyncio
async def test_invite_to_existing_member_conflicts(client: AsyncClient):
    owner = await make_user(client, "owner3@example.com")
    member = await make_user(client, "member3@example.com")
    created = await create_group(client, owner)

    await join(client, member, created, owner)
    resp = await client.post(
        f"/api/v1/groups/{created['group_id']}/invites",
        json={"email": "member3@example.com"},
        headers=clean(owner),
    )
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_an_invite_does_not_say_whether_an_address_has_an_account(client: AsyncClient, fake_redis):
    """A 404 for an unknown address made this route a lookup of who is signed
    up. Both answers now have the same status and the same fields; only the
    event and the email, which the inviter never sees, depend on it."""
    owner = await make_user(client, "owner-noacct@example.com")
    await make_user(client, "someone-here@example.com")
    created = await create_group(client, owner)

    sent = []
    with patch("src.groups.invites.email.send_sharing_invite") as mail:
        for address in ("nobody-here@example.com", "someone-here@example.com"):
            resp = await client.post(
                f"/api/v1/groups/{created['group_id']}/invites",
                json={"email": address},
                headers=clean(owner),
            )
            assert resp.status_code == 201, resp.text
            sent.append(resp.json())
    assert set(sent[0]) == set(sent[1])
    assert sent[0]["status"] == sent[1]["status"] == "pending"
    # Only the registered address is mailed.
    assert [c.args[0] for c in mail.call_args_list] == ["someone-here@example.com"]


@pytest.mark.asyncio
async def test_re_inviting_within_ten_minutes_sends_no_second_email(client: AsyncClient):
    owner = await make_user(client, "owner-resend@example.com")
    await make_user(client, "resend-target@example.com")
    created = await create_group(client, owner)

    with patch("src.groups.invites.email.send_sharing_invite") as mail:
        for _ in range(3):
            resp = await client.post(
                f"/api/v1/groups/{created['group_id']}/invites",
                json={"email": "resend-target@example.com"},
                headers=clean(owner),
            )
            assert resp.status_code == 201, resp.text
    assert mail.call_count == 1


@pytest.mark.asyncio
async def test_invite_only_owner_can_send(client: AsyncClient):
    owner = await make_user(client, "owner4@example.com")
    member = await make_user(client, "member4@example.com")
    created = await create_group(client, owner)
    await join(client, member, created, owner)

    resp = await client.post(
        f"/api/v1/groups/{created['group_id']}/invites",
        json={"email": "someone@example.com"},
        headers=clean(member),
    )
    assert resp.status_code == 403


# ── Keyring distribution and recovery ──────────────────────────────────


@pytest.mark.asyncio
async def test_keyring_distribution_and_restart_recovery(client: AsyncClient):
    owner = await make_user(client, "key-owner@example.com")
    member = await make_user(client, "key-member@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    await join(client, member, created, owner)

    # Fresh member has no keyring yet; the owner's client sees that and wraps.
    listing = await client.get("/api/v1/groups", headers=clean(member))
    assert listing.status_code == 200
    group = listing.json()[0]
    assert group["my_wrapped_group_keys"] is None
    me = next(m for m in group["members"] if m["user_id"] == member["_user_id"])
    assert me["has_group_key"] is False

    await distribute(client, owner, sid, {member["_user_id"]: '["wrapped-k1"]'})

    # The wrapped keyring comes back on listing — the restart recovery path.
    listing = await client.get("/api/v1/groups", headers=clean(member))
    group = listing.json()[0]
    assert group["my_wrapped_group_keys"] == '["wrapped-k1"]'
    me = next(m for m in group["members"] if m["user_id"] == member["_user_id"])
    assert me["has_group_key"] is True


@pytest.mark.asyncio
async def test_a_member_may_fill_a_missing_wrap_but_never_overwrite_one(client: AsyncClient, fake_redis):
    """Relaying the ring to somebody who has none is what any member is for.
    Replacing a wrap somebody already holds - the owner's above all, their only
    copy across a restart - is how a member would swap in a key that is not
    this group's, so a non-owner's write onto such a row is dropped, and
    nothing is announced for it."""
    owner = await make_user(client, "dist-owner@example.com")
    member = await make_user(client, "dist-member@example.com")
    newcomer = await make_user(client, "dist-new@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    await join(client, member, created, owner)
    await join(client, newcomer, created, owner)
    await distribute(client, owner, sid, {owner["_user_id"]: '["own"]', member["_user_id"]: '["m"]'})

    pubsub = fake_redis.pubsub()
    await pubsub.subscribe(f"user:{owner['_user_id']}", f"user:{newcomer['_user_id']}")
    await pubsub.get_message(timeout=0.2)
    await pubsub.get_message(timeout=0.2)
    try:
        await distribute(
            client,
            member,
            sid,
            {
                owner["_user_id"]: '["attacker-keyring"]',
                member["_user_id"]: '["attacker-keyring"]',
                newcomer["_user_id"]: '["relayed"]',
            },
        )
        rekeyed = []
        while (msg := await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.2)) is not None:
            rekeyed.append(msg["channel"])
    finally:
        await pubsub.aclose()
    assert rekeyed == [f"user:{newcomer['_user_id']}"]

    def ring(who: dict) -> str | None:
        return next(
            sp["my_wrapped_group_keys"] for sp in listings[who["_user_id"]] if sp["id"] == sid
        )

    listings = {
        u["_user_id"]: (await client.get("/api/v1/groups", headers=clean(u))).json()
        for u in (owner, member, newcomer)
    }
    assert ring(owner) == '["own"]'
    assert ring(member) == '["m"]'
    assert ring(newcomer) == '["relayed"]'


@pytest.mark.asyncio
async def test_a_keyring_has_a_size_cap(client: AsyncClient):
    owner = await make_user(client, "dist-cap@example.com")
    created = await create_group(client, owner)
    resp = await client.post(
        f"/api/v1/groups/{created['group_id']}/keys",
        json={"wrapped_keyrings": [{"user_id": owner["_user_id"], "wrapped_group_keys": "x" * 16385}]},
        headers=clean(owner),
    )
    assert resp.status_code == 422


# ── Rekey on removal ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_departure_leaves_the_others_their_key_until_the_owner_replaces_it(client: AsyncClient):
    owner = await make_user(client, "rm-owner@example.com")
    stays = await make_user(client, "rm-stays@example.com")
    late = await make_user(client, "rm-late@example.com")
    leaves = await make_user(client, "rm-leaves@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    for u in (stays, late, leaves):
        await join(client, u, created, owner)

    async def send(who: dict, fingerprint: str, **rings: dict) -> None:
        keyrings = [{"user_id": u["_user_id"], "wrapped_group_keys": r} for u, r in rings.values()]
        r = await client.post(
            f"/api/v1/groups/{sid}/keys", headers=clean(who),
            json={"wrapped_keyrings": keyrings, "key_fingerprint": fingerprint},
        )
        assert r.status_code == 204

    async def ring(who: dict) -> str | None:
        return (await client.get(f"/api/v1/groups/{sid}", headers=clean(who))).json()["my_wrapped_group_keys"]

    await send(owner, "one", a=(owner, "[k1-owner]"), b=(stays, "[k1-stays]"), c=(leaves, "[k1-leaves]"))
    r = await client.delete(f"/api/v1/groups/{sid}/members/{leaves['_user_id']}", headers=clean(leaves))
    assert r.status_code == 204

    # The owner is away. A member who restarts still gets the key, and can pass it on.
    assert await ring(stays) == "[k1-stays]"
    await send(stays, "one", a=(late, "[k1-late]"))
    assert await ring(late) == "[k1-late]"

    # A request the owner's app made before it heard of the departure settles nothing.
    await send(owner, "one", a=(late, "[k1-late]"))
    group = (await client.get(f"/api/v1/groups/{sid}", headers=clean(owner))).json()
    assert group["rekey_requested_at"] is not None

    # The new key. Whoever it was not wrapped for is waiting again, not left with the old one.
    await send(owner, "two", a=(owner, "[k2-owner]"), b=(stays, "[k2-stays]"))
    group = (await client.get(f"/api/v1/groups/{sid}", headers=clean(owner))).json()
    assert group["rekey_requested_at"] is None
    assert (await ring(stays), await ring(late)) == ("[k2-stays]", None)
    await send(stays, "one", a=(late, "[k1-again]"))
    assert await ring(late) is None, "the old key is no longer passed on"
    await send(stays, "two", a=(late, "[k2-late]"))
    assert await ring(late) == "[k2-late]"


@pytest.mark.asyncio
async def test_member_can_leave_but_owner_cannot(client: AsyncClient):
    owner = await make_user(client, "lv-owner@example.com")
    member = await make_user(client, "lv-member@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    await join(client, member, created, owner)

    left = await client.delete(f"/api/v1/groups/{sid}/members/{member['_user_id']}", headers=clean(member))
    assert left.status_code == 204

    denied = await client.delete(f"/api/v1/groups/{sid}/members/{owner['_user_id']}", headers=clean(owner))
    assert denied.status_code == 400


# ── History policy ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_share_history_off_hides_earlier_entries_from_new_members(client: AsyncClient):
    """The pull group-arm must respect the per-membership history floor."""
    owner = await make_user(client, "hist-owner@example.com")
    created = await create_group(client, owner, share_history=False)
    sid = created["group_id"]

    early = await client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {
                    "client_id": cid("before-join"),
                    "entry_type": "clipboard",
                    "kind": "text",
                    "encrypted_content": "ciphertext",
                    "created_at": 1,
                    "updated_at": 1,
                    "group_ids": [sid],
                    "wrapped_keys": '{"personal": "w", "%s": "w"}' % sid,
                }
            ]
        },
        headers=clean(owner),
    )
    assert early.status_code == 200, early.text

    member = await make_user(client, "hist-member@example.com")
    await join(client, member, created, owner)

    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(member))
    assert pulled.status_code == 200
    assert all(e["client_id"] != cid("before-join") for e in pulled.json()["entries"])

    late = await client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {
                    "client_id": cid("after-join"),
                    "entry_type": "clipboard",
                    "kind": "text",
                    "encrypted_content": "ciphertext",
                    "created_at": 2,
                    "updated_at": 2,
                    "group_ids": [sid],
                    "wrapped_keys": '{"personal": "w", "%s": "w"}' % sid,
                }
            ]
        },
        headers=clean(owner),
    )
    assert late.status_code == 200

    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(member))
    ids = {e["client_id"] for e in pulled.json()["entries"]}
    assert cid("after-join") in ids
    assert cid("before-join") not in ids


@pytest.mark.asyncio
async def test_share_history_on_serves_full_history_to_new_members(client: AsyncClient):
    owner = await make_user(client, "hist2-owner@example.com")
    created = await create_group(client, owner, share_history=True)
    sid = created["group_id"]

    await client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {
                    "client_id": cid("old-entry"),
                    "entry_type": "clipboard",
                    "kind": "text",
                    "encrypted_content": "ciphertext",
                    "created_at": 1,
                    "updated_at": 1,
                    "group_ids": [sid],
                    "wrapped_keys": '{"personal": "w", "%s": "w"}' % sid,
                }
            ]
        },
        headers=clean(owner),
    )

    member = await make_user(client, "hist2-member@example.com")
    await join(client, member, created, owner)

    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(member))
    ids = {e["client_id"] for e in pulled.json()["entries"]}
    assert cid("old-entry") in ids


@pytest.mark.asyncio
async def test_opening_share_history_reaches_members_who_already_joined(client: AsyncClient):
    """Flipping the policy on must drop the floor for existing members, not just
    for whoever joins next - they are the ones who were stuck."""
    owner = await make_user(client, "hist3-owner@example.com")
    created = await create_group(client, owner, share_history=False)
    sid = created["group_id"]

    await client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {
                    "client_id": cid("walled-off"),
                    "entry_type": "clipboard",
                    "kind": "text",
                    "encrypted_content": "ciphertext",
                    "created_at": 1,
                    "updated_at": 1,
                    "group_ids": [sid],
                    "wrapped_keys": '{"personal": "w", "%s": "w"}' % sid,
                }
            ]
        },
        headers=clean(owner),
    )

    member = await make_user(client, "hist3-member@example.com")
    await join(client, member, created, owner)

    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(member))
    assert all(e["client_id"] != cid("walled-off") for e in pulled.json()["entries"])

    patched = await client.patch(
        f"/api/v1/groups/{sid}", json={"share_history": True}, headers=clean(owner)
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["share_history"] is True

    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(member))
    assert cid("walled-off") in {e["client_id"] for e in pulled.json()["entries"]}


@pytest.mark.asyncio
async def test_only_owner_can_change_share_history(client: AsyncClient):
    owner = await make_user(client, "hist4-owner@example.com")
    created = await create_group(client, owner, share_history=False)
    sid = created["group_id"]

    member = await make_user(client, "hist4-member@example.com")
    await join(client, member, created, owner)

    resp = await client.patch(
        f"/api/v1/groups/{sid}", json={"share_history": True}, headers=clean(member)
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_closing_share_history_keeps_existing_members_access(client: AsyncClient):
    """Turning it off is a policy for the next joiner. It must not retroactively
    wall off someone who could already read the history."""
    owner = await make_user(client, "hist5-owner@example.com")
    created = await create_group(client, owner, share_history=True)
    sid = created["group_id"]

    await client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {
                    "client_id": cid("still-visible"),
                    "entry_type": "clipboard",
                    "kind": "text",
                    "encrypted_content": "ciphertext",
                    "created_at": 1,
                    "updated_at": 1,
                    "group_ids": [sid],
                    "wrapped_keys": '{"personal": "w", "%s": "w"}' % sid,
                }
            ]
        },
        headers=clean(owner),
    )

    member = await make_user(client, "hist5-member@example.com")
    await join(client, member, created, owner)

    resp = await client.patch(
        f"/api/v1/groups/{sid}", json={"share_history": False}, headers=clean(owner)
    )
    assert resp.status_code == 200, resp.text

    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(member))
    assert cid("still-visible") in {e["client_id"] for e in pulled.json()["entries"]}


# ── Multi-group fan-out ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_entry_in_two_groups_reaches_both_memberships(client: AsyncClient):
    """One entry, two group_ids, one wrapped_keys map — members of either
    group pull it; an outsider does not."""
    owner = await make_user(client, "fan-owner@example.com")
    a = await create_group(client, owner, name="Group A")
    b = await create_group(client, owner, name="Group B")

    member_a = await make_user(client, "fan-a@example.com")
    member_b = await make_user(client, "fan-b@example.com")
    outsider = await make_user(client, "fan-out@example.com")
    await join(client, member_a, a, owner)
    await join(client, member_b, b, owner)

    push = await client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {
                    "client_id": cid("fan-1"),
                    "entry_type": "clipboard",
                    "kind": "text",
                    "encrypted_content": "ciphertext",
                    "created_at": 1,
                    "updated_at": 1,
                    "group_ids": [a["group_id"], b["group_id"]],
                    "wrapped_keys": '{"personal": "w", "%s": "wa", "%s": "wb"}'
                    % (a["group_id"], b["group_id"]),
                }
            ]
        },
        headers=clean(owner),
    )
    assert push.status_code == 200, push.text

    for u in (member_a, member_b):
        pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(u))
        ids = {e["client_id"] for e in pulled.json()["entries"]}
        assert cid("fan-1") in ids, f"member of a shared group did not receive the entry: {u['_user_id']}"

    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(outsider))
    assert all(e["client_id"] != cid("fan-1") for e in pulled.json()["entries"])

    # A member sees the groups they are in and those wraps only: not the other
    # group the entry went to, and not the author's personal wrap.
    entry = next(
        e
        for e in (await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(member_a))).json()["entries"]
        if e["client_id"] == cid("fan-1")
    )
    assert entry["group_ids"] == [a["group_id"]]
    assert json.loads(entry["wrapped_keys"]) == {a["group_id"]: "wa"}

    # The author still sees the whole row.
    own = next(
        e
        for e in (await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(owner))).json()["entries"]
        if e["client_id"] == cid("fan-1")
    )
    assert set(own["group_ids"]) == {a["group_id"], b["group_id"]}
    assert set(json.loads(own["wrapped_keys"])) == {"personal", a["group_id"], b["group_id"]}


# ── Shared blob access ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_group_member_can_download_shared_blob(client: AsyncClient):
    owner = await make_user(client, "blob-owner@example.com")
    member = await make_user(client, "blob-member@example.com")
    outsider = await make_user(client, "blob-outsider@example.com")

    created = await create_group(client, owner)
    sid = created["group_id"]
    await join(client, member, created, owner)

    up = await client.post(
        "/api/v1/blobs/request-upload",
        json={"mime_type": "image/png", "size_bytes": 1024, "checksum": "ab" * 32},
        headers=clean(owner),
    )
    assert up.status_code == 200, up.text
    blob_key = up.json()["blob_key"]
    with patch("src.blobs.s3.head_object", return_value=ObjectHead(size_bytes=1024, checksum_sha256=None)):
        confirm = await client.post(
            "/api/v1/blobs/confirm-upload", json={"blob_key": blob_key}, headers=clean(owner)
        )
    assert confirm.status_code == 204

    push = await client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {
                    "client_id": cid("img-1"),
                    "entry_type": "clipboard",
                    "kind": "image",
                    "encrypted_content": "ciphertext",
                    "created_at": 1,
                    "updated_at": 1,
                    "blob_key": blob_key,
                    "blob_size": 1024,
                    "group_ids": [sid],
                    "wrapped_keys": '{"personal": "w", "%s": "w"}' % sid,
                }
            ]
        },
        headers=clean(owner),
    )
    assert push.status_code == 200, push.text

    mine = await client.get(f"/api/v1/blobs/{blob_key}/download-url", headers=clean(owner))
    assert mine.status_code == 200

    shared = await client.get(f"/api/v1/blobs/{blob_key}/download-url", headers=clean(member))
    assert shared.status_code == 200, shared.text

    denied = await client.get(f"/api/v1/blobs/{blob_key}/download-url", headers=clean(outsider))
    assert denied.status_code == 404


# ── Removing an entry from a group ─────────────────────────────────────


async def _push_into_group(client: AsyncClient, headers: dict, sid: str, client_id: str) -> None:
    resp = await client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {
                    "client_id": client_id,
                    "entry_type": "clipboard",
                    "kind": "text",
                    "encrypted_content": "ciphertext",
                    "created_at": 1,
                    "updated_at": 1,
                    "group_ids": [sid],
                    "wrapped_keys": '{"personal": "w", "%s": "w"}' % sid,
                }
            ]
        },
        headers=clean(headers),
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_member_can_remove_their_own_entry_from_a_group(client: AsyncClient):
    """Unsharing. The member who posted it takes it back out; their personal
    copy survives, the group stops carrying it."""
    owner = await make_user(client, "rm1-owner@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    member = await make_user(client, "rm1-member@example.com")
    await join(client, member, created, owner)
    await _push_into_group(client, member, sid, cid("mine"))

    resp = await client.delete(
        f"/api/v1/groups/{sid}/entries/{cid('mine')}?entry_type=clipboard", headers=clean(member)
    )
    assert resp.status_code == 204, resp.text

    # Gone from the group for everyone else...
    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(owner))
    assert all(e["client_id"] != cid("mine") for e in pulled.json()["entries"])

    # ...but still the author's own row.
    own = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(member))
    mine = [e for e in own.json()["entries"] if e["client_id"] == cid("mine")]
    assert len(mine) == 1
    assert mine[0]["group_ids"] == []


@pytest.mark.asyncio
async def test_member_cannot_remove_someone_elses_entry(client: AsyncClient):
    """Only the group owner moderates. A member has no say over what another
    member shared."""
    owner = await make_user(client, "rm2-owner@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    author = await make_user(client, "rm2-author@example.com")
    other = await make_user(client, "rm2-other@example.com")
    for who in (author, other):
        await join(client, who, created, owner)
    await _push_into_group(client, author, sid, cid("theirs"))

    resp = await client.delete(
        f"/api/v1/groups/{sid}/entries/{cid('theirs')}?entry_type=clipboard", headers=clean(other)
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_owner_can_remove_a_members_entry(client: AsyncClient):
    """Moderation still works: the owner takes down anything in their group."""
    owner = await make_user(client, "rm3-owner@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    member = await make_user(client, "rm3-member@example.com")
    await join(client, member, created, owner)
    await _push_into_group(client, member, sid, cid("posted"))

    resp = await client.delete(
        f"/api/v1/groups/{sid}/entries/{cid('posted')}?entry_type=clipboard", headers=clean(owner)
    )
    assert resp.status_code == 204, resp.text


# ── Authorship: one entry, one author ──────────────────────────────────────────
#
# Rows are keyed `(user_id, client_id, entry_type)`, so a member pushing an entry
# they did not write cannot overwrite the author's row - it inserts a second one
# carrying the same `client_id`, and both fan out. Clients collapse the two onto
# one item, so the practical result was the author's text and name being replaced
# by whoever pushed last (client bug #8). The client refuses to make such a push
# and refuses to merge one; this is the half that holds when the client does not.


async def _push_raw(client: AsyncClient, headers: dict, sid: str | None, client_id: str) -> dict:
    entry = {
        "client_id": client_id,
        "entry_type": "clipboard",
        "kind": "text",
        "encrypted_content": "ciphertext",
        "created_at": 1,
        "updated_at": 2,
        "group_ids": [sid] if sid else [],
    }
    resp = await client.post("/api/v1/sync/push", json={"entries": [entry]}, headers=clean(headers))
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_a_member_cannot_plant_a_rival_copy_of_someone_elses_entry(client: AsyncClient):
    owner = await make_user(client, "auth1-owner@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    author = await make_user(client, "auth1-author@example.com")
    impostor = await make_user(client, "auth1-impostor@example.com")
    for who in (author, impostor):
        await join(client, who, created, owner)
    await _push_into_group(client, author, sid, cid("shared-note"))

    body = await _push_raw(client, impostor, sid, cid("shared-note"))
    assert body["accepted"] == []
    assert [c["reason"] for c in body["conflicts"]] == ["not_your_entry"]

    # And nothing reached the group: the owner still pulls exactly one row for
    # that client_id, the author's.
    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(owner))
    rows = [e for e in pulled.json()["entries"] if e["client_id"] == cid("shared-note")]
    assert len(rows) == 1
    assert rows[0]["user_id"] == author["_user_id"]


@pytest.mark.asyncio
async def test_the_author_can_still_update_their_own_entry(client: AsyncClient):
    """The guard must not cost the author their own edits."""
    owner = await make_user(client, "auth2-owner@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    author = await make_user(client, "auth2-author@example.com")
    await join(client, author, created, owner)
    await _push_into_group(client, author, sid, cid("mine-to-edit"))

    body = await _push_raw(client, author, sid, cid("mine-to-edit"))
    assert body["conflicts"] == []
    assert len(body["accepted"]) == 1


@pytest.mark.asyncio
async def test_the_same_client_id_outside_a_shared_group_is_left_alone(client: AsyncClient):
    """One person, two accounts, the same local history: their entries collide by
    construction and neither impersonates anyone. Only a collision *inside a
    shared group* is refused."""
    first = await make_user(client, "auth3-first@example.com")
    second = await make_user(client, "auth3-second@example.com")

    assert len((await _push_raw(client, first, None, cid("same-id")))["accepted"]) == 1
    body = await _push_raw(client, second, None, cid("same-id"))
    assert body["conflicts"] == []
    assert len(body["accepted"]) == 1


@pytest.mark.asyncio
async def test_a_collision_in_a_group_the_pusher_is_not_sharing_into_is_left_alone(
    client: AsyncClient,
):
    """The refusal keys on the groups the push actually targets, not on the
    client_id alone - a personal entry cannot impersonate anything."""
    owner = await make_user(client, "auth4-owner@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    author = await make_user(client, "auth4-author@example.com")
    await join(client, author, created, owner)
    await _push_into_group(client, author, sid, cid("collides"))

    outsider = await make_user(client, "auth4-outsider@example.com")
    body = await _push_raw(client, outsider, None, cid("collides"))
    assert body["conflicts"] == []
    assert len(body["accepted"]) == 1


# ── Join approval ──────────────────────────────────────────────────────


async def _ask(client: AsyncClient, who: dict, group: dict):
    return await client.post(
        "/api/v1/groups/join", json={"invite_code": group["invite_code"]}, headers=clean(who)
    )


async def _groups(client: AsyncClient, who: dict) -> list[dict]:
    resp = await client.get("/api/v1/groups", headers=clean(who))
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_a_code_raises_a_request_and_not_a_membership(client: AsyncClient):
    """The whole point: holding the code is no longer enough to be in the group."""
    owner = await make_user(client, "ja1-owner@example.com")
    stranger = await make_user(client, "ja1-stranger@example.com")
    created = await create_group(client, owner)

    asked = await _ask(client, stranger, created)
    assert asked.status_code == 200, asked.text
    assert asked.json()["status"] == "pending"

    # Not a member: the group is not in their list, and reading it is refused.
    assert await _groups(client, stranger) == []
    denied = await client.get(f"/api/v1/groups/{created['group_id']}", headers=clean(stranger))
    assert denied.status_code == 403, denied.text

    # The owner sees exactly one person waiting.
    mine = await _groups(client, owner)
    assert len(mine[0]["members"]) == 1
    assert mine[0]["pending_join_requests"] == 1
    assert mine[0]["i_can_approve"] is True


@pytest.mark.asyncio
async def test_approval_hands_over_the_group_key_in_the_same_call(client: AsyncClient):
    """The reason this is not slower than what it replaces: the approver is
    holding the ring at that moment, so the membership starts with a key."""
    owner = await make_user(client, "ja2-owner@example.com")
    joiner = await make_user(client, "ja2-joiner@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    await _ask(client, joiner, created)
    rows = (await client.get(f"/api/v1/groups/{sid}/join-requests", headers=clean(owner))).json()
    assert [r["user_id"] for r in rows] == [joiner["_user_id"]]

    ok = await client.post(
        f"/api/v1/groups/{sid}/join-requests/{rows[0]['id']}/approve",
        json={"wrapped_group_keys": "[ring-for-joiner]"},
        headers=clean(owner),
    )
    assert ok.status_code == 204, ok.text

    theirs = (await _groups(client, joiner))[0]
    assert theirs["my_wrapped_group_keys"] == "[ring-for-joiner]"
    assert theirs["my_wrapped_by"] == owner["_user_id"]
    # Nothing left waiting, and no second knock possible.
    assert (await _groups(client, owner))[0]["pending_join_requests"] == 0


@pytest.mark.asyncio
async def test_members_cannot_approve_until_the_owner_says_so(client: AsyncClient):
    owner = await make_user(client, "ja3-owner@example.com")
    member = await make_user(client, "ja3-member@example.com")
    stranger = await make_user(client, "ja3-stranger@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    await join(client, member, created, owner)
    await _ask(client, stranger, created)

    # Owner-only by default, so a member sees neither the list nor the count.
    refused = await client.get(f"/api/v1/groups/{sid}/join-requests", headers=clean(member))
    assert refused.status_code == 403, refused.text
    theirs = next(sp for sp in await _groups(client, member) if sp["id"] == sid)
    assert theirs["i_can_approve"] is False
    assert theirs["pending_join_requests"] == 0

    opened = await client.patch(
        f"/api/v1/groups/{sid}", json={"members_can_approve": True}, headers=clean(owner)
    )
    assert opened.status_code == 200, opened.text
    assert opened.json()["members_can_approve"] is True
    # The history policy was not restated and must not have moved.
    assert opened.json()["share_history"] is True

    rows = (await client.get(f"/api/v1/groups/{sid}/join-requests", headers=clean(member))).json()
    ok = await client.post(
        f"/api/v1/groups/{sid}/join-requests/{rows[0]['id']}/approve",
        json={"wrapped_group_keys": "[ring-from-a-member]"},
        headers=clean(member),
    )
    assert ok.status_code == 204, ok.text
    # Wrapped by whoever actually approved, which is what the recipient needs to
    # know to compute the right shared secret.
    assert (await _groups(client, stranger))[0]["my_wrapped_by"] == member["_user_id"]


@pytest.mark.asyncio
async def test_only_the_owner_chooses_who_approves(client: AsyncClient):
    owner = await make_user(client, "ja4-owner@example.com")
    member = await make_user(client, "ja4-member@example.com")
    created = await create_group(client, owner)
    await join(client, member, created, owner)

    resp = await client.patch(
        f"/api/v1/groups/{created['group_id']}",
        json={"members_can_approve": True},
        headers=clean(member),
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_a_declined_request_keeps_the_code_spent(client: AsyncClient):
    """The declined row is deliberately kept: deleting it would let the same
    person knock again every time they re-paste a code they still hold."""
    owner = await make_user(client, "ja5-owner@example.com")
    stranger = await make_user(client, "ja5-stranger@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    await _ask(client, stranger, created)
    rows = (await client.get(f"/api/v1/groups/{sid}/join-requests", headers=clean(owner))).json()
    no = await client.post(
        f"/api/v1/groups/{sid}/join-requests/{rows[0]['id']}/decline", headers=clean(owner)
    )
    assert no.status_code == 204, no.text

    again = await _ask(client, stranger, created)
    assert again.status_code == 200, again.text
    assert again.json()["status"] == "declined"
    assert (await _groups(client, owner))[0]["pending_join_requests"] == 0
    assert await _groups(client, stranger) == []

    # And it cannot be revived by deciding it twice.
    spent = await client.post(
        f"/api/v1/groups/{sid}/join-requests/{rows[0]['id']}/approve",
        json={"wrapped_group_keys": None},
        headers=clean(owner),
    )
    assert spent.status_code == 409, spent.text


@pytest.mark.asyncio
async def test_knocking_twice_does_not_stack_requests(client: AsyncClient):
    owner = await make_user(client, "ja6-owner@example.com")
    stranger = await make_user(client, "ja6-stranger@example.com")
    created = await create_group(client, owner)

    for _ in range(3):
        assert (await _ask(client, stranger, created)).status_code == 200

    rows = (
        await client.get(
            f"/api/v1/groups/{created['group_id']}/join-requests", headers=clean(owner)
        )
    ).json()
    assert len(rows) == 1
    assert (await _groups(client, owner))[0]["pending_join_requests"] == 1


@pytest.mark.asyncio
async def test_re_pasting_a_code_you_already_used_changes_nothing(client: AsyncClient):
    owner = await make_user(client, "ja7-owner@example.com")
    member = await make_user(client, "ja7-member@example.com")
    created = await create_group(client, owner)
    await join(client, member, created, owner)

    again = await _ask(client, member, created)
    assert again.status_code == 200, again.text
    assert (await _groups(client, owner))[0]["pending_join_requests"] == 0
    assert len((await _groups(client, owner))[0]["members"]) == 2


@pytest.mark.asyncio
async def test_a_stranger_cannot_read_or_decide_requests(client: AsyncClient):
    owner = await make_user(client, "ja8-owner@example.com")
    outsider = await make_user(client, "ja8-outsider@example.com")
    knocker = await make_user(client, "ja8-knocker@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    await _ask(client, knocker, created)
    rows = (await client.get(f"/api/v1/groups/{sid}/join-requests", headers=clean(owner))).json()

    blind = await client.get(f"/api/v1/groups/{sid}/join-requests", headers=clean(outsider))
    assert blind.status_code == 403, blind.text
    nope = await client.post(
        f"/api/v1/groups/{sid}/join-requests/{rows[0]['id']}/approve",
        json={"wrapped_group_keys": "[not-theirs-to-give]"},
        headers=clean(outsider),
    )
    assert nope.status_code == 403, nope.text


# ── Who may write into a group ─────────────────────────────────────────


def _group_entry(label: str, group_ids: list[str], ts: int, *, deleted: bool = False) -> dict:
    return {
        "client_id": cid(label),
        "entry_type": "clipboard",
        "kind": "text",
        "encrypted_content": "ciphertext",
        "created_at": ts,
        "updated_at": ts,
        "deleted_at": ts if deleted else None,
        "group_ids": group_ids,
        "wrapped_keys": "{}",
    }


async def _push(client: AsyncClient, who: dict, entry: dict):
    return await client.post("/api/v1/sync/push", json={"entries": [entry]}, headers=clean(who))


@pytest.mark.asyncio
async def test_a_push_into_a_group_the_pusher_is_not_in_is_refused(client: AsyncClient):
    """`group_ids` is the fan-out target and the pull arm's match, so without
    this any account could publish into any group whose id it had seen."""
    owner = await make_user(client, "nm-owner@example.com")
    outsider = await make_user(client, "nm-outsider@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    resp = await _push(client, outsider, _group_entry("nm-1", [sid], 1))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "not_a_member"

    # A group that does not exist reads the same.
    resp = await _push(client, outsider, _group_entry("nm-2", [str(uuid.uuid4())], 1))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "not_a_member"

    # And an update cannot add the group either.
    assert (await _push(client, outsider, _group_entry("nm-3", [], 1))).status_code == 200
    resp = await _push(client, outsider, _group_entry("nm-3", [sid], 2))
    assert resp.status_code == 422

    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(owner))
    assert pulled.json()["entries"] == []


@pytest.mark.asyncio
async def test_a_removed_member_can_no_longer_push_into_the_group(client: AsyncClient):
    owner = await make_user(client, "rmp-owner@example.com")
    member = await make_user(client, "rmp-member@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    await join(client, member, created, owner)
    assert (await _push(client, member, _group_entry("rmp-1", [sid], 1))).status_code == 200

    gone = await client.delete(f"/api/v1/groups/{sid}/members/{member['_user_id']}", headers=clean(owner))
    assert gone.status_code == 204

    resp = await _push(client, member, _group_entry("rmp-2", [sid], 1))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "not_a_member"

    # Deleting what they shared before still works: a tombstone keeps the
    # row's groups, and that is not adding one.
    resp = await _push(client, member, _group_entry("rmp-1", [sid], 5, deleted=True))
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["accepted"]) == 1


@pytest.mark.asyncio
async def test_an_update_cannot_share_a_rival_copy_into_a_group(client: AsyncClient):
    """The rival check used to run on insert only. A member who already held
    their own personal row under the author's client_id could then update it
    into the group and sit beside the author's row."""
    owner = await make_user(client, "rv-owner@example.com")
    author = await make_user(client, "rv-author@example.com")
    impostor = await make_user(client, "rv-impostor@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    for who in (author, impostor):
        await join(client, who, created, owner)

    assert (await _push(client, author, _group_entry("rv-1", [sid], 1))).status_code == 200
    # A personal row first: no group overlap, so the insert is allowed.
    first = await _push(client, impostor, _group_entry("rv-1", [], 1))
    assert len(first.json()["accepted"]) == 1

    body = (await _push(client, impostor, _group_entry("rv-1", [sid], 2))).json()
    assert body["accepted"] == []
    assert [c["reason"] for c in body["conflicts"]] == ["not_your_entry"]


@pytest.mark.asyncio
async def test_a_member_cannot_read_another_accounts_blob_through_a_planted_row(
    client: AsyncClient, db
):
    """Download access follows the entry, so it only counts entries written by
    the blob's owner - otherwise naming another account's key on a row in a
    group of your own was a way to read it."""
    from src.sync.models import SyncEntry

    victim = await make_user(client, "pb-victim@example.com")
    thief = await make_user(client, "pb-thief@example.com")
    lair = await create_group(client, thief)

    with patch("src.blobs.s3.generate_presigned_put", return_value="https://r2.example.com/put"):
        up = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": "image/png", "size_bytes": 10, "checksum": "ab" * 32},
            headers=clean(victim),
        )
    key = up.json()["blob_key"]
    with patch("src.blobs.s3.head_object", return_value=ObjectHead(size_bytes=10, checksum_sha256=None)):
        await client.post("/api/v1/blobs/confirm-upload", json={"blob_key": key}, headers=clean(victim))

    # Push refuses the row outright...
    planted = _group_entry("pb-1", [lair["group_id"]], 1)
    planted["blob_key"] = key
    resp = await _push(client, thief, planted)
    assert resp.status_code == 422
    assert resp.json()["detail"] == "invalid_blob"

    # ...and a row like it already in the table does not open the blob either.
    db.add(
        SyncEntry(
            client_id=cid("pb-1"),
            user_id=uuid.UUID(thief["_user_id"]),
            device_id=uuid.uuid4(),
            entry_type="clipboard",
            encrypted_content="x",
            created_at=1,
            updated_at=1,
            server_ts=1,
            group_ids=[uuid.UUID(lair["group_id"])],
            wrapped_keys="{}",
            blob_key=key,
        )
    )
    await db.commit()
    denied = await client.get(f"/api/v1/blobs/{key}/download-url", headers=clean(thief))
    assert denied.status_code == 404


# ── What a non-owner or non-member can make the server announce ────────


async def _drain(pubsub) -> list[dict]:
    out = []
    while True:
        msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.2)
        if msg is None:
            return out
        out.append(json.loads(msg["data"]))


@pytest.mark.asyncio
async def test_a_non_owner_deleting_a_group_announces_nothing(client: AsyncClient, fake_redis):
    owner = await make_user(client, "del-owner@example.com")
    member = await make_user(client, "del-member@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    await join(client, member, created, owner)

    pubsub = fake_redis.pubsub()
    await pubsub.subscribe(f"group:{sid}")
    try:
        await _drain(pubsub)
        resp = await client.delete(f"/api/v1/groups/{sid}", headers=clean(member))
        assert resp.status_code == 403
        assert await _drain(pubsub) == []
    finally:
        await pubsub.aclose()

    assert (await client.get(f"/api/v1/groups/{sid}", headers=clean(owner))).status_code == 200


@pytest.mark.asyncio
async def test_leaving_a_group_you_are_not_in_announces_nothing(client: AsyncClient, fake_redis):
    owner = await make_user(client, "lv2-owner@example.com")
    stranger = await make_user(client, "lv2-stranger@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]

    pubsub = fake_redis.pubsub()
    await pubsub.subscribe(f"group:{sid}")
    try:
        await _drain(pubsub)
        resp = await client.delete(
            f"/api/v1/groups/{sid}/members/{stranger['_user_id']}", headers=clean(stranger)
        )
        assert resp.status_code == 204
        assert await _drain(pubsub) == []
    finally:
        await pubsub.aclose()


@pytest.mark.asyncio
async def test_removing_an_entry_is_one_404_for_a_non_member(client: AsyncClient):
    """Not a member, no such entry, no such group: one answer, so the route
    says nothing about what exists in a group the caller cannot see."""
    owner = await make_user(client, "rmx-owner@example.com")
    outsider = await make_user(client, "rmx-outsider@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    await _push_into_group(client, owner, sid, cid("rmx-real"))

    answers = []
    for group_id, label in ((sid, "rmx-real"), (sid, "rmx-none"), (str(uuid.uuid4()), "rmx-real")):
        resp = await client.delete(
            f"/api/v1/groups/{group_id}/entries/{cid(label)}?entry_type=clipboard", headers=clean(outsider)
        )
        answers.append((resp.status_code, resp.json()))
    assert answers[0] == answers[1] == answers[2]
    assert answers[0][0] == 404

    # The entry is still in the group.
    pulled = await client.get("/api/v1/sync/pull?after_ts=0", headers=clean(owner))
    assert [e["group_ids"] for e in pulled.json()["entries"]] == [[sid]]

    bad = await client.delete(f"/api/v1/groups/{sid}/entries/not-a-uuid", headers=clean(owner))
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_an_unverified_address_cannot_accept_an_addressed_invite(client: AsyncClient):
    """An invite is addressed to an email. A token that says the address is not
    verified is not yet that person, whatever it claims in `email`."""
    owner = await make_user(client)
    group = await create_group(client, owner)
    invite = await client.post(
        f"/api/v1/groups/{group['group_id']}/invites",
        json={"email": "unverified@example.com"},
        headers=clean(owner),
    )
    assert invite.status_code == 201, invite.text

    user_id = str(uuid.uuid4())
    token = make_token(user_id, "unverified@example.com", email_verified=False)
    refused = await client.post(
        f"/api/v1/invites/{invite.json()['id']}/accept",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == "email_unverified"


# ── Appearance ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_owner_sets_the_tile_and_members_see_it(client: AsyncClient):
    owner = await make_user(client, "look1-owner@example.com")
    created = await create_group(client, owner)
    sid = created["group_id"]
    member = await make_user(client, "look1-member@example.com")
    await join(client, member, created, owner)

    resp = await client.patch(
        f"/api/v1/groups/{sid}", json={"icon": "rocket", "color": "violet"}, headers=clean(owner)
    )
    assert resp.status_code == 200, resp.text
    assert (resp.json()["icon"], resp.json()["color"]) == ("rocket", "violet")

    seen = await client.get(f"/api/v1/groups/{sid}", headers=clean(member))
    assert (seen.json()["icon"], seen.json()["color"]) == ("rocket", "violet")


@pytest.mark.asyncio
async def test_setting_the_icon_leaves_the_color_alone(client: AsyncClient):
    owner = await make_user(client, "look2-owner@example.com")
    sid = (await create_group(client, owner))["group_id"]
    await client.patch(f"/api/v1/groups/{sid}", json={"color": "teal"}, headers=clean(owner))

    resp = await client.patch(f"/api/v1/groups/{sid}", json={"icon": "coffee"}, headers=clean(owner))
    assert (resp.json()["icon"], resp.json()["color"]) == ("coffee", "teal")


@pytest.mark.asyncio
async def test_empty_goes_back_to_the_automatic_tile(client: AsyncClient):
    owner = await make_user(client, "look3-owner@example.com")
    sid = (await create_group(client, owner))["group_id"]
    await client.patch(f"/api/v1/groups/{sid}", json={"icon": "coffee", "color": "teal"}, headers=clean(owner))

    resp = await client.patch(f"/api/v1/groups/{sid}", json={"icon": "", "color": ""}, headers=clean(owner))
    assert (resp.json()["icon"], resp.json()["color"]) == (None, None)


@pytest.mark.asyncio
async def test_only_owner_can_change_the_tile(client: AsyncClient):
    owner = await make_user(client, "look4-owner@example.com")
    created = await create_group(client, owner)
    member = await make_user(client, "look4-member@example.com")
    await join(client, member, created, owner)

    resp = await client.patch(
        f"/api/v1/groups/{created['group_id']}", json={"icon": "rocket"}, headers=clean(member)
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_a_tile_key_must_be_a_plain_slug(client: AsyncClient):
    owner = await make_user(client, "look5-owner@example.com")
    sid = (await create_group(client, owner))["group_id"]

    resp = await client.patch(
        f"/api/v1/groups/{sid}", json={"color": "#ff0000"}, headers=clean(owner)
    )
    assert resp.status_code == 422, resp.text
