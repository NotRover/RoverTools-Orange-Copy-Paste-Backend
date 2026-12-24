"""Named admins, the audit log, user management, plans and live settings."""

import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from src import operating_settings, supabase_admin
from src.accounts import service as accounts
from src.admin import access, cloudflare
from src.admin import users as admin_users
from src.admin.models import AdminAudit, AdminUser
from src.auth.models import Profile
from src.config import settings

A = "/internal/v1/admin"
WHY = {"reason": "asked by the user"}
KEY = {"X-Admin-Key": "shared-key-for-tests"}


TEAM = "https://team.cloudflareaccess.com"
SIGNER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
STRANGER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", KEY["X-Admin-Key"])
    monkeypatch.setattr(operating_settings, "_stored", {})
    accounts.forget()
    monkeypatch.setattr(settings, "admin_emails", "other@example.com, Admin@Example.com")
    # Access is off until a test signs somebody in, so the shared key can still write.
    monkeypatch.setattr(settings, "cloudflare_access_team", "")
    monkeypatch.setattr(settings, "cloudflare_access_aud", "")
    monkeypatch.setattr(cloudflare, "_keys", lambda url: SimpleNamespace(
        get_signing_key_from_jwt=lambda token: SimpleNamespace(key=SIGNER.public_key())))
    yield
    accounts.forget()


def _access(email: str | None, key=SIGNER, **claims) -> dict:
    """What Cloudflare Access adds to a request it let through."""
    settings.cloudflare_access_team, settings.cloudflare_access_aud = "team", "the-aud"
    now = int(time.time())
    body = {"aud": ["the-aud"], "iss": TEAM, "iat": now, "exp": now + 3600, "email": email, **claims}
    return {"Cf-Access-Jwt-Assertion": jwt.encode(body, key, algorithm="RS256", headers={"kid": "k1"})}


async def _admin(db, role: str, email: str | None = None) -> dict:
    email = email or f"{uuid.uuid4().hex[:8]}@example.com"
    settings.admin_emails += f", {email}"
    db.add(AdminUser(user_id=access.admin_id(email), name=f"Test {role}", role=role, created_at=0))
    await db.commit()
    return _access(email)


def _h(auth: dict) -> dict:
    return {k: v for k, v in auth.items() if not k.startswith("_")}


async def _audit(db) -> list[tuple[str, str, str | None]]:
    rows = (await db.scalars(select(AdminAudit).order_by(AdminAudit.id))).all()
    return [(r.actor, r.action, r.target) for r in rows]


# ── Who gets in ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("token,detail", [
    ({"email": "stranger@example.com"}, "email_not_allowed"),
    ({"email": None}, "access_required"),
    ({"email": "admin@example.com", "aud": ["another-app"]}, "access_required"),
    ({"email": "admin@example.com", "iss": "https://other.cloudflareaccess.com"}, "access_required"),
    ({"email": "admin@example.com", "exp": int(time.time()) - 120}, "access_required"),
    ({"email": "admin@example.com", "key": STRANGER}, "access_required"),
])
async def test_only_a_cloudflare_sign_in_for_an_allowed_email_gets_in(client, token, detail):
    email = token.pop("email")
    r = await client.get(f"{A}/users", headers=_access(email, **token))
    assert (r.status_code, r.json()["detail"]) == (403, detail)


async def test_an_unsigned_token_is_refused(client):
    _access("admin@example.com")
    forged = jwt.encode({"aud": ["the-aud"], "iss": TEAM, "email": "admin@example.com", "iat": 0, "exp": 2**40}, "x", algorithm="HS256")
    r = await client.get(f"{A}/users", headers={"Cf-Access-Jwt-Assertion": forged})
    assert (r.status_code, r.json()["detail"]) == (403, "access_required")


async def test_an_allowed_email_is_a_full_admin_until_given_a_role(client, db):
    r = await client.get(f"{A}/me", headers=_access("ADMIN@example.com"))
    assert r.json() == {"name": "admin@example.com", "role": "operate"}
    assert (await client.get(f"{A}/me", headers=await _admin(db, "view"))).json()["role"] == "view"


async def test_without_access_set_up_nobody_gets_in(client):
    h = _access("admin@example.com")
    settings.cloudflare_access_aud = ""
    r = await client.get(f"{A}/me", headers=h)
    assert (r.status_code, r.json()["detail"]) == (503, "access_not_set_up")


async def test_no_admin_route_answers_without_a_sign_in(client, monkeypatch):
    """The dashboard's address is open to the internet, so this is the lock."""
    monkeypatch.setattr(access, "ADMIN_MAX_FAILURES", 1000)
    checked = 0
    for path, methods in client._transport.app.openapi()["paths"].items():
        if not path.startswith("/internal/v1"):
            continue
        for method in methods:
            r = await client.request(method, path.replace("{", "").replace("}", ""), json={})
            assert r.status_code == 403, (method, path, r.status_code)
            checked += 1
    assert checked > 25


