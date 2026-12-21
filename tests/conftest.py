"""Pytest configuration and fixtures."""

import asyncio
from collections.abc import AsyncGenerator
from collections.abc import Generator

import pytest
import pytest_asyncio
from httpx import ASGITransport
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.database import Base
from app.core.database import get_db
from app.main import app
from app.services import bancho

# Test database URL
TEST_DATABASE_URL = "sqlite+aiosqlite:///./test.db"

# Create test engine
test_engine = create_async_engine(TEST_DATABASE_URL, echo=False)
test_session_maker = async_sessionmaker(
    test_engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


@pytest.fixture(scope="session")
def event_loop() -> Generator[asyncio.AbstractEventLoop, None, None]:
    """Create event loop for async tests."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture(scope="function")
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Create a test database session."""
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with test_session_maker() as session:
        yield session

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture(scope="function")
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """Create a test HTTP client."""

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        yield client

    app.dependency_overrides.clear()


ACCOUNT = bancho.BanchoAccount(
    id=3, name="Player One", priv=3, country="pl", silence_end=0, key_version=111,
)


class FakeBancho:
    """Stands in for bancho: one account, password "secret"."""

    def __init__(self) -> None:
        self.account: bancho.BanchoAccount | None = ACCOUNT
        self.down = False

    async def post(self, path: str, payload: dict) -> bancho.BanchoAccount | None:
        import hashlib

        if self.down:
            raise bancho.BanchoUnavailable
        if path == "/v1/lazer/login" and (
            payload["username"] != "Player One"
            or payload["password_md5"] != hashlib.md5(b"secret").hexdigest()
        ):
            return None
        return self.account


@pytest.fixture
def fake_bancho(monkeypatch: pytest.MonkeyPatch) -> FakeBancho:
    from app.core import ratelimit

    fake = FakeBancho()
    bancho._cache.clear()
    ratelimit._hits.clear()
    monkeypatch.setattr(bancho, "_post", fake.post)
    return fake
