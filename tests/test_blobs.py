"""Blob upload/quota endpoint tests (presigned-URL generation is mocked)."""

import time
import uuid
from unittest.mock import patch

from httpx import AsyncClient

from src.blobs.s3 import ObjectHead
from src.config import settings

CHECKSUM = "ab" * 32


def cid(label: str) -> str:
    """A readable test label as the canonical UUID the server requires."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, label))


def _now_ms() -> int:
    return int(time.time() * 1000)


async def test_request_upload(client: AsyncClient, auth_headers: dict):
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    with patch("src.blobs.s3.generate_presigned_put", return_value="https://r2.example.com/put?sig=test"):
        resp = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": "image/png", "size_bytes": 1024, "checksum": CHECKSUM},
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["blob_key"]
    assert body["presigned_put_url"].startswith("https://")
    assert body["expires_in_seconds"] == 300


async def test_request_upload_over_5mb_rejected(client: AsyncClient, auth_headers: dict):
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    resp = await client.post(
        "/api/v1/blobs/request-upload",
        json={"mime_type": "image/png", "size_bytes": 6_000_000, "checksum": CHECKSUM},
        headers=headers,
    )
    assert resp.status_code == 422


async def test_request_upload_refuses_a_size_that_is_not_positive(client: AsyncClient, auth_headers: dict):
    """A negative size was summed into the quota check, so declaring one bought
    room for every upload after it."""
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    for size in (-5_000_000, 0):
        resp = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": "image/png", "size_bytes": size, "checksum": CHECKSUM},
            headers=headers,
        )
        assert resp.status_code == 422, size


async def test_request_upload_refuses_a_type_off_the_list(client: AsyncClient, auth_headers: dict):
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    for mime in ("text/html", "image/svg+xml", "application/javascript"):
        resp = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": mime, "size_bytes": 10, "checksum": CHECKSUM},
            headers=headers,
        )
        assert resp.status_code == 422, mime


async def test_the_put_url_is_signed_for_the_declared_size(client: AsyncClient, auth_headers: dict):
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    with patch("src.blobs.s3.generate_presigned_put", return_value="https://r2.example.com/put") as put:
        resp = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": "application/zip", "size_bytes": 777, "checksum": CHECKSUM},
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    assert put.call_args.args[1:] == ("application/zip", 777)


async def test_unconfirmed_uploads_count_against_the_quota_while_they_can_land(
    client: AsyncClient, auth_headers: dict, db
):
    from sqlalchemy import text

    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    await db.execute(
        text(
            "INSERT INTO account_overrides (user_id, key, value, reason, created_at) "
            "VALUES (:u, 'default_blob_quota_bytes', 3000, 'test', 0)"
        ),
        {"u": auth_headers["_user_id"]},
    )
    await db.commit()
    with patch("src.blobs.s3.generate_presigned_put", return_value="https://r2.example.com/put"):
        ok = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": "image/png", "size_bytes": 2000, "checksum": CHECKSUM},
            headers=headers,
        )
        assert ok.status_code == 200, ok.text
        again = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": "image/png", "size_bytes": 2000, "checksum": CHECKSUM},
            headers=headers,
        )
    assert again.status_code == 402


async def test_confirm_refuses_an_object_of_the_wrong_size(client: AsyncClient, auth_headers: dict):
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    with patch("src.blobs.s3.generate_presigned_put", return_value="https://r2.example.com/put"):
        resp = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": "image/png", "size_bytes": 1000, "checksum": CHECKSUM},
            headers=headers,
        )
    key = resp.json()["blob_key"]
    with (
        patch("src.blobs.s3.head_object", return_value=ObjectHead(size_bytes=5_000_000, checksum_sha256=None)),
        patch("src.blobs.s3.delete_object") as deleted,
    ):
        confirm = await client.post("/api/v1/blobs/confirm-upload", json={"blob_key": key}, headers=headers)
    assert confirm.status_code == 409
    deleted.assert_called_once_with(key)
    assert await _used_bytes(client, headers) == 0


async def test_download_urls_are_always_attachments():
    from src.blobs import s3

    with patch.object(s3, "_client") as client_factory:
        s3.generate_presigned_get("k")
    params = client_factory.return_value.generate_presigned_url.call_args.kwargs["Params"]
    assert params["ResponseContentDisposition"] == "attachment"


async def test_quota(client: AsyncClient, auth_headers: dict):
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    resp = await client.get("/api/v1/blobs/quota", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["used_bytes"] == 0
    assert body["quota_bytes"] == 52_428_800  # 50 MB default
    # The ceilings the account screen shows beside the storage bar.
    assert body["entry_count"] == 0
    assert body["entry_limit"] == settings.max_entries_per_user
    assert body["max_entry_bytes"] == settings.max_entry_bytes


async def _upload_blob(client: AsyncClient, headers: dict, size: int) -> str:
    """Request and confirm a blob, returning its key."""
    with patch("src.blobs.s3.generate_presigned_put", return_value="https://r2.example.com/put"):
        resp = await client.post(
            "/api/v1/blobs/request-upload",
            json={"mime_type": "image/png", "size_bytes": size, "checksum": CHECKSUM},
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    key = resp.json()["blob_key"]
    with patch("src.blobs.s3.head_object", return_value=ObjectHead(size_bytes=size, checksum_sha256=None)):
        confirm = await client.post("/api/v1/blobs/confirm-upload", json={"blob_key": key}, headers=headers)
    assert confirm.status_code == 204, confirm.text
    return key


async def _used_bytes(client: AsyncClient, headers: dict) -> int:
    resp = await client.get("/api/v1/blobs/quota", headers=headers)
    assert resp.status_code == 200
    return resp.json()["used_bytes"]


def _image_entry(label: str, blob_key: str | None, *, ts: int, deleted: bool = False) -> dict:
    return {
        "client_id": cid(label),
        "entry_type": "clipboard",
        "kind": "image",
        "encrypted_content": "dGVzdA==",
        "created_at": ts - 1000,
        "updated_at": ts,
        "deleted_at": ts if deleted else None,
        "blob_key": blob_key,
        "blob_size": 1024,
    }


async def test_tombstone_releases_blob(client: AsyncClient, auth_headers: dict):
    """Deleting an image entry must give its storage back.

    Without this the quota only ever grows: nothing else references the blob,
    and the orphan reaper only collects unconfirmed ones.
    """
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    now = _now_ms()
    key = await _upload_blob(client, headers, 1024)
    assert await _used_bytes(client, headers) == 1024

    await client.post(
        "/api/v1/sync/push",
        json={"entries": [_image_entry("cid-blob-del", key, ts=now)]},
        headers=headers,
    )
    await client.post(
        "/api/v1/sync/push",
        json={"entries": [_image_entry("cid-blob-del", None, ts=now + 1, deleted=True)]},
        headers=headers,
    )

    assert await _used_bytes(client, headers) == 0


async def test_replacing_an_image_releases_the_old_blob(client: AsyncClient, auth_headers: dict):
    """Re-pushing an image uploads a fresh object; the previous one must go.

    A pin or group edit re-pushes the entry, so without this every such edit
    permanently leaks one image's worth of quota.
    """
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    now = _now_ms()
    first = await _upload_blob(client, headers, 1024)
    await client.post(
        "/api/v1/sync/push",
        json={"entries": [_image_entry("cid-blob-swap", first, ts=now)]},
        headers=headers,
    )

    second = await _upload_blob(client, headers, 2048)
    await client.post(
        "/api/v1/sync/push",
        json={"entries": [_image_entry("cid-blob-swap", second, ts=now + 1)]},
        headers=headers,
    )

    # Only the replacement counts.
    assert await _used_bytes(client, headers) == 2048


async def test_sweep_releases_blobs_no_entry_points_at(client: AsyncClient, auth_headers: dict, db):
    """The backstop: a confirmed blob nothing references stops costing quota.

    The push path releases blobs on the transitions it can see. This covers the
    ones it cannot - an entry push that never lands after a confirmed upload,
    an account deletion, or a future path that forgets to release.
    """
    from sqlalchemy import text

    from src.background import _release_unreferenced_blobs

    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    key = await _upload_blob(client, headers, 4096)
    assert await _used_bytes(client, headers) == 4096

    # Age it past the grace period; the sweep deliberately ignores fresh blobs
    # so it cannot race an upload whose entry push is still queued.
    await db.execute(text("UPDATE blobs SET created_at = 0 WHERE key = :k"), {"k": key})
    await db.commit()

    await _release_unreferenced_blobs(db)

    assert await _used_bytes(client, headers) == 0


async def test_sweep_spares_blobs_still_in_use(client: AsyncClient, auth_headers: dict, db):
    """The other half: a blob a live entry points at must survive the sweep."""
    from sqlalchemy import text

    from src.background import _release_unreferenced_blobs

    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    key = await _upload_blob(client, headers, 4096)
    resp = await client.post(
        "/api/v1/sync/push",
        json={"entries": [_image_entry("cid-blob-live", key, ts=_now_ms())]},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    await db.execute(text("UPDATE blobs SET created_at = 0 WHERE key = :k"), {"k": key})
    await db.commit()

    await _release_unreferenced_blobs(db)

    assert await _used_bytes(client, headers) == 4096


async def test_releasing_an_upload_whose_entry_never_landed_frees_the_quota(
    client: AsyncClient, auth_headers: dict
):
    """The compensating action for a push that ended without a row.

    Confirming an upload starts the meter; nothing else stops it until the
    7-day sweep, which is meant for a queued push that may still arrive.
    """
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    key = await _upload_blob(client, headers, 4096)

    resp = await client.get("/api/v1/blobs/quota", headers=headers)
    assert resp.json()["used_bytes"] == 4096

    resp = await client.post("/api/v1/blobs/release", headers=headers, json={"blob_key": key})
    assert resp.status_code == 204

    resp = await client.get("/api/v1/blobs/quota", headers=headers)
    assert resp.json()["used_bytes"] == 0

    # Idempotent: a retry after a dropped response must not be an error.
    resp = await client.post("/api/v1/blobs/release", headers=headers, json={"blob_key": key})
    assert resp.status_code == 204


async def test_releasing_a_blob_a_live_entry_uses_is_refused(client: AsyncClient, auth_headers: dict):
    """An entry doing its job must not lose its image to someone else's cleanup."""
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    key = await _upload_blob(client, headers, 2048)

    resp = await client.post(
        "/api/v1/sync/push",
        headers=headers,
        json={
            "entries": [
                {
                    "client_id": cid("img-1"),
                    "entry_type": "clipboard",
                    "kind": "image",
                    "encrypted_content": "ciphertext",
                    "created_at": 1,
                    "updated_at": 1,
                    "pinned": False,
                    "blob_key": key,
                    "blob_size": 2048,
                }
            ]
        },
    )
    assert resp.status_code == 200
    assert resp.json()["accepted"]

    resp = await client.post("/api/v1/blobs/release", headers=headers, json={"blob_key": key})
    assert resp.status_code == 409

    resp = await client.get("/api/v1/blobs/quota", headers=headers)
    assert resp.json()["used_bytes"] == 2048


async def test_releasing_someone_elses_blob_is_a_404(client: AsyncClient, auth_headers: dict):
    headers = {k: v for k, v in auth_headers.items() if not k.startswith("_")}
    resp = await client.post(
        "/api/v1/blobs/release",
        headers=headers,
        json={"blob_key": "00000000-0000-0000-0000-000000000000/deadbeef"},
    )
    assert resp.status_code == 404