async def test_an_empty_email_list_lets_nobody_in(client, db, monkeypatch):
    h = await _admin(db, "operate")
    monkeypatch.setattr(settings, "admin_emails", "")
    r = await client.get(f"{A}/users", headers=h)
    assert (r.status_code, r.json()["detail"]) == (403, "email_not_allowed")


async def test_guessing_the_key_locks_the_address_out_but_not_a_real_sign_in(client, db):
    bad, stranger = {"X-Admin-Key": "a guess"}, _access("stranger@example.com")
    assert [(await client.get(f"{A}/me", headers=stranger)).status_code for _ in range(12)] == [403] * 12
    assert [(await client.get(f"{A}/me", headers=bad)).status_code for _ in range(11)] == [403] * 10 + [429]
    assert (await client.get(f"{A}/me", headers=KEY)).status_code == 429
    assert (await client.get(f"{A}/me", headers=await _admin(db, "view"))).status_code == 200


async def test_the_shared_key_only_reads_once_access_is_set_up(client, db, auth_headers):
    path = f"{A}/plans/pro"
    body = {"name": "Pro", "limits": {}, **WHY}
    assert (await client.put(path, json=body, headers=KEY)).status_code == 204
    await _admin(db, "view")
    r = await client.put(path, json=body, headers=KEY)
    assert (r.status_code, r.json()["detail"]) == (403, "named_admin_required")
    assert (await client.get(f"{A}/plans", headers=KEY)).status_code == 200


@pytest.mark.parametrize("role,allowed", [("view", set()), ("support", {"suspend"}), ("operate", {"suspend", "plan"})])
async def test_roles(client, db, auth_headers, role, allowed):
    h, uid = await _admin(db, role), auth_headers["_user_id"]
    codes = {
        "suspend": (await client.post(f"{A}/users/{uid}/suspend", json=WHY, headers=h)).status_code,
        "plan": (await client.put(f"{A}/users/{uid}/plan", json={"plan": "free", **WHY}, headers=h)).status_code,
    }
    assert codes == {k: 204 if k in allowed else 403 for k in codes}


async def test_every_admin_route_is_closed_to_strangers(client):
    import re

    from src.main import app

    seen = 0
    for template, methods in app.openapi()["paths"].items():
        if not template.startswith("/internal/v1"):
            continue
        path = re.sub(r"{\w+}", str(uuid.uuid4()), template)
        for method in methods:
            r = await client.request(method, path, json={})
            assert r.status_code in (403, 429), f"{method} {template} answered {r.status_code}"
            seen += 1
    assert seen > 25


async def test_the_last_operator_keeps_their_role(client, db):
    h = await _admin(db, "operate", "me@example.com")
    settings.admin_emails = "me@example.com"
    demote = {"name": "x", "role": "view", **WHY}
    assert (await client.put(f"{A}/admins/me@example.com", json=demote, headers=h)).status_code == 409
    settings.admin_emails = "me@example.com, you@example.com"
    assert (await client.put(f"{A}/admins/me@example.com", json=demote, headers=h)).status_code == 204
    names = [(a["email"], a["role"]) for a in (await client.get(f"{A}/admins", headers=KEY)).json()]
    assert names == [("me@example.com", "view"), ("you@example.com", "operate")]
    you = _access("you@example.com")
    assert (await client.put(f"{A}/admins/nobody@example.com", json=demote, headers=you)).status_code == 404


# ── The audit log ─────────────────────────────────────────────────────────────


async def test_looking_somebody_up_is_recorded(client, db, auth_headers):
    h, uid = await _admin(db, "view"), auth_headers["_user_id"]
    assert (await client.get(f"{A}/users/{uid}", headers=h)).status_code == 200
    assert (await client.get(f"{A}/actions", params={"user_id": uid}, headers=h)).status_code == 200
    assert await _audit(db) == [("Test view", "user.view", uid), ("Test view", "actions.search", uid)]


@pytest.mark.parametrize("statement", ["DELETE FROM admin_audit", "UPDATE admin_audit SET actor = 'x'", "TRUNCATE admin_audit"])
async def test_the_audit_log_cannot_be_changed(migrated_engine, statement):
    with pytest.raises(DBAPIError, match="append-only"):
        async with migrated_engine.begin() as conn:
            await conn.execute(text(statement))


async def test_a_reason_is_required(client, db, auth_headers):
    h, uid = await _admin(db, "operate"), auth_headers["_user_id"]
    assert (await client.post(f"{A}/users/{uid}/suspend", json={}, headers=h)).status_code == 422
    assert await _audit(db) == []


