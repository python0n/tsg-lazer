"""Maps: bancho decides about statuses, public mirrors supply the descriptions.

Sets uploaded to this server (BSS) are known only to bancho.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from app.core.config import get_settings
from app.services import bancho_data
from app.services.bancho import BanchoUnavailable

logger = logging.getLogger(__name__)

MIRRORS = ("https://osu.direct/api/v2", "https://catboy.best/api/v2")
AVAILABILITY = "https://osu.direct/api/s"
HEADERS = {"User-Agent": "tsg-lazer"}
CACHE_TTL = 600.0
CACHE_MAX = 2000
PAGE_SIZE = 50
LONGEST_PAUSE = 6
BSS_SET_ID_MIN = 1_073_741_824

_SEARCH_STATUS = {
    "ranked": 1, "qualified": 3, "loved": 4, "pending": 0, "wip": -1, "graveyard": -2,
}
_SEARCH_SORT = {
    "title": "title", "artist": "artist", "updated": "last_updated", "ranked": "ranked_date",
    "plays": "play_count", "favourites": "favourite_count",
}

_client: httpx.AsyncClient | None = None
_sets: dict[int, tuple[float, dict | None]] = {}
_taken_down: dict[int, bool] = {}


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def _mirror(url: str, *, patience: float = 6.0, **params: Any) -> Any:
    """JSON from a mirror, None when it does not have it or does not answer."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(headers=HEADERS, timeout=6.0)
    try:
        response = await _client.get(url, params=params, timeout=patience)
        if response.status_code == 429:
            # too many requests from this address; the pause is a matter of seconds
            wait = response.headers.get("retry-after", "")
            if wait.isdigit() and int(wait) <= LONGEST_PAUSE:
                await asyncio.sleep(int(wait))
                response = await _client.get(url, params=params, timeout=patience)
        if response.status_code not in (200, 404):
            logger.warning("mirror %s answered %s", url, response.status_code)
        return response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("mirror %s failed: %r", url, e)
        return None


def _bss_set(rows: list[dict]) -> dict:
    """One set out of the rows bancho gives for its difficulties."""
    first = rows[0]
    base = f"{get_settings().bss_cover_url.rstrip('/')}/{first['set_id']}"
    beatmaps = [bancho_data.beatmap(row, row["map_mode"]) for row in rows]
    statuses = {entry["status"] for entry in beatmaps}
    updated = max(entry["last_updated"] for entry in beatmaps)
    return {
        **bancho_data.beatmapset(first),
        "status": bancho_data.set_status(statuses),
        "covers": {
            f"{name}{size}": base for name in ("cover", "card", "list") for size in ("", "@2x")
        },
        "preview_url": "",
        "bpm": first["bpm"],
        "play_count": sum(row["plays"] for row in rows),
        "favourite_count": 0,
        "has_favourited": False,
        "nsfw": False,
        "video": False,
        "storyboard": False,
        "source": "",
        "tags": "",
        "user_id": first.get("owner_id") or 0,
        "submitted_date": updated,
        "last_updated": updated,
        "ranked_date": None,
        "availability": {"download_disabled": False, "more_information": None},
        "genre": {"id": 1, "name": "Unspecified"},
        "language": {"id": 1, "name": "Unspecified"},
        "ratings": [0] * 11,
        "beatmaps": [{**entry, "user_id": first.get("owner_id") or 0} for entry in beatmaps],
    }


async def _bss_sets(**wanted: Any) -> list[dict]:
    answer = await bancho_data._lazer("bss_maps", **wanted)
    sets: dict[int, list[dict]] = {}
    for row in answer.get("maps", []):
        sets.setdefault(row["set_id"], []).append(row)
    return [_bss_set(rows) for rows in sets.values()]


async def _described_set(set_id: int) -> dict | None:
    """A set as the mirrors know it, statuses still from the official server."""
    if set_id >= BSS_SET_ID_MIN:
        found = await _bss_sets(set_id=set_id)
        return found[0] if found else None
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


