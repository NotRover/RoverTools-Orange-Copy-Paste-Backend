"""Settings an operator can change while the service runs.

Three kinds of setting, three homes:

- Secrets and addresses: the environment only (`src/config.py`). Never here, never
  returned by an API.
- Operating settings: the registry below. A value set in the environment wins and is
  locked, so a self-hoster can pin one; otherwise the `operating_settings` table;
  otherwise the default in `src/config.py`.
- Security rules, such as key derivation strength and signature checks: fixed in the
  app. Never add one here. A server that could change them could switch them off.

Every value has a type and a range, checked on write and again on read, so a bad row
falls back to the default instead of taking the service down.

Each process keeps the values in memory. A change is announced on the Redis channel
`config:settings`; a process that missed that rereads the table within
`REFRESH_SECONDS`.
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Literal

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import BigInteger, String, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from src.config import settings
from src.database import AsyncSessionLocal, Base
from src.logs import set_level

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 30
SETTINGS_CHANNEL = "config:settings"

type Value = int | bool | str

_KB, _MB, _GB = 1024, 1024**2, 1024**3


class OperatingSetting(Base):
    __tablename__ = "operating_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Value] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)


@dataclass(frozen=True)
class Setting:
    about: str
    low: int = 0
    high: int = 0
    choices: tuple[str, ...] = ()
    # Sent to the app, which would otherwise keep its own copy of the number.
    public: bool = False
    # May differ by plan or for one account (`src/accounts`).
    per_account: bool = False
    # When the field is not in `src/config.py`.
    default: Value | None = None

    def check(self, value: object) -> Value:
        if self.choices:
            if isinstance(value, str) and (value in self.choices):
                return value
            raise ValueError(f"must be one of: {', '.join(self.choices)}")
        if isinstance(self.default, bool):
            if isinstance(value, bool):
                return value
            raise ValueError("must be true or false")
        if isinstance(self.default, str):
            if isinstance(value, str) and re.fullmatch(r"|\d{1,5}\.\d{1,5}\.\d{1,5}", value):
                return value
            raise ValueError("must be a version such as 1.4.0, or empty")
        if isinstance(value, bool) or not isinstance(value, int) or not self.low <= value <= self.high:
            raise ValueError(f"must be a whole number from {self.low} to {self.high}")
        return value


def _rate(about: str, per_minute: int) -> Setting:
    return Setting(f"{about}, per account per minute", 10, 10_000, default=per_minute)


REGISTRY: dict[str, Setting] = {
    "max_entry_bytes": Setting("Largest encrypted text or note, in bytes", 64 * _KB, 2 * _MB, public=True),
    "max_entries_per_user": Setting("Items one account may keep", 100, 1_000_000, public=True, per_account=True),
    "default_blob_quota_bytes": Setting(
        "File storage for one account, in bytes", _MB, 1024 * _GB, public=True, per_account=True
    ),
    "max_blob_bytes": Setting(
        "Largest single file, in bytes", 256 * _KB, 5 * _MB, public=True, default=5 * _MB
    ),
    "push_batch": Setting("Items the app sends in one request", 1, 200, public=True, default=50),
    "receipt_seconds": Setting(
        "How long the app gathers delivery confirmations before sending them", 1, 60, public=True, default=2
    ),
    "trace_action_days": Setting("Days the action log is kept", 1, 90),
    "trace_delivery_days": Setting("Days delivery records are kept", 1, 90),
    "max_sockets_per_user": Setting("Live connections per account", 1, 64, default=8),
    "account_delete_days": Setting("Days before a deleted account is erased", 0, 30, default=7),
    "plan_grace_days": Setting("Days a plan keeps working after it ends", 0, 60, default=14),
    "log_level": Setting("Least severe line logged", choices=("debug", "info", "warning", "error")),
    "v3_enabled": Setting("Let apps use signed sharing (format 3)", public=True, default=False),
    "accept_v2_writes": Setting(
        "Accept items in the old encryption format. Turning this off stops old apps syncing", default=True
    ),
    "min_app_version": Setting("Oldest app version that may sync. Empty allows all", public=True, default=""),
    "rate_push": _rate("Push requests", 300),
    "rate_pull": _rate("Pull requests", 120),
    "rate_cursor": _rate("Cursor updates", 120),
    "rate_receipts": _rate("Delivery confirmations", 120),
    "rate_blob_upload": _rate("File uploads", 120),
    "rate_blob_download": _rate("File downloads", 300),
}

_stored: dict[str, Value] = {}


def default(key: str) -> Value:
    fallback = REGISTRY[key].default
    return getattr(settings, key) if fallback is None else fallback


def locked(key: str) -> bool:
    """Set in the environment, which always wins."""
    return key in settings.model_fields_set


def get(key: str) -> Value:
    if locked(key):
        return getattr(settings, key)
    return _stored.get(key, default(key))


def get_int(key: str) -> int:
    value = get(key)
    assert isinstance(value, int)
    return value


def rate(key: str):
    """For `@limiter.limit`, which calls it on every request."""
    return lambda: f"{get_int(key)}/minute"


def public_values() -> dict[str, Value]:
    return {k: get(k) for k, s in REGISTRY.items() if s.public}


async def refresh(db: AsyncSession) -> None:
    fresh: dict[str, Value] = {}
    for row in (await db.scalars(select(OperatingSetting))).all():
        spec = REGISTRY.get(row.key)
        if spec is None:
            continue  # written by a newer version
        try:
            fresh[row.key] = spec.check(row.value)
        except ValueError as exc:
            logger.error("stored setting %s is invalid, using the default: %s", row.key, exc)
    _stored.clear()
    _stored.update(fresh)
    set_level(str(get("log_level")))


async def reload() -> None:
    try:
        async with AsyncSessionLocal() as db:
            await refresh(db)
    except Exception:
        logger.exception("could not read operating settings; keeping the last known values")


async def run_refresher(stop: asyncio.Event) -> None:
    while not stop.is_set():
        await reload()
        try:
            await asyncio.wait_for(stop.wait(), timeout=REFRESH_SECONDS)
        except TimeoutError:
            pass


async def announce(redis: Redis, scope: Literal["settings"] | str = "settings") -> None:
    try:
        await redis.publish(f"config:{scope}", "{}")
    except RedisError:
        logger.warning("could not announce a settings change; processes pick it up within %ss", REFRESH_SECONDS)
