"""Accounts come from bancho, tsg-lazer never stores or checks passwords itself.

bancho verifies the password and answers with the few public fields we need.
The local `users` row is only a mirror (same id) that the rest of the code
joins against until scores and profiles are read from bancho as well.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.privileges import Privileges
from app.models.user import GameMode
from app.models.user import User
from app.models.user import UserStatistics

logger = logging.getLogger(__name__)
settings = get_settings()

# how long an account answer is reused, so a restriction made on the website
# reaches the lazer client within this time
ACCOUNT_CACHE_TTL = 30.0

VISIT_EVERY = timedelta(minutes=1)

_client: httpx.AsyncClient | None = None
_cache: dict[int, tuple[float, BanchoAccount | None]] = {}


# without these a finished play is lost, so they wait until bancho is back from a restart
PATIENT_PATHS = {"/v1/lazer/submit", "/v1/lazer/map_file", "/v1/lazer/account"}
PATIENCE = 60.0


class PatientTransport(httpx.AsyncHTTPTransport):
    """Asks again when bancho is not there or went away in the middle.

    Safe also for scores: bancho knows a replay by its checksum and never saves it twice.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        deadline = time.monotonic() + PATIENCE
        while True:
            try:
                response = await super().handle_async_request(request)
            except (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ConnectTimeout) as e:
                if request.url.path not in PATIENT_PATHS or time.monotonic() > deadline:
                    raise
                logger.warning("bancho is away (%r), asking again: %s", e, request.url.path)
            else:
                if (
                    response.status_code != 429
                    or request.url.path not in PATIENT_PATHS
                    or time.monotonic() > deadline
                ):
                    return response
                await response.aclose()
            await asyncio.sleep(1)


class BanchoUnavailable(Exception):
    """bancho did not answer; nobody is let in on stale data."""


@dataclass(frozen=True)
class BanchoAccount:
    id: int
    name: str
    priv: int
    country: str
    silence_end: int
    # changes together with the password, so old tokens stop working
    key_version: int

    @property
    def is_restricted(self) -> bool:
        return not self.priv & int(Privileges.UNRESTRICTED)

    @property
    def is_silenced(self) -> bool:
        return self.silence_end > time.time()


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            base_url=settings.bancho_url,
            headers={
                "Host": settings.bancho_api_host,
                "X-Lazer-Key": settings.bancho_lazer_key,
            },
            timeout=10.0,
            transport=PatientTransport(),
        )
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def _post(path: str, payload: dict) -> BanchoAccount | None:
    try:
        response = await _get_client().post(path, json=payload)
    except httpx.HTTPError as e:
        logger.error("bancho unreachable: %r", e)
        raise BanchoUnavailable from e

    if response.status_code in (401, 404):
        return None
    if response.status_code != 200:
        logger.error("bancho answered %s for %s", response.status_code, path)
        raise BanchoUnavailable

    try:
        account = BanchoAccount(**response.json()["account"])
    except (ValueError, KeyError, TypeError) as e:
        logger.error("unexpected answer from bancho for %s", path)
        raise BanchoUnavailable from e

    _cache[account.id] = (time.monotonic() + ACCOUNT_CACHE_TTL, account)
    return account


async def login(username: str, password: str, ip: str) -> BanchoAccount | None:
    """The account if the password is right, None otherwise."""
    return await _post(
        "/v1/lazer/login",
        {
            "username": username,
            # the same form the stable client sends
            "password_md5": hashlib.md5(password.encode()).hexdigest(),
            "ip": ip,
        },
    )


async def get_account(user_id: int) -> BanchoAccount | None:
    cached = _cache.get(user_id)
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]
    return await _post("/v1/lazer/account", {"id": user_id})


async def sync_user(db: AsyncSession, account: BanchoAccount, *, visit: bool = False) -> User:
    """Create or refresh the local mirror row of a bancho account."""
    user = (
        await db.execute(select(User).where(User.id == account.id))
    ).scalar_one_or_none()

    wanted = {
        "username": account.name,
        "country_acronym": account.country.upper(),
        "privileges": account.priv,
        "is_restricted": account.is_restricted,
        "is_supporter": bool(account.priv & int(Privileges.SUPPORTER | Privileges.PREMIUM)),
        "avatar_url": f"{settings.avatar_base_url.rstrip('/')}/{account.id}",
    }
    # the client reads a missing last_visit as "this player hides their presence";
    # otherwise it is the last request, written once a minute at most
    now = datetime.now(UTC)
    if (
        visit or user is None or user.last_visit is None
        or now - user.last_visit.replace(tzinfo=UTC) > VISIT_EVERY
    ):
        wanted["last_visit"] = now

    if user is None:
        user = User(
            id=account.id,
            # both columns are required by the old schema and never used
            email=f"{account.id}@bancho.invalid",
            password_hash="!",
            **wanted,
        )
        db.add(user)
        await db.flush()
        for mode in GameMode:
            db.add(UserStatistics(user_id=account.id, mode=mode))
        await db.commit()
        await db.refresh(user)
        return user

    changed = False
    for field, value in wanted.items():
        if getattr(user, field) != value:
            setattr(user, field, value)
            changed = True
    if changed:
        await db.commit()
        await db.refresh(user)
    return user