async def can_be_downloaded(set_id: int) -> bool:
    """False only when the mirror says that the set was taken down; without an answer it counts as available."""
    if set_id >= BSS_SET_ID_MIN:
        return True
    cached = _taken_down.get(set_id)
    if cached is None:
        answer = await _mirror(f"{AVAILABILITY}/{set_id}/availability", patience=2.5)
        if not isinstance(answer, dict):
            return True
        if len(_taken_down) >= CACHE_MAX:
            _taken_down.clear()
        cached = _taken_down[set_id] = bool((answer.get("availability") or {}).get("download_disabled"))
    return not cached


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
    if described is None or set_id >= BSS_SET_ID_MIN:
        return described

    # all of them in one question: a set can have over a hundred difficulties
    try:
        known = (await bancho_data._lazer("set_statuses", set_id=set_id)).get("statuses", {})
    except BanchoUnavailable:
        known = {}
    beatmaps = [
        {**entry, "status": bancho_data.MAP_STATUS.get(known[str(entry["id"])], "graveyard")}
        if str(entry["id"]) in known else entry
        for entry in described["beatmaps"]
    ]
    statuses = {entry["status"] for entry in beatmaps}
    best = bancho_data.set_status(statuses) if statuses else described["status"]
    return {**described, "beatmaps": beatmaps, "status": best}


async def many(set_ids: list[int]) -> list[dict]:
    """Descriptions of sets, without those nobody knows."""
    busy = asyncio.Semaphore(8)

    async def one(set_id: int) -> dict | None:
        async with busy:
            return await _described_set(set_id)

    return [found for found in await asyncio.gather(*map(one, set_ids)) if found is not None]


async def of_player(
    user_id: int, section: str, limit: int, offset: int, viewer_id: int | None = None,
) -> list[dict]:
    """Favourites or maps uploaded here, for a profile. Hearts are those of the viewer."""
    liked = set(await bancho_data.favourites(viewer_id)) if viewer_id else set()
    found = await _of_player(user_id, section, limit, offset)
    return [{**entry, "has_favourited": entry["id"] in liked} for entry in found]


async def _of_player(user_id: int, section: str, limit: int, offset: int) -> list[dict]:
    if section == "favourite":
        return await many((await bancho_data.favourites(user_id))[offset : offset + limit])
    wanted = bancho_data.MAP_SECTIONS.get(section)
    if wanted is None:
        return []
    own = [entry for entry in await _bss_sets(owner_id=user_id) if entry["status"] in wanted]
    return own[offset : offset + limit]


async def tagged(tag_id: int, page: int) -> dict:
    """Sets players gave a tag to, after a click on it."""
    ids = await bancho_data.tagged_sets(tag_id, PAGE_SIZE, (page - 1) * PAGE_SIZE) if tag_id else []
    return {
        "beatmapsets": await many(ids), "total": len(ids),
        "cursor": {"page": page + 1} if len(ids) == PAGE_SIZE else None,
    }


async def search(
    query: str | None, mode: int | None, category: str, sort: str, page: int,
    user_id: int | None = None,
) -> dict:
    """The map browser. Statuses here are the official ones.

    Sets uploaded to this server come first, before those from the mirror.
    """
    nothing = {"beatmapsets": [], "cursor": None, "total": 0}
    if category in ("favourites", "mine"):
        if user_id is None or page > 1:
            return nothing
        if category == "mine":
            found = await _bss_sets(owner_id=user_id, query=(query or "")[:100], mode=mode)
        else:
            words = (query or "").lower().split()
            found = [
                entry for entry in await many((await bancho_data.favourites(user_id))[:200])
                if all(
                    word in f"{entry['artist']} {entry['title']} {entry['creator']}".lower()
                    for word in words
                ) and (mode is None or any(b["mode_int"] == mode for b in entry["beatmaps"]))
            ]
        return {**nothing, "beatmapsets": found, "total": len(found)}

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

    own: list[dict] = []
    if page == 1:
        try:
            own = await _bss_sets(query=(query or "")[:100], mode=mode)
        except BanchoUnavailable:
            pass
        shown = {
            "leaderboard": ("ranked", "approved", "loved", "qualified"),
            "ranked": ("ranked", "approved"),
            "wip": ("pending",),
        }.get(category, (category,))
        # without a query the browser opens on ranked maps; the few uploaded
        # here are shown whatever their status, or nobody would find them
        if category != "any" and (query or category != "leaderboard"):
            own = [entry for entry in own if entry["status"] in shown]

    found = await _mirror(f"{MIRRORS[0]}/search", **params)
    if not isinstance(found, list):
        return {**nothing, "beatmapsets": own, "total": len(own)}
    more = len(found) == PAGE_SIZE
    return {
        "beatmapsets": own + found,
        "cursor": {"page": page + 1} if more else None,
        "total": len(own) + params["offset"] + len(found) + (PAGE_SIZE if more else 0),
    }


def download_url(set_id: int, no_video: bool) -> str:
    """The address stable downloads from: mirrors, cache and sets uploaded here."""
    return f"{get_settings().map_download_url.rstrip('/')}/{set_id}{'n' if no_video else ''}"
