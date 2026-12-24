"""Containers and images on the server, read-only.

Asks the Docker socket proxy (`dockerproxy` in `docker-compose.prod.yml`), never the
socket. Docker's description of a container includes its environment, secrets and all, so
only the fields named here leave this module.
"""

import asyncio
from datetime import datetime
from typing import Any

import httpx
from fastapi import HTTPException, status

from src.admin.schemas_v1 import ContainerOut, DockerOut, ImageOut
from src.config import settings


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=settings.docker_api_url, timeout=10)


async def _get(client: httpx.AsyncClient, path: str, **params: str) -> Any:
    response = await client.get(path, params=params)
    response.raise_for_status()
    return response.json()


def _cpu_percent(stats: dict) -> float | None:
    """As `docker stats` shows it: 100 is one whole core."""
    now, before = stats["cpu_stats"], stats["precpu_stats"]
    if "system_cpu_usage" not in now or "system_cpu_usage" not in before:
        return None  # it has only just started
    used = now["cpu_usage"]["total_usage"] - before["cpu_usage"]["total_usage"]
    system = now["system_cpu_usage"] - before["system_cpu_usage"]
    return round(100 * used / system * now.get("online_cpus", 1), 1) if system > 0 else None


def _memory_bytes(stats: dict) -> int | None:
    """Without the file cache, which the kernel gives back when it is needed."""
    memory = stats["memory_stats"]
    if "usage" not in memory:
        return None
    return memory["usage"] - memory.get("stats", {}).get("inactive_file", 0)


async def _container(client: httpx.AsyncClient, row: dict) -> ContainerOut | None:
    try:
        about = await _get(client, f"/containers/{row['Id']}/json")
        running = about["State"]["Status"] == "running"
        stats = await _get(client, f"/containers/{row['Id']}/stats", stream="false") if running else None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == status.HTTP_404_NOT_FOUND:
            return None  # removed since we listed it
        raise
    state = about["State"]
    return ContainerOut(
        name=about["Name"].lstrip("/"),
        image=row["Image"],
        state=state["Status"],
        health=(state.get("Health") or {}).get("Status"),
        restarts=about["RestartCount"],
        started_at=int(datetime.fromisoformat(state["StartedAt"]).timestamp() * 1000) if running else None,
        cpu_percent=_cpu_percent(stats) if stats else None,
        memory_bytes=_memory_bytes(stats) if stats else None,
    )


async def overview() -> DockerOut:
    if not settings.docker_api_url:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="docker_not_set_up")
    try:
        async with _client() as client:
            rows, images = await asyncio.gather(
                _get(client, "/containers/json", all="1"), _get(client, "/images/json")
            )
            containers = await asyncio.gather(*(_container(client, row) for row in rows))
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="docker_unreachable") from exc
    used = {row["ImageID"] for row in rows}
    return DockerOut(
        containers=sorted((c for c in containers if c), key=lambda c: c.name),
        images=[
            ImageOut(
                id=image["Id"].removeprefix("sha256:")[:12], tags=image.get("RepoTags") or [],
                size_bytes=image["Size"], created_at=image["Created"] * 1000, in_use=image["Id"] in used,
            )
            for image in sorted(images, key=lambda i: i["Created"], reverse=True)
        ],
    )
