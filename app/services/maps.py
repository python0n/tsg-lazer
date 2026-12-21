"""Maps: bancho decides about statuses, public mirrors supply the descriptions."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from app.services import bancho_data
from app.services.bancho import BanchoUnavailable

logger = logging.getLogger(__name__)

MIRRORS = ("https://osu.direct/api/v2", "https://catboy.best/api/v2")
HEADERS = {"User-Agent": "tsg-lazer"}
CACHE_TTL = 600.0
CACHE_MAX = 2000
PAGE_SIZE = 50

# the order a set takes its status from: the best of its difficulties
_STATUS_ORDER = ("ranked", "approved", "loved", "qualified", "pending", "graveyard")
_SEARCH_STATUS = {
    "ranked": 1, "qualified": 3, "loved": 4, "pending": 0, "wip": -1, "graveyard": -2,
}
_SEARCH_SORT = {
    "title": "title", "artist": "artist", "updated": "last_updated", "ranked": "ranked_date",
    "plays": "play_count", "favourites": "favourite_count",
}

_client: httpx.AsyncClient | None = None
_sets: dict[int, tuple[float, dict | None]] = {}


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def _mirror(url: str, **params: Any) -> Any:
    """JSON from a mirror, None when it does not have it or does not answer."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(headers=HEADERS, timeout=6.0)
    try:
        response = await _client.get(url, params=params)
        return response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("mirror %s failed: %r", url, e)
        return None


async def _described_set(set_id: int) -> dict | None:
    """A set as the mirrors know it, statuses still from the official server."""
    cached = _sets.get(set_id)
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]
    found = None
    for mirror in MIRRORS:
        answer = await _mirror(f"{mirror}/s/{set_id}")
        if isinstance(answer, dict) and answer.get("beatmaps"):
            found = answer
            break
    if len(_sets) >= CACHE_MAX:
        _sets.clear()
    _sets[set_id] = (time.monotonic() + CACHE_TTL, found)
    return found


async def _map_info(**params: Any) -> dict | None:
    answer = await bancho_data._v1("get_map_info", **params)
    if not answer:
        return None
    row = answer["map"]
    return {
        **row,
        "map_id": row["id"], "map_status": row["status"],
        "map_mode": row["mode"], "map_max_combo": row["max_combo"],
    }


async def lookup(map_id: int | None = None, checksum: str | None = None) -> dict | None:
    """One difficulty with its set, None when TSG does not know it."""
    if map_id is not None and map_id < 3:
        return None
    row = await (_map_info(id=map_id) if map_id is not None else _map_info(md5=checksum))
    if row is None:
        return None
    result = bancho_data.beatmap(row, row["map_mode"])
    described = await _described_set(row["set_id"])
    if described is None:
        mapset = {**bancho_data.beatmapset(row), "submitted_date": result["last_updated"]}
        return {**result, "user_id": 0, "beatmapset": mapset}

    known = next((b for b in described["beatmaps"] if b["id"] == row["id"]), {})
    mapset = {k: v for k, v in described.items() if k not in ("beatmaps", "converts")}
    return {
        **known, **result,
        "user_id": known.get("user_id") or described.get("user_id") or 0,
        "beatmapset": {**mapset, "status": result["status"]},
    }


async def get_set(set_id: int) -> dict | None:
    """A whole set, every difficulty with the status it has on TSG."""
    described = await _described_set(set_id)
    if described is None:
        return None

    async def status_of(entry: dict) -> str | None:
        try:
            row = await _map_info(id=entry["id"])
        except BanchoUnavailable:
            return None
        return bancho_data.MAP_STATUS.get(row["map_status"], "graveyard") if row else None

    found = await asyncio.gather(*(status_of(entry) for entry in described["beatmaps"]))
    beatmaps = [
        {**entry, "status": status or entry["status"]}
        for entry, status in zip(described["beatmaps"], found, strict=True)
    ]
    statuses = {entry["status"] for entry in beatmaps}
    best = next((s for s in _STATUS_ORDER if s in statuses), described["status"])
    return {**described, "beatmaps": beatmaps, "status": best}


async def search(
    query: str | None, mode: int | None, category: str, sort: str, page: int,
) -> dict:
    """The map browser. Statuses here are the official ones."""
    nothing = {"beatmapsets": [], "cursor": None, "total": 0}
    if category in ("favourites", "mine"):
        return nothing

    params: dict[str, Any] = {
        "q": query or "", "amount": PAGE_SIZE, "offset": (page - 1) * PAGE_SIZE,
    }
    if mode is not None:
        params["mode"] = mode
    if category in _SEARCH_STATUS:
        params["status"] = _SEARCH_STATUS[category]
    elif category == "leaderboard" and not query:
        params["status"] = 1
    field, _, direction = sort.rpartition("_")
    if field in _SEARCH_SORT:
        params["sort"] = f"{_SEARCH_SORT[field]}:{'asc' if direction == 'asc' else 'desc'}"
    elif not query:
        params["sort"] = "ranked_date:desc"

    found = await _mirror(f"{MIRRORS[0]}/search", **params)
    if not isinstance(found, list):
        return nothing
    more = len(found) == PAGE_SIZE
    return {
        "beatmapsets": found,
        "cursor": {"page": page + 1} if more else None,
        "total": params["offset"] + len(found) + (PAGE_SIZE if more else 0),
    }
