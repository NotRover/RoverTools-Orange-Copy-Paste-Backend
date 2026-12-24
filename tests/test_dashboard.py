"""The dashboard's files, and the server and Docker figures it shows."""

import json

import httpx
import pytest

from src.admin import docker, host
from src.config import settings
from tests.test_admin_panel import KEY, A

SECRET = "REDIS_PASSWORD=hunter2"


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", KEY["X-Admin-Key"])
    monkeypatch.setattr(host, "_cpu_percent", None)


# ── The files ─────────────────────────────────────────────────────────────────


async def test_the_page_runs_no_inline_script(client, monkeypatch):
    monkeypatch.setattr(settings, "supabase_url", "https://project.supabase.co/")
    for path in ("", "app.js", "dashboard.css"):
        r = await client.get(f"/internal/dashboard/{path}")
        assert r.status_code == 200, path
        policy = r.headers["Content-Security-Policy"]
        assert "script-src 'self';" in policy and "unsafe" not in policy
        assert "connect-src 'self' https://project.supabase.co;" in policy
    assert (await client.get("/internal/dashboard/../router.py")).status_code == 404


# ── The server ────────────────────────────────────────────────────────────────


@pytest.fixture
def proc(tmp_path, monkeypatch):
    (tmp_path / "stat").write_text("cpu  100 0 50 800 50 0 0 0 0 0\ncpu0 1 1 1 1 1 1 1 1 0 0\n")
    (tmp_path / "meminfo").write_text(
        "MemTotal: 4000 kB\nMemFree: 100 kB\nMemAvailable: 1000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n"
    )
    (tmp_path / "loadavg").write_text("0.50 0.40 0.30 1/200 999\n")
    (tmp_path / "uptime").write_text("86400.55 1.0\n")
    monkeypatch.setattr(host, "PROC", tmp_path)
    return tmp_path


async def test_server_figures(client, proc):
    body = (await client.get(f"{A}/server", headers=KEY)).json()
    assert (body["memory_used"], body["memory_total"]) == (3000 * 1024, 4000 * 1024)
    assert (body["load"], body["uptime_seconds"], body["history"]) == ([0.5, 0.4, 0.3], 86400, [])
    assert 0 < body["disk_used"] <= body["disk_total"]
    assert host._cpu_ticks() == (150, 1000), "waiting for the disk is not work"


async def test_without_proc_the_figures_are_unavailable(client, tmp_path, monkeypatch):
    monkeypatch.setattr(host, "PROC", tmp_path)
    r = await client.get(f"{A}/server", headers=KEY)
    assert (r.status_code, r.json()["detail"]) == (503, "server_stats_unavailable")


async def test_history_is_bounded_and_one_a_minute(client, proc, fake_redis, monkeypatch):
    monkeypatch.setattr(host, "HISTORY_SAMPLES", 3)
    await host.record(fake_redis, host.read())
    await host.record(fake_redis, host.read())
    assert len(await host.history(fake_redis)) == 1, "a second process in the same minute adds nothing"
    for _ in range(5):
        await fake_redis.delete("server:history:turn")
        await host.record(fake_redis, host.read())
    history = (await client.get(f"{A}/server", headers=KEY)).json()["history"]
    assert [s["memory"] for s in history] == [75.0] * 3


# ── Docker ────────────────────────────────────────────────────────────────────


def _docker(request: httpx.Request) -> httpx.Response:
    def stats(total: int, system: int) -> dict:
        return {"cpu_usage": {"total_usage": total}, "system_cpu_usage": system, "online_cpus": 2}

    replies = {
        "/containers/json": [
            {"Id": "aaa", "Image": "rovertools-api:1", "ImageID": "sha256:" + "1" * 64},
            {"Id": "bbb", "Image": "redis:8", "ImageID": "sha256:" + "2" * 64},
            {"Id": "gone", "Image": "x", "ImageID": "x"},
        ],
        "/containers/aaa/json": {
            "Name": "/app-api-1", "RestartCount": 2, "Config": {"Env": [SECRET]},
            "State": {"Status": "running", "StartedAt": "2026-12-01T10:00:00.123456789Z", "Health": {"Status": "healthy"}},
        },
        "/containers/aaa/stats": {
            "cpu_stats": stats(300, 2000), "precpu_stats": stats(100, 1000),
            "memory_stats": {"usage": 500, "stats": {"inactive_file": 100}},
        },
        "/containers/bbb/json": {
            "Name": "/app-redis-1", "RestartCount": 0, "Config": {"Cmd": [SECRET]},
            "State": {"Status": "exited", "StartedAt": "2026-12-01T10:00:00Z"},
        },
        "/images/json": [
            {"Id": "sha256:" + "1" * 64, "RepoTags": ["rovertools-api:1"], "Size": 10, "Created": 5},
            {"Id": "sha256:" + "3" * 64, "RepoTags": None, "Size": 20, "Created": 9},
        ],
    }
    body = replies.get(request.url.path)
    return httpx.Response(404 if body is None else 200, text=json.dumps(body))


async def test_containers_and_images(client, monkeypatch):
    monkeypatch.setattr(settings, "docker_api_url", "http://docker")
    monkeypatch.setattr(
        docker, "_client", lambda: httpx.AsyncClient(base_url="http://docker", transport=httpx.MockTransport(_docker))
    )
    r = await client.get(f"{A}/docker", headers=KEY)
    assert SECRET not in r.text, "a container's environment stays on the server"
    api, redis = r.json()["containers"]
    assert (api["name"], api["health"], api["restarts"]) == ("app-api-1", "healthy", 2)
    assert (api["cpu_percent"], api["memory_bytes"]) == (40.0, 400)
    assert (redis["state"], redis["cpu_percent"], redis["started_at"]) == ("exited", None, None)
    assert [(i["tags"], i["in_use"]) for i in r.json()["images"]] == [([], False), (["rovertools-api:1"], True)]


async def test_docker_off_or_down(client, monkeypatch):
    monkeypatch.setattr(settings, "docker_api_url", "")
    assert (await client.get(f"{A}/docker", headers=KEY)).json()["detail"] == "docker_not_set_up"
    monkeypatch.setattr(settings, "docker_api_url", "http://127.0.0.1:9")
    assert (await client.get(f"{A}/docker", headers=KEY)).json()["detail"] == "docker_unreachable"