# ── Users ─────────────────────────────────────────────────────────────────────


async def test_find_by_email_id_and_device(client, db, auth_headers):
    uid = auth_headers["_user_id"]
    profile = await db.get(Profile, uuid.UUID(uid))
    profile.email = "find_me@example.com"
    await db.commit()
    h = await _admin(db, "view")
    for term, count in (("FIND_ME@", 1), (uid, 1), (auth_headers["X-Device-Id"], 1), ("find%me", 0), ("findxme", 0)):
        body = (await client.get(f"{A}/users", params={"search": term}, headers=h)).json()
        assert body["total"] == len(body["users"]) == count, term


async def test_suspension_takes_effect_on_the_next_request(client, db, auth_headers):
    user, uid = _h(auth_headers), auth_headers["_user_id"]
    assert (await client.get("/api/v1/sync/pull", headers=user)).status_code == 200  # now cached
    h = await _admin(db, "support")
    await client.post(f"{A}/users/{uid}/suspend", json=WHY, headers=h)
    for method, path in (("GET", "/sync/pull"), ("GET", "/auth/devices"), ("GET", "/invites"), ("POST", "/auth/bootstrap")):
        r = await client.request(method, f"/api/v1{path}", json={}, headers=user)
        assert (r.status_code, r.json()["detail"]) == (403, "account_suspended"), path
    await client.post(f"{A}/users/{uid}/restore", json=WHY, headers=h)
    assert (await client.get("/api/v1/sync/pull", headers=user)).status_code == 200


async def test_sign_out_revokes_devices(client, db, auth_headers):
    user, uid = _h(auth_headers), auth_headers["_user_id"]
    r = await client.post(f"{A}/users/{uid}/sign-out", json=WHY, headers=await _admin(db, "support"))
    assert r.json() == {"devices": 1}
    r = await client.get("/api/v1/sync/pull", headers=user)
    assert (r.status_code, r.json()["detail"]) == (401, "device_revoked")


async def test_deletion_waits_can_be_cancelled_and_then_erases(client, db, fake_redis, auth_headers):
    user, uid = _h(auth_headers), auth_headers["_user_id"]
    h = await _admin(db, "operate")
    with (
        patch.object(supabase_admin, "require_config", lambda: ("", {})),
        patch.object(supabase_admin, "delete_user", AsyncMock()) as gone,
    ):
        due = (await client.post(f"{A}/users/{uid}/deletion", json=WHY, headers=h)).json()["delete_after"]
        assert due > (time.time() + 6.9 * 86400) * 1000
        assert (await client.get("/api/v1/sync/pull", headers=user)).status_code == 403
        assert await admin_users.erase_due(db, fake_redis) == 0

        await client.post(f"{A}/users/{uid}/deletion/cancel", json=WHY, headers=h)
        assert (await client.get("/api/v1/sync/pull", headers=user)).status_code == 200

        await client.post(f"{A}/users/{uid}/deletion", json=WHY, headers=h)
        await db.execute(text("UPDATE profiles SET delete_after = 1 WHERE id = :u"), {"u": uid})
        assert await admin_users.erase_due(db, fake_redis) == 1
        gone.assert_awaited_once_with(uid)
    assert await db.scalar(select(Profile.id).where(Profile.id == uuid.UUID(uid))) is None
    assert (await _audit(db))[-1] == ("maintenance", "user.erased", uid)


# ── Plans and limits ──────────────────────────────────────────────────────────


async def test_override_beats_plan_beats_server_setting(client, db, auth_headers):
    user, uid = _h(auth_headers), auth_headers["_user_id"]
    h = await _admin(db, "operate")

    async def items() -> int:
        return (await client.get("/api/v1/account", headers=user)).json()["settings"]["max_entries_per_user"]

    assert await items() == settings.max_entries_per_user
    r = await client.put(f"{A}/plans/pro", json={"name": "Pro", "limits": {"max_entries_per_user": 50_000}, **WHY}, headers=h)
    assert r.status_code == 204
    await client.put(f"{A}/users/{uid}/plan", json={"plan": "pro", **WHY}, headers=h)
    assert await items() == 50_000
    limit = f"{A}/users/{uid}/limits/max_entries_per_user"
    await client.put(limit, json={"value": 60_000, **WHY}, headers=h)
    assert await items() == 60_000
    await client.put(limit, json={"value": 60_000, "expires_at": 1, **WHY}, headers=h)
    assert await items() == 50_000, "an expired override no longer counts"
    await client.post(f"{limit}/clear", json=WHY, headers=h)
    assert await items() == 50_000


