#!/usr/bin/env python3
"""Posts to Discord when something on the box needs a person, and again when it is over.

    python3 deploy/alarms.py        deploy.sh runs this on every poll, about every 90 seconds

It runs on the box and not in the API, so it can still speak when the API cannot. Standard
library only. Each problem is posted once: `STATE` remembers what is open. The webhook is
ALERT_DISCORD_WEBHOOK in .env; without it, alarms are only printed to the journal.

It cannot tell you that the whole box is down. Only a check from outside can
(docs/DEPLOY.md section 12).
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
STATE = Path.home() / ".local/state/rovertools-alarms.json"
PROC = Path("/proc")
COMPOSE = ["docker", "compose", "-f", str(APP / "docker-compose.prod.yml")]

AMBER, RED, GREEN = 16159744, 15158332, 3066993

# Percent in use. Load is the 15-minute average against the number of cores.
LIMITS = {"disk": (80, 90), "memory": (80, 90), "swap": (80, 90), "load": (200, 400)}
# How far below its limit a number has to fall before the alarm is over. Without this, a
# disk sitting at 80% would post all day.
SLACK = 5
# A deploy or a restart takes these down for a moment, so they must fail twice in a row.
PATIENT = ("api", "container:")

# What a check finds: {name: (colour, sentence)}. A name that is missing is fine.
Problems = dict[str, tuple[int, str]]


def env(name: str) -> str:
    """One value from .env, the last one if it is there twice."""
    value = ""
    for line in (APP / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{name}="):
            value = line.partition("=")[2].strip().strip("\"'")
    return value


def percentages() -> dict[str, float]:
    memory = {
        parts[0].rstrip(":"): int(parts[1])
        for parts in (line.split() for line in (PROC / "meminfo").read_text().splitlines())
    }
    disk = shutil.disk_usage("/")
    load = float((PROC / "loadavg").read_text().split()[2])
    return {
        "disk": 100 * disk.used / (disk.used + disk.free),
        "memory": 100 - 100 * memory["MemAvailable"] / memory["MemTotal"],
        "swap": 100 - 100 * memory["SwapFree"] / memory["SwapTotal"] if memory["SwapTotal"] else 0,
        "load": 100 * load / (os.cpu_count() or 1),
    }


def check_numbers(state: dict) -> Problems:
    found: Problems = {}
    for name, percent in percentages().items():
        amber, red = LIMITS[name]
        was = state["open"].get(name)
        if percent >= red - (SLACK if was == RED else 0):
            colour = RED
        elif percent >= amber - (SLACK if was else 0):
            colour = AMBER
        else:
            continue
        found[name] = (colour, f"{name.capitalize()} is at {percent:.0f}%")
    return found


def run(*command: str) -> str:
    return subprocess.run(command, cwd=APP, check=True, capture_output=True, text=True, timeout=20).stdout


def check_containers(state: dict) -> Problems:
    found: Problems = {}
    ids = run(*COMPOSE, "ps", "-aq").split()
    containers = {}
    for about in json.loads(run("docker", "inspect", *ids)) if ids else []:
        containers[about["Config"]["Labels"].get("com.docker.compose.service")] = about
    before, now = state["restarts"], {}
    for service in run(*COMPOSE, "config", "--services").split():
        about = containers.get(service)
        if about is None:
            found[f"container:{service}"] = (RED, f"There is no {service} container")
            continue
        status, health = about["State"]["Status"], (about["State"].get("Health") or {}).get("Status")
        if status != "running":
            found[f"container:{service}"] = (RED, f"{service} is {status}")
        elif health == "unhealthy":
            found[f"container:{service}"] = (RED, f"{service} is running but fails its health check")
        now[service] = about["RestartCount"]
        if now[service] > before.get(service, 0):
            found[f"restart:{service}"] = (AMBER, f"{service} stopped and Docker started it again")
    state["restarts"] = now
    return found


def check_api(state: dict) -> Problems:
    base = env("PUBLIC_BASE_URL").rstrip("/")
    if not base:
        return {"api": (AMBER, "PUBLIC_BASE_URL is not in .env, so the public address is not checked")}
    try:
        with urllib.request.urlopen(f"{base}/internal/healthz", timeout=10) as response:
            # It answers 200 even when the database is gone, so only the body tells.
            body = json.load(response)
    except (OSError, ValueError) as exc:
        return {"api": (RED, f"The public address does not answer ({type(exc).__name__})")}
    if body.get("status") != "ok":
        return {"api": (RED, f"The API is up, but database: {body.get('db')}, redis: {body.get('redis')}")}
    return {}


def look(state: dict) -> Problems:
    found: Problems = {}
    for check in (check_numbers, check_containers, check_api):
        try:
            found |= check(state)
        except Exception as exc:  # a check that breaks is itself worth a message
            found[check.__name__] = (RED, f"{check.__name__} failed: {type(exc).__name__}")
    return found


def post(webhook: str, colour: int, title: str) -> bool:
    print(f"alarms: {title}")
    if not webhook:
        return True
    body = {"username": "alarms", "embeds": [{
        "title": title, "color": colour, "footer": {"text": socket.gethostname()},
    }]}
    request = urllib.request.Request(
        # Discord refuses urllib's own User-Agent.
        webhook, json.dumps(body).encode(), {"Content-Type": "application/json", "User-Agent": "rovertools-alarms"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10):
            return True
    except OSError as exc:
        print(f"alarms: could not post ({type(exc).__name__}), trying again next time", file=sys.stderr)
        return False


def tell(state: dict, found: Problems, webhook: str) -> None:
    """Post what changed. A post that fails changes nothing, so the next run repeats it."""
    opened, strikes = state["open"], {}
    for name, (colour, sentence) in found.items():
        if opened.get(name) == colour:
            continue
        strikes[name] = state["strikes"].get(name, 0) + 1
        if name.startswith(PATIENT) and strikes[name] < 2:
            continue
        if post(webhook, colour, sentence):
            opened[name] = colour
    for name in [n for n in opened if n not in found]:
        if post(webhook, GREEN, f"Over: {name.replace(':', ' ')}"):
            del opened[name]
    state["strikes"] = strikes


def main() -> None:
    state = {"open": {}, "strikes": {}, "restarts": {}}
    try:
        state |= json.loads(STATE.read_text())
    except (OSError, ValueError):
        pass  # the first run, or a damaged file: start again
    tell(state, look(state), env("ALERT_DISCORD_WEBHOOK"))
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state))


if __name__ == "__main__":
    main()
