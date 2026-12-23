import time
from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from sqlalchemy.pool import ConnectionPoolEntry

from src.config import settings

# Supavisor's transaction pooler (port 6543) may hand each transaction a
# different backend connection, which invalidates asyncpg's prepared-statement
# cache — reused statements then fail with "prepared statement does not exist".
# Disabling both caches is the supported workaround. Session mode (port 5432 on
# the pooler host) behaves like a normal connection and needs no special care.
_TRANSACTION_POOLER_PORT = ":6543"


def _connect_args(url: str) -> dict[str, int]:
    if _TRANSACTION_POOLER_PORT in url:
        return {"statement_cache_size": 0, "prepared_statement_cache_size": 0}
    return {}


engine = create_async_engine(
    settings.database_url,
    pool_size=5,
    max_overflow=10,
    echo=settings.sql_echo_enabled,
    # A failed statement's error text would otherwise print its parameters, and
    # those are ciphertext, emails and wrapped keys.
    hide_parameters=True,
    connect_args=_connect_args(settings.database_url),
)

# A connection idle this long is tested before it is used. `pool_pre_ping` tests
# every time, which adds a round trip to every request; a connection used a moment
# ago is not the one a pooler or a firewall has dropped.
_PING_AFTER_IDLE_SECONDS = 20


@event.listens_for(engine.sync_engine, "checkin")
def _note_idle_since(_dbapi_connection: object, record: ConnectionPoolEntry) -> None:
    record.info["idle_since"] = time.monotonic()


@event.listens_for(engine.sync_engine, "checkout")
def _ping_if_idle(dbapi_connection: DBAPIConnection, record: ConnectionPoolEntry, _proxy: object) -> None:
    since = record.info.get("idle_since")
    if since is None or time.monotonic() - since < _PING_AFTER_IDLE_SECONDS:
        return
    try:
        alive = engine.dialect.do_ping(dbapi_connection)
    except Exception:
        alive = False
    if not alive:
        raise DisconnectionError  # the pool replaces it and tries again


AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
