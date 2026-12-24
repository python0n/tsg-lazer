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


_STATS = {
    "tscore": 11119710748, "rscore": 4737888745, "pp": 5635, "plays": 7140, "playtime": 443882,
    "acc": 97.207, "max_combo": 3852, "total_hits": 1836110, "replay_views": 5, "xh_count": 0,
    "x_count": 5, "sh_count": 5, "s_count": 101, "a_count": 475,
}
SCORE = {
    "id": 19976, "userid": 3, "score": 1116222, "pp": 398.813, "acc": 98.384, "max_combo": 235,
    "mods": 64 | 512 | 8, "n300": 161, "n100": 4, "n50": 0, "nmiss": 0, "ngeki": 37, "nkatu": 3,
    "grade": "SH", "status": 2, "mode": 0, "play_time": "2026-05-17T15:37:08",
    "time_elapsed": 32966, "perfect": 1, "map_status": 2,
}
MAP = {
    "map_id": 5286388, "set_id": 2390209, "md5": "9" * 32, "artist": "A", "title": "T",
    "version": "Expert", "creator": "Mita", "last_update": "2025-10-13T23:51:57",
    "total_length": 53, "map_max_combo": 235, "plays": 67, "passes": 19, "map_mode": 0,
    "bpm": 178.0, "cs": 3.4, "od": 8.8, "ar": 9.1, "hp": 4.5, "diff": 5.204,
}


@pytest.fixture
def fake_data(monkeypatch: pytest.MonkeyPatch, fake_bancho: FakeBancho) -> list:
    """Answers of the reading endpoints of bancho; returns the list of requests."""
    from app.services import bancho_data

    calls: list = []
    bancho_data._players.clear()
    bancho_data._counts.clear()

    async def request(method: str, path: str, **kwargs) -> dict | None:
        args = kwargs.get("params") or kwargs.get("json")
        calls.append((path, args))
        if path.endswith("get_player_info"):
            if args.get("id", 3) != 3 or args.get("name", "Player One") != "Player One":
                return None
            info = {
                "id": 3, "name": "Player One", "priv": 19, "country": "pl", "preferred_mode": 0,
                "clan_id": 2,
                "creation_time": 1766623489, "latest_activity": 1797887319,
            }
            stats = {str(m): {**_STATS, "rank": 4, "country_rank": 4} for m in range(4)}
            for m in (4, 5, 6, 8):  # relax and autopilot
                stats[str(m)] = {**_STATS, "pp": 1000 + m, "rank": m, "country_rank": m}
            return {"player": {"info": info, "stats": stats}}
        if path.endswith("get_leaderboard"):
            row = {**_STATS, "player_id": 3, "name": "Player One", "country": "pl"}
            return {"leaderboard": [row]}
        if path.endswith("player_scores"):
            return {"scores": [{**SCORE, **MAP}]}
        if path.endswith("map_scores"):
            row = {**SCORE, "name": "Player One", "country": "pl"}
            return {"count": 1, "scores": [row], "own": {"position": 1, "score": row}}
        if path.endswith("notifications_newest"):
            return {"newest": [{"user_id": 3, "id": 8}]}
        if path.endswith("lazer/notifications"):
            rows = [
                (8, "first_place_lost", '{"user": "B", "map": "A - T {x}"}', "/b/1"),
                (7, "from_the_future", "{}", "/x"),
                (6, "replay_rejected", '{"map": "M", "reason": ""}', "//evil.test"),
                (5, "map_status", '{"map": "M", "status": "update_available"}', None),
            ]
            return {"notifications": [
                {"id": i, "type": k, "data": d, "link": link, "created_at": 1797887319}
                for i, k, d, link in rows
            ]}
        if path.endswith("profile_counts"):
            return {
                "counts": {"best": 830, "firsts": 3}, "months": [{"month": "2026-12-01", "plays": 256}],
                "followers": 7, "ranks": [0] * 80 + [5] * 9 + [0],
                "medals": [{"id": 21, "file": "osu-combo-500", "name": "500 Combo", "desc": "d"}],
                "maps": [
                    {"set_id": 1, "status": 2}, {"set_id": 1, "status": 0},
                    {"set_id": 2, "status": 5},
                ],
                "badges": [
                    {"image": "a.png", "caption": "I", "awarded_date": "11.11.2026", "link": None},
                    {"image": "b.png", "caption": None, "awarded_date": "kiedyś", "link": "x"},
                ],
                "discord": "nick", "title": "title", "favourites": 2, "comments": 1,
                "online": True,
            }
        if path.endswith("get_clan"):
            return {"id": 2, "name": "Taksiegra", "tag": "TSG"} if args["id"] == 2 else None
        if path.endswith("search_players"):
            return {"result": [{"id": 3, "name": "Player One"}]}
        if path.endswith(("/favourites", "/favourite")):
            return {"sets": [7, 8]}
        if path.endswith("/comments"):
            comment = {"id": 1, "userid": 3, "comment": "&lt;b&gt;hej&lt;/b&gt; [x](y)"}
            user = {"name": "Player One", "country": "pl", "priv": 3}
            return {"comments": [{**comment, **user, "version": "Expert"}]}
        if path.endswith(("/friends", "/friend")):
            kept = args.get("add", True) and args.get("friend_id", 3) == 3
            return {"friends": [{"id": 3, "mutual": True}] if kept else []}
        if path.endswith("/map_tags"):
            tag = {"tag_id": 9, "votes": 2, "own": args["user_id"] == 3}
            return {"tags": [{"map_id": i, **tag} for i in args["map_ids"]]}
        if path.endswith(("/blocks", "/block")):
            return {"blocks": [3] if args.get("add", True) else []}
        if path.endswith("/online"):
            row = {"action": "playing", "text": "A - T [Expert]", "map_id": 5286388, "mode": 1}
            return {"online": [{"id": 5, **row}, {"id": 6, **row, "action": "idle"}]}
        if path.endswith("/lazer/clan"):
            member = {"id": 3, "name": "Player One", "country": "pl", "priv": 3}
            return {
                "id": 2, "name": "Taksiegra", "tag": "TSG", "owner": 3, "rank": 1,
                "created_at": "2026-01-01T00:00:00",
                "members": [{**member, "latest_activity": 1797887319, "pp": 10, "rscore": 5, "plays": 2}],
            } if args["clan_id"] == 2 or args["tag"] == "TSG" else None
        return None

    async def write(path: str, **payload) -> dict:
        calls.append((path, payload))
        return {"id": 1, "url": "https://osu.test/ss/abc.jpeg"}

    monkeypatch.setattr(bancho_data, "write", write)
    monkeypatch.setattr(bancho_data, "_request", request)
    return calls
