"""The one answer to "what may this account do?".

Its own override first, then its plan, then the server's setting. Every check asks
here, so a plan, a gift and a changed default all take effect everywhere at once.

The app is open source, so a limit only holds where this service enforces it.
"""

import time
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import operating_settings
from src.accounts.models import AccountOverride, Plan
from src.auth.models import Profile

FREE = "free"
PER_ACCOUNT = tuple(k for k, s in operating_settings.REGISTRY.items() if s.per_account)

_DAY_MS = 24 * 3600 * 1000
# Pushes ask this every time. A change is announced, so the age only matters when
# that announcement is lost.
_CACHE_SECONDS = 30
_CACHE_MAX = 10_000


@dataclass(frozen=True)
class Standing:
    plan: str
    plan_name: str
    # When the paid period ends or ended, and whether the plan is running on grace.
    plan_until: int | None
    in_grace: bool
    limits: dict[str, int]


@dataclass(frozen=True)
class _Own:
    """What is stored for one account, before server settings are applied, so that a
    changed setting is felt without waiting for this cache."""

    plan: str
    plan_name: str
    plan_until: int | None
    plan_limits: dict[str, int]
    overrides: dict[str, tuple[int, int | None]]


_cache: dict[str, tuple[float, _Own]] = {}


def forget(user_id: str | None = None) -> None:
    if user_id is None:
        _cache.clear()
    else:
        _cache.pop(user_id, None)


async def _load(db: AsyncSession, user_id: str) -> _Own:
    hit = _cache.get(user_id)
    if hit and time.monotonic() - hit[0] < _CACHE_SECONDS:
        return hit[1]
    uid = uuid.UUID(user_id)
    # One query: this can be the first thing a push asks the database.
    rows = (
        await db.execute(
            select(
                Profile.plan_key, Profile.plan_until, Plan.name, Plan.limits,
                AccountOverride.key, AccountOverride.value, AccountOverride.expires_at,
            )
            .outerjoin(Plan, Plan.key == Profile.plan_key)
            .outerjoin(AccountOverride, AccountOverride.user_id == Profile.id)
            .where(Profile.id == uid)
        )
    ).all()
    if not rows:
        return _Own(FREE, "Free", None, {}, {})  # no profile yet, so nothing to remember
    first = rows[0]
    own = _Own(
        plan=first[0], plan_until=first[1], plan_name=first[2] or first[0], plan_limits=first[3] or {},
        overrides={r[4]: (r[5], r[6]) for r in rows if r[4] is not None},
    )
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[user_id] = (time.monotonic(), own)
    return own


async def standing(db: AsyncSession, user_id: str) -> Standing:
    own = await _load(db, user_id)
    now = int(time.time() * 1000)
    ended = own.plan_until is not None and own.plan_until < now
    grace_over = (
        own.plan_until is not None
        and own.plan_until + operating_settings.get_int("plan_grace_days") * _DAY_MS < now
    )
    limits = {}
    for key in PER_ACCOUNT:
        value, expires_at = own.overrides.get(key, (None, None))
        if value is not None and (expires_at is None or expires_at > now):
            limits[key] = value
        elif not grace_over and key in own.plan_limits:
            limits[key] = own.plan_limits[key]
        else:
            limits[key] = operating_settings.get_int(key)
    return Standing(
        plan=FREE if grace_over else own.plan,
        plan_name="Free" if grace_over else own.plan_name,
        plan_until=own.plan_until,
        in_grace=ended and not grace_over,
        limits=limits,
    )


async def limit(db: AsyncSession, user_id: str, key: str) -> int:
    return (await standing(db, user_id)).limits[key]
