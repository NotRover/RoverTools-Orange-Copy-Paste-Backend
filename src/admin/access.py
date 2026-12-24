"""Who may use the admin API, and the record of what they did.

Two ways in:

- **A named admin**: a Google sign-in through Supabase, with an email in `ADMIN_EMAILS`
  and a second factor (`aal2` in the token), whose id is in `admin_users`. This is what
  the dashboard uses. A password sign-in to the same account is refused, so there is no
  password to guess. The second factor counts for `ADMIN_SESSION_SECONDS`, however often
  the token is refreshed, so a stolen session ends by itself.
- **The shared `X-Admin-Key`**: for machines such as the metrics reader. It names
  nobody, so once one named admin exists it can only read.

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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.models import AdminAudit, AdminUser
from src.auth.tokens import verify_supabase_token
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
ADMIN_SESSION_SECONDS = 12 * 3600
_admin_limit = parse(ADMIN_RATE_LIMIT)


@dataclass(frozen=True)
class Actor:
    name: str
    role: str
    id: uuid.UUID | None = None


def _failure_key(ip: str) -> str:
    return f"adminfail:{ip}"


async def _refuse(redis: Redis, key: str, detail: str) -> HTTPException:
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.incr(key)
        pipe.expire(key, ADMIN_FAILURE_WINDOW_SECONDS)
        await pipe.execute()
    except RedisError as exc:
        logger.warning("could not record a failed admin attempt: %s", exc)
    logger.warning("admin access refused", extra={"fields": {"reason": detail}})
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def _identify(
    request: Request, x_admin_key: str | None, authorization: str | None, db: AsyncSession, redis: Redis
) -> Actor:
    if limiter.enabled and not limiter.limiter.hit(_admin_limit, "admin", client_ip(request)):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Rate limit exceeded")
    key = _failure_key(client_ip(request))
    try:
        failures = int(await redis.get(key) or 0)
    except (RedisError, ValueError):
        failures = 0  # the counter is a brake, not the lock; the check still runs
    if failures >= ADMIN_MAX_FAILURES:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many failed attempts")

    if authorization and authorization.lower().startswith("bearer "):
        claims = await verify_supabase_token(authorization[7:])
        # Supabase signs how the session began into the token, and a refresh keeps it.
        methods = {m["method"]: m.get("timestamp", 0) for m in claims.get("amr") or []}
        if "oauth" not in methods:
            raise await _refuse(redis, key, "google_required")
        if str(claims.get("email", "")).lower() not in settings.admin_email_list:
            raise await _refuse(redis, key, "email_not_allowed")
        admin = None
        try:
            admin = await db.get(AdminUser, uuid.UUID(str(claims.get("sub"))))
        except ValueError:
            pass
        if admin is None:
            raise await _refuse(redis, key, "not_an_admin")
        if claims.get("aal") != "aal2" or methods.get("totp", 0) < time.time() - ADMIN_SESSION_SECONDS:
            raise await _refuse(redis, key, "second_factor_required")
        return Actor(admin.name, admin.role, admin.user_id)

    if not settings.admin_api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The admin key is disabled (ADMIN_API_KEY not set)",
        )
    # Constant-time: `!=` returns at the first differing byte, which leaks how much of
    # a guess was right.
    if x_admin_key is None or not hmac.compare_digest(x_admin_key.encode(), settings.admin_api_key.encode()):
        raise await _refuse(redis, key, "Invalid admin key")
    named = await db.scalar(select(AdminUser.user_id).limit(1))
    return Actor("shared key", "operate" if named is None else "view")


def require(role: Role, audit_as: str | None = None) -> Callable[..., Coroutine[Any, Any, Actor]]:
    """A dependency that lets `role` and above through. `audit_as` records the request
    itself, for routes with no before and after to keep."""

    async def dependency(
        request: Request,
        x_admin_key: Annotated[str | None, Header(alias="X-Admin-Key")] = None,
        authorization: Annotated[str | None, Header()] = None,
        db: AsyncSession = Depends(get_db),
        redis: Redis = Depends(get_redis),
    ) -> Actor:
        actor = await _identify(request, x_admin_key, authorization, db, redis)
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