async def test_an_ended_plan_has_grace_and_then_falls_back(client, db, auth_headers):
    user, uid = _h(auth_headers), auth_headers["_user_id"]
    h = await _admin(db, "operate")
    await client.put(f"{A}/plans/pro", json={"name": "Pro", "limits": {"max_entries_per_user": 50_000}, **WHY}, headers=h)
    now = int(time.time() * 1000)
    for days_ago, plan, grace, items in ((1, "pro", True, 50_000), (15, "free", False, settings.max_entries_per_user)):
        await client.put(
            f"{A}/users/{uid}/plan", json={"plan": "pro", "until": now - days_ago * 86_400_000, **WHY}, headers=h
        )
        body = (await client.get("/api/v1/account", headers=user)).json()
        assert (body["plan"]["key"], body["plan"]["in_grace"]) == (plan, grace)
        assert body["settings"]["max_entries_per_user"] == items


async def test_a_limit_is_enforced_where_it_counts(client, db, auth_headers):
    uid = auth_headers["_user_id"]
    h = await _admin(db, "support")
    r = await client.put(f"{A}/users/{uid}/limits/default_blob_quota_bytes", json={"value": 2**20, **WHY}, headers=h)
    assert r.status_code == 204
    r = await client.post(
        "/api/v1/blobs/request-upload", headers=_h(auth_headers),
        json={"mime_type": "image/png", "size_bytes": 2**20 + 1, "checksum": "a" * 64},
    )
    assert r.status_code == 402
    assert (await client.put(f"{A}/users/{uid}/limits/rate_push", json={"value": 99, **WHY}, headers=h)).status_code == 404


# ── Live settings ─────────────────────────────────────────────────────────────


async def test_a_setting_applies_at_once_and_goes_back(client, db):
    h = await _admin(db, "operate")
    path = f"{A}/settings/push_batch"
    assert (await client.put(path, json={"value": 20, **WHY}, headers=h)).status_code == 204
    public = (await client.get("/.well-known/orange-copy-paste.json")).json()["settings"]
    assert public["push_batch"] == 20
    assert "trace_action_days" not in public and "rate_push" not in public
    record = (await db.scalars(select(AdminAudit).order_by(AdminAudit.id.desc()).limit(1))).one()
    assert (record.before, record.after) == ({"value": None}, {"value": 20})
    assert (await client.put(path, json={"value": None, **WHY}, headers=h)).status_code == 204
    assert operating_settings.get("push_batch") == 50


@pytest.mark.parametrize("key,value", [
    ("push_batch", 0), ("push_batch", 10**9), ("push_batch", True), ("push_batch", "20"), ("log_level", "loud"),
    ("trace_action_days", 0),
])
async def test_a_setting_out_of_range_is_refused(client, db, key, value):
    r = await client.put(f"{A}/settings/{key}", json={"value": value, **WHY}, headers=await _admin(db, "operate"))
    assert r.status_code == 422


async def test_an_environment_value_is_locked(client, db, monkeypatch):
    monkeypatch.setattr(operating_settings, "locked", lambda key: key == "log_level")
    r = await client.put(f"{A}/settings/log_level", json={"value": "debug", **WHY}, headers=await _admin(db, "operate"))
    assert r.status_code == 409


async def test_a_bad_stored_value_falls_back_to_the_default(db):
    db.add(operating_settings.OperatingSetting(key="push_batch", value=-5, updated_at=0, updated_by="x"))
    await db.commit()
    await operating_settings.refresh(db)
    assert operating_settings.get("push_batch") == 50


def test_nothing_secret_or_cryptographic_can_be_configured():
    for key in operating_settings.REGISTRY:
        assert not any(w in key for w in ("secret", "password", "argon", "cipher", "kdf", "signature")), key


async def test_a_rate_limit_follows_the_setting(client, auth_headers, monkeypatch, rate_limits_on):
    monkeypatch.setitem(operating_settings._stored, "rate_pull", 10)
    codes = [(await client.get("/api/v1/sync/pull", headers=_h(auth_headers))).status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]


async def test_sync_health(client, db, auth_headers):
    h = _h(auth_headers)
    now = int(time.time() * 1000)
    e = {"client_id": str(uuid.uuid4()), "entry_type": "clipboard", "encrypted_content": "eA==", "created_at": now, "updated_at": now}
    await client.post("/api/v1/sync/push", json={"entries": [e]}, headers=h)
    await client.post("/api/v1/sync/push", json={"entries": [e]}, headers=h)
    body = (await client.get(f"{A}/health/sync", headers=await _admin(db, "view"))).json()
    assert body["accepted"] == 1
    assert body["refused"] == [{"action": "save", "reason": "stale_update", "count": 1}]
