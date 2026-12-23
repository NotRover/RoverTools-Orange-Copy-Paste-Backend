"""Infrastructure probes and the discovery route.

Two routers without a version, on purpose (see ``src/version.py``):

* ``probe_router`` — **unversioned** infra endpoints under ``/internal``:
    - ``GET /internal/healthz``  liveness/readiness (public, no auth)
    - ``GET /internal/metrics``  Prometheus text (requires ``X-Admin-Key``)
  These paths are hardcoded by load balancers and metric scrapers, so they stay
  stable across API version bumps.

* ``discovery_router`` - **unversioned** public discovery route:
    - ``GET /.well-known/orange-copy-paste.json``  API version and the public
      Supabase settings a self-hosted desktop app needs (no auth)
  The app fetches it from the server URL alone, before it knows any version.

The versioned admin API is in ``router_v1.py``.
"""


from fastapi import APIRouter, Depends, Response
from fastapi.responses import PlainTextResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin import service
from src.admin.access import require
from src.admin.schemas import (
    DiscoveryResponse,
    HealthResponse,
)
from src import metrics as service_metrics
from src import realtime, operating_settings
from src.config import settings
from src.database import get_db
from src.dependencies import get_redis
from src.version import API_VERSION, SERVICE_VERSION

# Unversioned infrastructure probes.
probe_router = APIRouter(prefix="/internal", tags=["ops"])
# Unversioned public discovery. Not under /internal, which Caddy blocks.
discovery_router = APIRouter(tags=["ops"])


# ── Health (public — no admin key required) ────────────────────────────────────


@probe_router.get("/healthz", response_model=HealthResponse)
async def healthz(db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis)) -> HealthResponse:
    """Liveness/readiness probe.

    Public (no auth). Reports ``ok`` when both Postgres and Redis are reachable,
    otherwise ``degraded`` with per-dependency status. Intended for load-balancer
    health checks and orchestrator readiness gates.
    """
    db_ok = False
    redis_ok = False
    try:
        await db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        pass
    try:
        await redis.ping()
        redis_ok = True
    except Exception:
        pass
    healthy = db_ok and redis_ok
    return HealthResponse(
        status="ok" if healthy else "degraded",
        db="ok" if db_ok else "error",
        redis="ok" if redis_ok else "error",
    )


# -- Discovery (public, no auth) --------------------------------------------------


@discovery_router.get("/.well-known/orange-copy-paste.json", response_model=DiscoveryResponse)
async def discovery(response: Response) -> DiscoveryResponse:
    """Public settings a desktop app reads from a server URL.

    No auth, and no database or Redis call, so it answers while those are down.
    Every value is public: the Supabase URL and its publishable anon key, never the
    JWT secret or the service-role key. An empty string means not configured.
    Sent with ``Cache-Control: no-store`` so a proxy never serves a stale key.
    """
    response.headers["Cache-Control"] = "no-store"
    return DiscoveryResponse(
        api_version=API_VERSION,
        service_version=SERVICE_VERSION,
        supabase_url=settings.supabase_url,
        supabase_anon_key=settings.supabase_anon_key,
        reset_page_url=settings.reset_page_url,
        settings=operating_settings.public_values(),
    )


# ── Prometheus metrics ─────────────────────────────────────────────────────────


@probe_router.get(
    "/metrics",
    response_class=PlainTextResponse,
    dependencies=[Depends(require("view"))],
    include_in_schema=False,
)
async def metrics(db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis)) -> str:
    """Prometheus exposition-format metrics (text/plain).

    Requires: an admin. Excluded from the OpenAPI schema because the body
    is Prometheus text, not JSON. Scrape at ``/internal/metrics``.
    """
    stats = await service.get_stats(db, redis)
    lines: list[str] = []

    def _gauge(name: str, help_text: str, value: int | None) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        lines.append(f"{name} {value if value is not None else 0}")

    _gauge("orange_users_total", "Total profiles", stats.users_total)
    _gauge("orange_devices_total", "Total registered devices", stats.devices_total)
    _gauge("orange_devices_active_total", "Active (non-revoked) devices", stats.devices_active)
    _gauge("orange_devices_online", "Devices currently connected (Redis presence)", stats.devices_online)
    _gauge("orange_sync_entries_total", "Total sync entries", stats.entries_total)
    _gauge("orange_sync_entries_deleted_total", "Tombstoned sync entries", stats.entries_deleted)
    _gauge("orange_blobs_total", "Total blob records", stats.blobs_total)
    _gauge("orange_blobs_confirmed_total", "Confirmed (uploaded) blobs", stats.blobs_confirmed)
    _gauge("orange_storage_bytes_used", "Confirmed blob storage bytes across all users", stats.storage_bytes_used)
    if stats.redis_memory_bytes is not None:
        _gauge("orange_redis_memory_bytes", "Redis used_memory bytes", stats.redis_memory_bytes)
    # Fan-out publishes are best-effort so a committed write is not reported as a
    # 500. This is the only place that trade becomes visible.
    _gauge(
        "orange_realtime_events_dropped_total",
        "Fan-out events dropped because Redis was unreachable",
        realtime.dropped_events(),
    )

    lines.extend(service_metrics.render())
    return "\n".join(lines) + "\n"
