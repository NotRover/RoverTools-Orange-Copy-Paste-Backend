"""deploy/alarms.py: what it posts, and when it stays quiet."""

import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("alarms", Path(__file__).parent.parent / "deploy/alarms.py")
assert spec and spec.loader
alarms = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alarms)


@pytest.fixture
def state() -> dict:
    return {"open": {}, "strikes": {}, "restarts": {}}


@pytest.fixture
def posts(monkeypatch) -> list:
    sent = []
    monkeypatch.setattr(alarms, "post", lambda webhook, colour, title: sent.append((colour, title)) or True)
    return sent


def test_a_number_is_posted_once_and_does_not_flap(state, posts, monkeypatch):
    for disk in (79, 81, 82, 78, 91, 86, 84, 74):
        monkeypatch.setattr(alarms, "percentages", lambda disk=disk: {"disk": disk})
        alarms.tell(state, alarms.check_numbers(state), "x")
    assert posts == [
        (alarms.AMBER, "Disk is at 81%"),
        (alarms.RED, "Disk is at 91%"),
        (alarms.AMBER, "Disk is at 84%"),
        (alarms.GREEN, "Over: disk"),
    ]


def test_the_numbers_come_from_proc(tmp_path, monkeypatch):
    (tmp_path / "meminfo").write_text("MemTotal: 100 kB\nMemAvailable: 25 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    (tmp_path / "loadavg").write_text("9.0 9.0 3.0 1/1 1\n")
    monkeypatch.setattr(alarms, "PROC", tmp_path)
    monkeypatch.setattr(alarms.os, "cpu_count", lambda: 2)
    found = alarms.percentages()
    assert (found["memory"], found["swap"], found["load"]) == (75, 0, 150)


def test_containers(state, monkeypatch):
    def about(service: str, status: str, restarts: int, health: str | None = None) -> dict:
        return {
            "Config": {"Labels": {"com.docker.compose.service": service}, "Env": ["SECRET=1"]},
            "State": {"Status": status, **({"Health": {"Status": health}} if health else {})},
            "RestartCount": restarts,
        }

    running = [about("api", "running", 3, "unhealthy"), about("redis", "exited", 0)]

    def run(*command: str) -> str:
        if command[1] == "inspect":
            return json.dumps(running)
        return "a b" if "ps" in command else "api\nredis\ncaddy\n"

    monkeypatch.setattr(alarms, "run", run)
    state["restarts"] = {"api": 2}
    found = alarms.check_containers(state)
    assert set(found) == {"container:api", "container:redis", "container:caddy", "restart:api"}
    assert "SECRET" not in str(found)
    assert "restart:api" not in alarms.check_containers(state), "one restart is one message"


def test_a_container_must_be_down_twice(state, posts):
    down = {"container:api": (alarms.RED, "api is exited")}
    alarms.tell(state, down, "x")
    alarms.tell(state, {}, "x")
    alarms.tell(state, down, "x")
    assert posts == [], "a deploy that takes a moment is not an alarm"
    alarms.tell(state, down, "x")
    alarms.tell(state, down, "x")
    assert posts == [(alarms.RED, "api is exited")]


def test_a_failed_post_is_sent_again(state, monkeypatch):
    answers = [False, True]
    monkeypatch.setattr(alarms, "post", lambda *a: answers.pop(0))
    for _ in range(3):
        alarms.tell(state, {"disk": (alarms.RED, "Disk is at 95%")}, "x")
    assert answers == [] and state["open"] == {"disk": alarms.RED}


def test_a_broken_check_and_a_missing_address_are_alarms(state, tmp_path, monkeypatch):
    def broken(*_):
        raise FileNotFoundError

    monkeypatch.setattr(alarms, "APP", tmp_path)
    monkeypatch.setattr(alarms, "percentages", dict)
    monkeypatch.setattr(alarms, "run", broken)
    (tmp_path / ".env").write_text("PUBLIC_BASE_URL=https://old\nPUBLIC_BASE_URL=\n")
    found = alarms.look(state)
    assert set(found) == {"check_containers", "api"}
    assert "PUBLIC_BASE_URL" in found["api"][1]


def test_the_api_answer_is_read_and_not_just_its_status(state, tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(alarms, "APP", tmp_path)
    (tmp_path / ".env").write_text('PUBLIC_BASE_URL="https://api.test/"\n')
    for body, bad in (('{"status": "ok"}', False), ('{"status": "degraded", "db": "error", "redis": "ok"}', True), ("<html>", True)):
        monkeypatch.setattr(alarms.urllib.request, "urlopen", lambda url, timeout, body=body: io.BytesIO(body.encode()))
        assert bool(alarms.check_api(state)) is bad, body
