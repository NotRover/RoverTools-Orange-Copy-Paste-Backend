import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from src import background, realtime, operating_settings
from src.sync import sql as _sync_sql  # noqa: F401 - registers the functions for create_all
from src.api.v1 import router as v1_router
from src.admin import host
from src.admin.router import discovery_router, probe_router
from src.config import settings
from src.limiter import limiter
from src.logs import setup_logging
from src.middleware import BodySizeLimitMiddleware, RequestLogMiddleware, SecurityHeadersMiddleware
from src.redis_client import close_redis_pool, get_redis_pool
from src.tracing import service as tracing
from src.web.router import dashboard, router as web_router
from src.version import SERVICE_VERSION


setup_logging(settings.log_level)

# ── OpenAPI tag descriptions ────────────────────────────────────────────────────
OPENAPI_TAGS = [
    {"name": "auth", "description": "Profile bootstrap, device registration, and E2E public-key storage. "
     "Identity itself (signup/login/refresh/verify/reset) is handled by Supabase Auth."},
    {"name": "sync", "description": "Encrypted clipboard/note entry push & pull with last-write-wins and a "
     "per-device cursor. Deletes are tombstones (push with `deleted_at`)."},
    {"name": "settings", "description": "Encrypted per-user settings blob with last-write-wins."},
    {"name": "blobs", "description": "Presigned S3/R2 upload & download URLs for large attachments, with quota."},
    {"name": "spaces", "description": "Shared groups (called spaces in every route and field): realtime encrypted clipboard/note sharing between users, "
     "with invite codes and per-member Group Key distribution."},
    {"name": "invites", "description": "Addressed group invites: persistent, per-email invitations with accept/decline/"
     "revoke and live `invite:*` notifications — the in-app counterpart to bearer invite codes."},
    {"name": "announcements", "description": "Server-authored messages to users - the one thing here that is not "
     "ciphertext, because it is the service's own words. Read by the client's notification centre."},
    {"name": "realtime", "description": "WebSocket `/ws` fan-out of sync/presence/sharing events. Not part of the "
     "OpenAPI HTTP schema; see the API reference doc for the event contract."},
    {"name": "ops", "description": "Unversioned infrastructure probes: `/internal/healthz` (public) and "
     "`/internal/metrics` (Prometheus, admin key), plus the public discovery route "
     "`/.well-known/orange-copy-paste.json`."},
    {"name": "admin", "description": "Versioned management API under `/internal/v1` (named admins, or `X-Admin-Key`): "
     "users, plans, settings, the audit log, traces and stats."},
    {"name": "keys", "description": "An account's public identity, and its own pins and settings, sealed by the app."},
    {"name": "account", "description": "The caller's plan, and the server settings the app should follow."},
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await get_redis_pool()
    stop = asyncio.Event()
    pubsub_task = asyncio.create_task(realtime.start_listener(settings.redis_url))
    maintenance_task = asyncio.create_task(background.run_maintenance(stop))
    trace_task = asyncio.create_task(tracing.run_flusher(stop))
    config_task = asyncio.create_task(operating_settings.run_refresher(stop))
    sampler_task = asyncio.create_task(host.run_sampler(stop))
    try:
        yield
    finally:
        stop.set()
        for task in (pubsub_task, maintenance_task, trace_task, config_task, sampler_task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await close_redis_pool()


app = FastAPI(
    title="Orange Copy Paste API",
    version=SERVICE_VERSION,
    description=(
        "Smart Clipboard backend — cloud sync, realtime sharing, E2E encryption "
        "(Supabase Auth + Postgres).\n\n"
        "**Versioning:** product endpoints live under `/api/v1` (client) and `/internal/v1` "
        "(admin). Infra probes `/internal/healthz` and `/internal/metrics` are intentionally "
        "unversioned. Every response carries an `X-API-Version` header."
    ),
    openapi_tags=OPENAPI_TAGS,
    lifespan=lifespan,
    # `None` removes the route entirely, so these 404 unless DOCS_ENABLED=true.
    docs_url="/api/docs" if settings.docs_enabled else None,
    redoc_url="/api/redoc" if settings.docs_enabled else None,
    openapi_url="/api/openapi.json" if settings.docs_enabled else None,
)


async def _handle_rate_limit(request: Request, exc: Exception) -> Response:
    if isinstance(exc, RateLimitExceeded):
        return _rate_limit_exceeded_handler(request, exc)
    return Response(status_code=429)


# ── Rate limiting ─────────────────────────────────────────────────────────────
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _handle_rate_limit)
app.add_middleware(SlowAPIMiddleware)

# ── Security headers ──────────────────────────────────────────────────────────
app.add_middleware(SecurityHeadersMiddleware)

# ── Request body ceiling ──────────────────────────────────────────────────────
# Added after the security headers and before CORS, which puts it *outside* both
# in the call order: the point is to refuse before anything reads the body, and
# CORS still wraps it so the 413 carries the headers a browser needs.
app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)

# ── CORS ──────────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Request log ───────────────────────────────────────────────────────────────
# Added last, so it is outermost and sees every refusal the others make.
app.add_middleware(RequestLogMiddleware)

# ── Versioned API (/api/v1 and /internal/v1) ───────────────────────────────────
app.include_router(v1_router)

# ── WebSocket ─────────────────────────────────────────────────────────────────
app.include_router(realtime.router)

# ── Human-facing pages (unversioned: people paste these links) ──────────────────
app.include_router(web_router)
# Under /internal, so whatever keeps the admin API off the internet keeps this off it too.
app.mount("/internal/dashboard", dashboard)

# ── Internal: unversioned probes ──────────────────────────
app.include_router(probe_router)
app.include_router(discovery_router)
