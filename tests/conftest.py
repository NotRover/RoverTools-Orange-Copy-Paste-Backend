"""Test fixtures.

Requires a running PostgreSQL reachable via TEST_DATABASE_URL
(default: postgresql+asyncpg://postgres:postgres@localhost:5432/clipboard_test).

Auth is Supabase-issued in production; here we mint HS256 tokens with the same
secret the app verifies against. Redis is replaced by fakeredis.
"""

import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path

# src/config.py has no defaults for these; a checkout without a .env still has to
# import the app. Placeholders only: tests override the database and Redis.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/clipboard_test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
# Set, not defaulted: a developer's .env holds working credentials, and a test must
# never reach the live Supabase project, mail provider or file bucket. The environment
# beats .env.
os.environ.update(
    AWS_ACCESS_KEY_ID="test",
    AWS_SECRET_ACCESS_KEY="test",
    S3_ENDPOINT_URL="http://127.0.0.1:9",
    SUPABASE_URL="",
    SUPABASE_SERVICE_ROLE_KEY="",
    BREVO_API_KEY="",
    SMTP_HOST="127.0.0.1",
    SMTP_PORT="9",
)

import jwt
import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.config import settings
from src.database import Base, get_db
from src.dependencies import get_redis
from src.limiter import limiter
from src.main import app
from src.redis_client import get_redis_pool

TEST_DB_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/clipboard_test",
)
_TEST_JWT_SECRET = "test-supabase-jwt-secret"


@pytest.fixture(scope="session", autouse=True)
def _configure_settings():
    settings.supabase_jwt_secret = _TEST_JWT_SECRET
    settings.supabase_jwt_audience = "authenticated"
    yield


@pytest.fixture(autouse=True)
def _rate_limits_off():
    """Rate limits are in-process counters that would carry across tests. Off by
    default; a test that is about a limit turns them on with `rate_limits_on`."""
    limiter.enabled = False
    yield
    limiter.enabled = False


@pytest.fixture
def rate_limits_on():
    limiter.reset()
    limiter.enabled = True
    yield
    limiter.reset()


def make_token(user_id: str, email: str | None = None, **extra) -> str:
    now = int(time.time())
    claims: dict = {"sub": user_id, "aud": "authenticated", "iat": now, "exp": now + 3600}
    if settings.supabase_url:
        # The issuer is checked whenever SUPABASE_URL is set (it is, in a dev .env).
        claims["iss"] = f"{settings.supabase_url.rstrip('/')}/auth/v1"
    if email:
        claims["email"] = email
    claims.update(extra)
    return jwt.encode(claims, _TEST_JWT_SECRET, algorithm="HS256")


@pytest_asyncio.fixture(scope="session")
async def test_engine():
    engine = create_async_engine(TEST_DB_URL, echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture(scope="session")
async def migrated_engine():
    """A second database built by Alembic instead of `create_all`.

    The models leave out constraints that exist only in the migrations (foreign keys
    to `profiles` and `devices`), so a test on `create_all` tables passes over
    deletes the real database refuses.
    """
    url = make_url(TEST_DB_URL)
    name = f"{url.database}_migrated"
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await admin.dispose()
    migrated = url.set(database=name).render_as_string(hide_password=False)
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).parent.parent,
        env={**os.environ, "DATABASE_URL": migrated},
        check=True,
        capture_output=True,
    )
    engine = create_async_engine(migrated)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db(test_engine) -> AsyncGenerator[AsyncSession, None]:
    async with test_engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(
            bind=conn,
            expire_on_commit=False,
            autoflush=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            await conn.rollback()


@pytest_asyncio.fixture
async def fake_redis() -> AsyncGenerator[FakeRedis, None]:
    r = FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest_asyncio.fixture
async def client(db: AsyncSession, fake_redis: FakeRedis) -> AsyncGenerator[AsyncClient, None]:
    async def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_redis] = lambda: fake_redis
    app.dependency_overrides[get_redis_pool] = lambda: fake_redis

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def auth_headers(client: AsyncClient) -> dict:
    """Simulate a signed-in Supabase user: bootstrap a profile + register a device."""
    user_id = str(uuid.uuid4())
    token = make_token(user_id)
    base = {"Authorization": f"Bearer {token}"}

    boot = await client.post("/api/v1/auth/bootstrap", json={"display_name": "Test User"}, headers=base)
    assert boot.status_code == 200, boot.text

    dev = await client.post(
        "/api/v1/auth/devices",
        json={"device_name": "Test", "platform": "windows"},
        headers=base,
    )
    assert dev.status_code == 201, dev.text
    device_id = dev.json()["device_id"]

    return {
        "Authorization": f"Bearer {token}",
        "X-Device-Id": device_id,
        "_user_id": user_id,
        "_kdf_salt": boot.json()["kdf_salt"],
    }
