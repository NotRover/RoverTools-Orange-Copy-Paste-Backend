"""How busy the server is: CPU, memory, disk, load and uptime, with a day of history.

Read from inside the API container with no host mounts. Docker does not give a container
its own `/proc/stat`, `/proc/meminfo`, `/proc/loadavg` or `/proc/uptime`, so they describe
the whole machine, and `/` in a container reports the disk that Docker stores its data on.

One process adds a sample to a Redis list each minute. The list has a fixed length, and
lives in Redis so that a deploy, which replaces this process, keeps it.
"""

import asyncio
import json
import logging
import os
import shutil
import time
from pathlib import Path

from redis.asyncio import Redis

from src.admin.schemas_v1 import ServerOut, ServerSample
from src.redis_client import get_redis_pool

logger = logging.getLogger(__name__)

PROC = Path("/proc")
SAMPLE_SECONDS = 60
HISTORY_SAMPLES = 24 * 60
_HISTORY_KEY = "server:history"

# Share of CPU time in use over the last sample. None until the first one is done.
_cpu_percent: float | None = None


def _percent(used: float, total: float) -> float:
    return round(100 * used / total, 1) if total else 0.0


def _cpu_ticks() -> tuple[int, int]:
    """(busy, total) since the machine started."""
    ticks = [int(n) for n in (PROC / "stat").read_text().splitlines()[0].split()[1:9]]
    idle = ticks[3] + ticks[4]  # idle, and waiting for the disk
    return sum(ticks) - idle, sum(ticks)


def _memory() -> dict[str, int]:
    lines = (line.split() for line in (PROC / "meminfo").read_text().splitlines())
    return {parts[0].rstrip(":"): int(parts[1]) * 1024 for parts in lines}


def read() -> ServerOut:
    """Now, without history. Raises OSError where there is no Linux `/proc`."""
    memory, disk = _memory(), shutil.disk_usage("/")
    return ServerOut(
        cpu_percent=_cpu_percent,
        cpu_count=os.cpu_count() or 1,
        memory_used=memory["MemTotal"] - memory["MemAvailable"],
        memory_total=memory["MemTotal"],
        swap_used=memory["SwapTotal"] - memory["SwapFree"],
        swap_total=memory["SwapTotal"],
        disk_used=disk.used,
        # As `df` counts it: without the blocks only root may use.
        disk_total=disk.used + disk.free,
        load=[float(n) for n in (PROC / "loadavg").read_text().split()[:3]],
        uptime_seconds=int(float((PROC / "uptime").read_text().split()[0])),
        history=[],
    )


async def record(redis: Redis, now: ServerOut) -> None:
    # One sample a minute, however many processes serve the API.
    if not await redis.set(f"{_HISTORY_KEY}:turn", "1", nx=True, ex=SAMPLE_SECONDS - 5):
        return
    sample = ServerSample(
        at=int(time.time() * 1000),
        cpu=now.cpu_percent or 0.0,
        memory=_percent(now.memory_used, now.memory_total),
        disk=_percent(now.disk_used, now.disk_total),
    )
    pipe = redis.pipeline(transaction=False)
    pipe.rpush(_HISTORY_KEY, sample.model_dump_json())
    pipe.ltrim(_HISTORY_KEY, -HISTORY_SAMPLES, -1)
    await pipe.execute()


async def history(redis: Redis) -> list[ServerSample]:
    # `execute_command` because redis-py types `lrange` as maybe not awaitable.
    rows = await redis.execute_command("LRANGE", _HISTORY_KEY, 0, -1)
    return [ServerSample(**json.loads(row)) for row in rows]


async def run_sampler(stop: asyncio.Event) -> None:
    global _cpu_percent
    try:
        busy, total = _cpu_ticks()
    except OSError:
        logger.info("no /proc here, so server stats are off")
        return
    while not stop.is_set():
        await asyncio.sleep(SAMPLE_SECONDS)
        try:
            now_busy, now_total = _cpu_ticks()
            _cpu_percent = _percent(now_busy - busy, now_total - total)
            busy, total = now_busy, now_total
            await record(await get_redis_pool(), read())
        except Exception:
            logger.exception("could not record a server sample")
