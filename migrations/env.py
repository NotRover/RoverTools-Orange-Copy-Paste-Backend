import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Import all models so Alembic can detect them
from src.accounts.models import AccountOverride, Plan  # noqa: F401
from src.admin.models import AdminAudit, AdminUser  # noqa: F401
from src.announcements.models import Announcement  # noqa: F401
from src.auth.models import Device, Profile  # noqa: F401
from src.blobs.models import Blob  # noqa: F401
from src.spaces.models import Space, SpaceInvite, SpaceMemberList, SpaceMembership  # noqa: F401
from src.user_settings.models import UserSettings  # noqa: F401
from src.sync.models import SyncClock, SyncCursor, SyncEntry  # noqa: F401
from src.tracing.models import SyncAction, SyncDelivery  # noqa: F401
from src.operating_settings import OperatingSetting  # noqa: F401
from src.keys.models import AccountKeys  # noqa: F401
from src.database import Base

config = context.config

# Override sqlalchemy.url from environment if set. Stripped, because a secret
# pasted into GitHub with a trailing newline reaches here intact, and asyncpg
# then asks for a database named "postgres" plus a line break, which does not exist.
db_url = (os.environ.get("DATABASE_URL") or "").strip()
if db_url:
    config.set_main_option("sqlalchemy.url", db_url)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
