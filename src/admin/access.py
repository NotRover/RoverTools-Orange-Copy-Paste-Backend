"""Who may use the admin API, and the record of what they did.

Two ways in:

- **An admin**: someone Cloudflare Access signed in, with an email in `ADMIN_EMAILS`. This
  is how the dashboard gets in (`cloudflare.py` checks the token). Everyone on that list
  may do everything, unless the Admins screen gives them a smaller role.
- **The shared `X-Admin-Key`**: for scripts on the box. It names nobody, so once Cloudflare
  Access is set up it can only read.

Roles add up: `view` reads, `support` also helps one account, `operate` also changes
plans, settings and other admins, and deletes.
"""

import hmac
import logging
import time
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import Depends, Header, HTTPException, Request, status
from limits import parse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.models import AdminAudit, AdminUser
from src.admin import cloudflare
from src.config import settings
from src.database import get_db
from src.dependencies import get_redis
from src.limiter import client_ip, limiter

logger = logging.getLogger(__name__)

type Role = Literal["view", "support", "operate"]
_RANK: dict[str, int] = {"view": 1, "support": 2, "operate": 3}

ADMIN_RATE_LIMIT = "60/minute"
ADMIN_MAX_FAILURES = 10
ADMIN_FAILURE_WINDOW_SECONDS = 15 * 60
_admin_limit = parse(ADMIN_RATE_LIMIT)


@dataclass(frozen=True)
class Actor:
    name: str
    role: str
    id: uuid.UUID | None = None


def admin_id(email: str) -> uuid.UUID:
    """An admin's row in `admin_users`, which keeps their name and role. Made from the
    email, so nobody has to look an id up."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"admin:{email.strip().lower()}")


def _failure_key(ip: str) -> str:
    return f"adminfail:{ip}"


def _refused(detail: str) -> HTTPException:
    logger.warning("admin access refused", extra={"fields": {"reason": detail}})
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def _refuse(redis: Redis, key: str, detail: str) -> HTTPException:
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.incr(key)
        pipe.expire(key, ADMIN_FAILURE_WINDOW_SECONDS)
        await pipe.execute()
    except RedisError as exc:
        logger.warning("could not record a failed admin attempt: %s", exc)
    return _refused(detail)


async def _identify(request: Request, x_admin_key: str | None, db: AsyncSession, redis: Redis) -> Actor:
    if limiter.enabled and not limiter.limiter.hit(_admin_limit, "admin", client_ip(request)):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="too_many_requests")
    # A Cloudflare sign-in cannot be guessed (its token is signed), so it is never locked out
    # and its refusals do not count. Only the shared key can be guessed.
    assertion = request.headers.get("cf-access-jwt-assertion")
    if assertion:
        email = await cloudflare.verified_email(assertion)
        if email is None:
            raise _refused("access_required")
        if email not in settings.admin_email_list:
            raise _refused("email_not_allowed")
        uid = admin_id(email)
        row = await db.get(AdminUser, uid)
        return Actor(row.name if row else email, row.role if row else "operate", uid)

    key = _failure_key(client_ip(request))
    try:
        failures = int(await redis.get(key) or 0)
    except (RedisError, ValueError):
        failures = 0  # the counter is a brake, not the lock; the check still runs
    if failures >= ADMIN_MAX_FAILURES:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="too_many_failures")
    if not settings.admin_api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The admin key is disabled (ADMIN_API_KEY not set)",
        )
    # Constant-time: `!=` returns at the first differing byte, which leaks how much of
    # a guess was right.
    if x_admin_key is None or not hmac.compare_digest(x_admin_key.encode(), settings.admin_api_key.encode()):
        raise await _refuse(redis, key, "Invalid admin key")
    return Actor("shared key", "view" if cloudflare.set_up() else "operate")


def require(role: Role, audit_as: str | None = None) -> Callable[..., Coroutine[Any, Any, Actor]]:
    """A dependency that lets `role` and above through. `audit_as` records the request
    itself, for routes with no before and after to keep."""

    async def dependency(
        request: Request,
        x_admin_key: Annotated[str | None, Header(alias="X-Admin-Key")] = None,
        db: AsyncSession = Depends(get_db),
        redis: Redis = Depends(get_redis),
    ) -> Actor:
        actor = await _identify(request, x_admin_key, db, redis)
        if _RANK[actor.role] < _RANK[role]:
            detail = "named_admin_required" if actor.id is None else "role_too_low"
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
        if audit_as:
            target = next(iter(request.path_params.values()), None)
            audit(db, actor, audit_as, str(target) if target is not None else None)
            await db.commit()
        return actor

    return dependency


def audit(
    db: AsyncSession,
    actor: Actor,
    action: str,
    target: str | None = None,
    reason: str | None = None,
    before: dict | None = None,
    after: dict | None = None,
) -> None:
    """Add the record to the caller's transaction, so the change and the record of it
    are saved together or not at all."""
    db.add(
        AdminAudit(
            at=int(time.time() * 1000), actor=actor.name, actor_id=actor.id, action=action,
            target=target[:128] if target else None, reason=reason, before=before, after=after,
        )
    )
    logger.info("admin action", extra={"fields": {"actor": actor.name, "action": action, "target": target}})
