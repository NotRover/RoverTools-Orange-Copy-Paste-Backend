"""The admin API, under `/internal/v1`. Users, plans, settings, admins, the audit log and
sync health are in `panel_v1.py`; stats, email and announcements are here.

`access.py` decides who gets in. Every route is rate limited per client IP, and ten failed
attempts from one IP lock it out for 15 minutes. In production Caddy lets these through only
for the dashboard's Cloudflare tunnel, and without `X-Admin-Key`.
"""

import logging

from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin import panel_v1, service
from src.admin.access import require
from src.announcements import router_v1 as announcements_router
from src.announcements.schemas_v1 import AnnouncementCreateResponse, SentAnnouncement
from src.admin.schemas_v1 import (
    EmailConfigResponse,
    EmailTestRequest,
    EmailTestResponse,
    StatsResponse,
)
from src import email
from src.config import settings
from src.database import get_db
from src.dependencies import get_redis
from src.version import INTERNAL_VERSIONED_PREFIX

logger = logging.getLogger(__name__)

router = APIRouter(prefix=INTERNAL_VERSIONED_PREFIX, tags=["admin"])


# ── JSON stats ─────────────────────────────────────────────────────────────────


@router.get("/stats", response_model=StatsResponse, dependencies=[Depends(require("view"))])
async def stats(db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis)) -> StatsResponse:
    """Aggregate service statistics as JSON.

    Requires: an admin. Same underlying data as ``/internal/metrics`` but
    structured for dashboards and ad-hoc inspection.
    """
    return await service.get_stats(db, redis)


# ── Email ──────────────────────────────────────────────────────────────────────
#
# Invite delivery is best-effort and failures are swallowed (see
# `email.send_sharing_invite`), so from the outside a misconfigured provider
# looks exactly like a working one. These two routes are the way to tell.


@router.get("/admin/email", response_model=EmailConfigResponse, dependencies=[Depends(require("view"))])
async def email_config() -> EmailConfigResponse:
    """Report the mail provider this deployment would use and whether its
    credentials are present. No secret is returned.

    Requires: an admin.
    """
    return EmailConfigResponse(**email.describe_config())


@router.post("/admin/email/test", response_model=EmailTestResponse, dependencies=[Depends(require("operate", "email.test"))])
async def email_test(body: EmailTestRequest) -> EmailTestResponse:
    """Send a test message to one address and report what happened. Runs in a
    threadpool because both send paths are synchronous.

    Requires: an admin.
    """
    provider = settings.email_provider.lower()
    try:
        await run_in_threadpool(email.send_test_email, body.to)
    except Exception as exc:
        logger.warning("admin email test failed: %s", exc)
        return EmailTestResponse(sent=False, provider=provider, error=f"{type(exc).__name__}: {exc}")
    return EmailTestResponse(sent=True, provider=provider)


# ── Announcements ──────────────────────────────────────────────────────────────
#
# The handlers live in ``src/announcements/router_v1.py`` next to the rest of that
# domain; only the mounting is here, because posting an announcement is an admin
# act and belongs behind the admin key.

router.add_api_route(
    "/admin/announcements",
    announcements_router.list_sent,
    methods=["GET"],
    response_model=list[SentAnnouncement],
    dependencies=[Depends(require("view"))],
    tags=["admin"],
)
router.add_api_route(
    "/admin/announcements",
    announcements_router.create_announcement,
    methods=["POST"],
    response_model=AnnouncementCreateResponse,
    dependencies=[Depends(require("operate", "announcement.create"))],
    tags=["admin"],
)
router.add_api_route(
    "/admin/announcements/{announcement_id}",
    announcements_router.delete_announcement,
    methods=["DELETE"],
    dependencies=[Depends(require("operate", "announcement.delete"))],
    tags=["admin"],
)
router.include_router(panel_v1.router, prefix="/admin")
