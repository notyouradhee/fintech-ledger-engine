import time
from collections.abc import AsyncGenerator

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.main import create_app
from app.models import Base


class FakeRedis:
    """In-memory async Redis stand-in for isolated unit and API tests."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[str, float | None]] = {}

    def _purge_expired(self, key: str) -> None:
        entry = self._store.get(key)
        if entry is not None:
            _, expires_at = entry
            if expires_at is not None and time.monotonic() >= expires_at:
                self._store.pop(key, None)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        self._purge_expired(key)
        if nx and key in self._store:
            return False
        expires_at = time.monotonic() + ex if ex is not None else None
        self._store[key] = (value, expires_at)
        return True

    async def get(self, key: str) -> str | None:
        self._purge_expired(key)
        entry = self._store.get(key)
        return entry[0] if entry is not None else None

    async def exists(self, key: str) -> int:
        self._purge_expired(key)
        return 1 if key in self._store else 0

    async def ttl(self, key: str) -> int:
        self._purge_expired(key)
        entry = self._store.get(key)
        if entry is None:
            return -2
        _, expires_at = entry
        if expires_at is None:
            return -1
        return max(0, int(expires_at - time.monotonic()))

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        self._store.clear()


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        _env_file=None,
        app_name="FinTech Ledger Engine Test",
        app_env="test",
        database_url="postgresql+asyncpg://ledger:ledger_test@localhost:5432/ledger_test",
        redis_url="redis://localhost:6379/1",
        jwt_secret_key="test-only-secret-key-at-least-32-characters-long",
    )


@pytest.fixture
async def async_client(
    test_settings: Settings,
) -> AsyncGenerator[tuple[httpx.AsyncClient, FakeRedis], None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    fake_redis = FakeRedis()

    app = create_app(test_settings)
    app.state.settings = test_settings
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.redis_client = fake_redis

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, fake_redis

    await fake_redis.aclose()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()
