"""Profiles, rankings and scores read from bancho, in the shape lazer expects."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC
from datetime import datetime
from typing import Any

import httpx
from fastapi import HTTPException

from app.core.config import get_settings
from app.core.privileges import Privileges
from app.core.privileges import is_admin
from app.core.privileges import is_staff
from app.services.bancho import _get_client
from app.services import site
from app.services.bancho import BanchoUnavailable
from app.usecases.performance import Mods
from app.usecases.performance import mods_to_bitmask

logger = logging.getLogger(__name__)
settings = get_settings()

RULESETS = ("osu", "taiko", "fruits", "mania")
MAP_STATUS = {0: "pending", 1: "pending", 2: "ranked", 3: "approved", 4: "qualified", 5: "loved"}
PLAYER_CACHE_TTL = 15.0

_players: dict[int, tuple[float, dict | None]] = {}
_counts: dict[tuple[int, int], tuple[float, dict]] = {}
CLAN_CACHE_TTL = 600.0
_clans: dict[int, tuple[float, dict | None]] = {}
# bancho has few connections to redis, a long friend list at once takes them all
_player_requests = asyncio.Semaphore(3)


def ruleset_id(name: str | None) -> int:
    return RULESETS.index(name) if name in RULESETS else 0


# plays with the cheat mods of the TSG client; the second one also with the relax mod
# numbers of the first ruleset, the others follow; there is no relax in mania
CHEAT_MODES = {"cheat": 12, "cheatrelax": 16}
CHEAT_MODS = {"AA", "RXC", "TW", "HDR", "FLR", "ARC", "SSC", "ADC", "CAS", "CGD"}


def variant_mode(ruleset: int, variant: str | None) -> int | None:
    """The mode of bancho for a variant, None where TSG has no such ranking."""
    if variant == "cheat":
        return ruleset + CHEAT_MODES["cheat"]
    if variant == "cheatrelax":
        return ruleset + CHEAT_MODES["cheatrelax"] if ruleset < 3 else None
    if variant == "relax":
        return ruleset + 4 if ruleset < 3 else None
    if variant == "autopilot":
        return 8 if ruleset == 0 else None
    return ruleset


def variant_name(mode: int) -> str:
    if mode >= CHEAT_MODES["cheat"]:
        return "cheat" if mode < CHEAT_MODES["cheatrelax"] else "cheatrelax"
    return "normal" if mode < 4 else "autopilot" if mode == 8 else "relax"


# --- talking to bancho ----------------------------------------------------


async def _request(method: str, path: str, **kwargs: Any) -> dict | None:
    """The answer of bancho, None when it does not know the thing asked about."""
    try:
        response = await _get_client().request(method, path, **kwargs)
    except httpx.HTTPError as e:
        logger.error("bancho unreachable: %r", e)
        raise BanchoUnavailable from e
    if response.status_code in (404, 422):  # 422: bancho rejects such a name
        return None
    if response.status_code != 200:
        logger.error("bancho answered %s for %s", response.status_code, path)
        raise BanchoUnavailable
    return response.json()


async def _v1(path: str, **params: Any) -> dict | None:
    return await _request("GET", f"/v1/{path}", params=params)


async def _lazer(path: str, **payload: Any) -> dict:
    return await _request("POST", f"/v1/lazer/{path}", json=payload) or {}


REFUSALS = {
    403: "You can't do that right now",
    404: "Not found",
    422: "TSG did not accept it",
    429: "Too many at once, try again later",
}


async def write(path: str, *, timeout: float | None = None, **payload: Any) -> dict:
    """Something a player sends in; when bancho refuses, the player is told why."""
    try:
        slow = {"timeout": timeout} if timeout else {}
        response = await _get_client().post(f"/v1/lazer/{path}", json=payload, **slow)
    except httpx.HTTPError as e:
        logger.error("bancho unreachable: %r", e)
        raise BanchoUnavailable from e
    if response.status_code in REFUSALS:
        raise HTTPException(response.status_code, detail=REFUSALS[response.status_code])
    if response.status_code != 200:
        logger.error("bancho answered %s for %s", response.status_code, path)
        raise BanchoUnavailable
    return response.json()


# what a nominator can choose, in the names of the lazer api
NEW_STATUS = {"pending": 0, "ranked": 2, "approved": 3, "qualified": 4, "loved": 5}


async def change_map_status(user_id: int, status: str, **which: int) -> dict:
    """`map_id` for one difficulty or `set_id` for all of them; bancho checks the privileges."""
    # files of difficulties nobody has played yet are downloaded first
    return await write(
        "map_status", timeout=60.0, user_id=user_id, status=NEW_STATUS[status], **which,
    )


# --- shapes ---------------------------------------------------------------


def _date(value: str | int) -> str:
    """bancho gives unix times or UTC dates without a zone."""
    if isinstance(value, int):
        return datetime.fromtimestamp(value, UTC).isoformat()
    return value if value.endswith("Z") or "+" in value else f"{value}Z"


def clan(row: dict) -> dict | None:
    """A clan as a team; rows of leaderboards have it as clan_id, clan_name, clan_tag."""
    if not row.get("clan_id") or not row.get("clan_name"):
        return None
    return {
        "id": row["clan_id"], "name": row["clan_name"], "short_name": row["clan_tag"],
        "flag_url": site.flag_url(row["clan_id"], row["clan_tag"]),
    }


def user_compact(
    user_id: int, name: str, country: str, priv: int = 0, team: dict | None = None,
) -> dict:
    code = country.upper()
    supporter = bool(priv & int(Privileges.SUPPORTER | Privileges.PREMIUM))
    return {
        "id": user_id,
        "username": name,
        "avatar_url": f"{settings.avatar_base_url.rstrip('/')}/{user_id}",
        "country_code": code,
        "country": {"code": code, "name": code},
        "is_active": True,
        "is_bot": False,
        "is_supporter": supporter,
        "support_level": int(supporter),
        "team": team,
    }


def _score_for_level(level: int) -> float:
    if level <= 100:
        n = level
        return 5000 / 3 * (4 * n**3 - 3 * n**2 - n) + 1.25 * 1.8 ** (n - 60)
    return 26_931_190_827 + 99_999_999_999 * (level - 100)


def level(total_score: int) -> dict:
    current = 1
    while current < 1000 and _score_for_level(current + 1) <= total_score:
        current += 1
    low, high = _score_for_level(current), _score_for_level(current + 1)
    progress = int((total_score - low) / (high - low) * 100)
    return {"current": current, "progress": min(max(progress, 0), 99)}


def statistics(row: dict, mode: int) -> dict:
    rank = row.get("rank") or None
    return {
        "ranked_score": row["rscore"],
        "total_score": row["tscore"],
        "pp": row["pp"],
        "global_rank": rank,
        "country_rank": row.get("country_rank") or None,
        "is_ranked": rank is not None,
        "hit_accuracy": row["acc"],
        "play_count": row["plays"],
        "play_time": row["playtime"],
        "total_hits": row.get("total_hits", 0),
        "maximum_combo": row["max_combo"],
        "replays_watched_by_others": row.get("replay_views", 0),
        "grade_counts": {
            "ssh": row["xh_count"],
            "ss": row["x_count"],
            "sh": row["sh_count"],
            "s": row["s_count"],
            "a": row["a_count"],
        },
        "level": level(row["tscore"]),
        "rank_history": {"mode": RULESETS[mode % 4], "data": []},
    }


_MOD_ACRONYMS = (
    (Mods.NOFAIL, "NF"), (Mods.EASY, "EZ"), (Mods.TOUCHDEVICE, "TD"), (Mods.HIDDEN, "HD"),
    (Mods.HARDROCK, "HR"), (Mods.PERFECT, "PF"), (Mods.SUDDENDEATH, "SD"),
    (Mods.NIGHTCORE, "NC"), (Mods.DOUBLETIME, "DT"), (Mods.RELAX, "RX"),
    (Mods.HALFTIME, "HT"), (Mods.FLASHLIGHT, "FL"), (Mods.SPUNOUT, "SO"),
    (Mods.AUTOPILOT, "AP"), (Mods.FADEIN, "FI"), (Mods.RANDOM, "RD"), (Mods.MIRROR, "MR"),
    (Mods.KEY1, "1K"), (Mods.KEY2, "2K"), (Mods.KEY3, "3K"), (Mods.KEY4, "4K"),
    (Mods.KEY5, "5K"), (Mods.KEY6, "6K"), (Mods.KEY7, "7K"), (Mods.KEY8, "8K"),
    (Mods.KEY9, "9K"), (1 << 29, "SV2"),
)


def mods(bits: int, lazer_mods: str | None = None) -> list[dict]:
    """The mods of a score; lazer_mods (JSON) only when it was played in lazer."""
    if lazer_mods is not None:
        return json.loads(lazer_mods)
    names = [name for bit, name in _MOD_ACRONYMS if bits & bit]
    # stable sets the weaker mod together with the stronger one
    for strong, weak in (("NC", "DT"), ("PF", "SD")):
        if strong in names and weak in names:
            names.remove(weak)
    # Classic marks a play made in stable, like on the official server
    return [{"acronym": name} for name in [*names, "CL"]]


def hits(row: dict, ruleset: int) -> tuple[dict, dict]:
    """(statistics, maximum_statistics) from the counts of stable."""
    n300, n100, n50, miss = row["n300"], row["n100"], row["n50"], row["nmiss"]
    geki, katu = row["ngeki"], row["nkatu"]
    if ruleset == 1:
        return (
            {"great": n300, "ok": n100, "miss": miss},
            {"great": n300 + n100 + miss},
        )
    if ruleset == 2:
        return (
            {"great": n300, "large_tick_hit": n100, "small_tick_hit": n50,
             "small_tick_miss": katu, "miss": miss},
            {"great": n300 + miss, "large_tick_hit": n100, "small_tick_hit": n50 + katu},
        )
    if ruleset == 3:
        return (
            {"perfect": geki, "great": n300, "good": katu, "ok": n100, "meh": n50, "miss": miss},
            {"perfect": geki + n300 + katu + n100 + n50 + miss},
        )
    return (
        {"great": n300, "ok": n100, "meh": n50, "miss": miss},
        {"great": n300 + n100 + n50 + miss},
    )


def beatmap(row: dict, ruleset: int) -> dict:
    return {
        "id": row["map_id"],
        "beatmapset_id": row["set_id"],
        "version": row["version"],
        "status": MAP_STATUS.get(row["map_status"], "graveyard"),
        "checksum": row["md5"],
        "mode": RULESETS[row["map_mode"]],
        "mode_int": row["map_mode"],
        "convert": row["map_mode"] != ruleset,
        "difficulty_rating": row["diff"],
        "total_length": row["total_length"],
        "max_combo": row["map_max_combo"],
        "bpm": row["bpm"],
        "cs": row["cs"],
        "ar": row["ar"],
        "accuracy": row["od"],
        "drain": row["hp"],
        "playcount": row["plays"],
        "passcount": row["passes"],
        "last_updated": _date(row["last_update"]),
    }


def beatmapset(row: dict) -> dict:
    base = f"https://assets.ppy.sh/beatmaps/{row['set_id']}/covers"
    return {
        "id": row["set_id"],
        "artist": row["artist"],
        "artist_unicode": row["artist"],
        "title": row["title"],
        "title_unicode": row["title"],
        "creator": row["creator"],
        "status": MAP_STATUS.get(row.get("map_status", row.get("status")), "graveyard"),
        "covers": {
            f"{name}{size}": f"{base}/{name}{size}.jpg"
            for name in ("cover", "card", "list") for size in ("", "@2x")
        },
    }


def score(row: dict, beatmap_id: int, *, user: dict | None = None) -> dict:
    ruleset = row["mode"] % 4
    passed, counts = row["status"] != 0, row["status"] != 4  # 4: with mods that do not count
    stats, maximum = hits(row, ruleset)
    grade = row["grade"] if row["grade"] in ("XH", "X", "SH", "S", "A", "B", "C", "D") else "D"
    return {
        "id": row["id"],
        "legacy_score_id": row["id"],
        "user_id": row["userid"],
        "beatmap_id": beatmap_id,
        "ruleset_id": ruleset,
        # the number from stable, so both clients show the same leaderboard
        "total_score": row["score"],
        # the client reads this one as 32 bits and would refuse the whole list
        "legacy_total_score": min(row["score"], 2**31 - 1),
        "accuracy": row["acc"] / 100,
        "pp": float(row["pp"]) if counts else None,
        "max_combo": row["max_combo"],
        "rank": grade if passed else "F",
        "passed": passed,
        "ranked": counts and row["map_status"] in (2, 3),
        "preserve": True,
        "processed": True,
        "has_replay": row.get("has_replay", False),
        "pinned": bool(row.get("pinned")),
        "tsg_season": row.get("season"),
        "mods": mods(row["mods"], row.get("lazer_mods")),
        "statistics": stats,
        "maximum_statistics": maximum,
        "ended_at": _date(row["play_time"]),
        "user": user,
    }


# --- what the endpoints use -----------------------------------------------


# bancho has no row for a player before the first play with cheats
NOTHING_PLAYED = dict.fromkeys(
    ("rscore", "tscore", "pp", "acc", "plays", "playtime", "max_combo",
     "xh_count", "x_count", "sh_count", "s_count", "a_count"), 0,
)


async def _player(user_id: int) -> dict | None:
    if user_id < 3:
        return None
    async with _player_requests:
        cached = _players.get(user_id)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        answer = await _v1("get_player_info", scope="all", id=user_id)
    player = answer["player"] if answer else None
    if len(_players) > 5000:
        _players.clear()
    _players[user_id] = (time.monotonic() + PLAYER_CACHE_TTL, player)
    return player


async def _profile_counts(user_id: int, mode: int) -> dict:
    cached = _counts.get((user_id, mode))
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]
    answer = await _lazer("profile_counts", user_id=user_id, mode=mode)
    if len(_counts) > 5000:
        _counts.clear()
    _counts[user_id, mode] = (time.monotonic() + PLAYER_CACHE_TTL, answer)
    return answer


async def pin_score(user_id: int, score_id: int, *, pin: bool) -> None:
    await write("pin", user_id=user_id, score_id=score_id, pin=pin)
    # the number next to the section on the profile
    for key in [key for key in _counts if key[0] == user_id]:
        del _counts[key]


async def clan_by_id(clan_id: int) -> dict | None:
    if not clan_id:
        return None
    cached = _clans.get(clan_id)
    if cached is None or cached[0] <= time.monotonic():
        row = await _v1("get_clan", id=clan_id)
        found = (
            clan({"clan_id": row["id"], "clan_name": row["name"], "clan_tag": row["tag"]})
            if row else None
        )
        cached = _clans[clan_id] = (time.monotonic() + CLAN_CACHE_TTL, found)
    return cached[1]


def _all_statistics(player: dict) -> dict[str, dict]:
    return {
        name: statistics(player["stats"][str(mode)], mode)
        for mode, name in enumerate(RULESETS)
        if str(mode) in player["stats"]
    }


async def _user(player: dict, mode: int) -> dict:
    info = player["info"]
    everything = _all_statistics(player)
    return {
        **user_compact(
            info["id"], info["name"], info["country"], info["priv"],
            await clan_by_id(info.get("clan_id", 0)),
        ),
        "is_admin": is_admin(info["priv"]),
        "is_staff": is_staff(info["priv"]),
        "tsg_nominator": bool(info["priv"] & int(Privileges.NOMINATOR)),
        "is_restricted": False,
        "playmode": RULESETS[mode % 4],
        # only the TSG client knows this one
        "tsg_variant": variant_name(mode),
        "join_date": _date(info["creation_time"]),
        "last_visit": _date(info["latest_activity"]),
        "cover_url": await site.cover_url(
            info["id"], has_banner=bool(info["priv"] & int(Privileges.SUPPORTER)),
        ),
        # the client draws only the sections named here
        "profile_order": ["top_ranks", "historical"],
        "statistics": (
            statistics(player["stats"][str(mode)], mode) if str(mode) in player["stats"]
            else statistics(NOTHING_PLAYED, mode) if mode >= CHEAT_MODES["cheat"]
            else None
        ),
        "statistics_rulesets": everything,
    }


async def user_id_by_name(name: str) -> int | None:
    answer = await _v1("get_player_info", scope="info", name=name)
    return answer["player"]["info"]["id"] if answer else None


async def profile(
    user_id: int, mode: int | None = None, *,
    sections: bool = False, variant: str | None = None,
) -> dict | None:
    player = await _player(user_id)
    if player is None:
        return None
    if mode is None:
        mode = player["info"]["preferred_mode"] % 4
        # a player of mania in the relax ranking still has a relax profile
        if variant_mode(mode, variant) is None:
            mode = 0
    found = variant_mode(mode, variant)
    mode = mode if found is None else found
    result = await _user(player, mode)
    if sections:
        extra = await _profile_counts(user_id, mode)
        counts = extra.get("counts", {})
        result |= {
            "scores_best_count": counts.get("best", 0),
            "scores_first_count": counts.get("firsts", 0),
            "scores_recent_count": counts.get("recent", 0),
            "scores_pinned_count": counts.get("pinned", 0),
            "beatmap_playcounts_count": counts.get("most_played", 0),
            "follower_count": extra.get("followers", 0),
            "monthly_playcounts": [
                {"start_date": m["month"], "count": m["plays"]} for m in extra.get("months", [])
            ],
        }
        result |= _site_profile(extra, result)
        ranks = extra.get("ranks") or []
        if ranks and result["statistics"]:
            # the website writes today's rank once a day
            ranks = [*ranks[:-1], ranks[-1] or result["statistics"]["global_rank"] or 0]
            history = {"mode": RULESETS[mode % 4], "data": ranks}
            result["rank_history"] = result["statistics"]["rank_history"] = history
        # not in the api of lazer, only the client of TSG reads it
        result["tsg_pp_history"] = extra.get("pp")
    return result


# sections with uploaded maps, by the status of a set
MAP_SECTIONS = {
    "ranked": ("ranked", "approved"), "loved": ("loved",),
    "pending": ("pending", "qualified"), "graveyard": ("graveyard",),
}
MAP_STATUS_ORDER = ("ranked", "approved", "loved", "qualified", "pending", "graveyard")


def set_status(statuses: set[str]) -> str:
    """A set takes its status from the best of its difficulties."""
    return next((status for status in MAP_STATUS_ORDER if status in statuses), "pending")


def _awarded(value: str | None, fallback: str) -> str:
    """The website keeps the date of a badge as it was typed, day first."""
    try:
        return datetime.strptime(value or "", "%d.%m.%Y").replace(tzinfo=UTC).isoformat()
    except ValueError:
        return fallback


def _site_profile(extra: dict, user: dict) -> dict:
    """The part of a profile that players set on the website or get for playing."""
    joined = user["join_date"]
    sets: dict[int, set[str]] = {}
    for row in extra.get("maps", []):
        sets.setdefault(row["set_id"], set()).add(MAP_STATUS.get(row["status"], "graveyard"))
    uploaded = [set_status(statuses) for statuses in sets.values()]
    maps = {
        name: sum(status in wanted for status in uploaded)
        for name, wanted in MAP_SECTIONS.items()
    } | {"favourite": extra.get("favourites", 0)}
    title = extra.get("title")
    has = {
        "recent_activity": user["scores_first_count"],
        "medals": extra.get("medals"),
        "beatmaps": any(maps.values()),
    }
    return {
        "user_achievements": [
            {
                # bancho does not know when; nobody sees the date, but the client wants one
                "achievement_id": medal["id"], "achieved_at": joined,
                "slug": medal["file"], "name": medal["name"], "description": medal["desc"],
            }
            for medal in extra.get("medals", [])
        ],
        "badges": [
            {
                "awarded_at": _awarded(badge["awarded_date"], joined),
                "description": badge["caption"] or "",
                "image_url": site.badge_url(badge["image"]),
                "image@2x_url": site.badge_url(badge["image"]),
                "url": badge["link"] or "",
            }
            for badge in extra.get("badges", [])
        ],
        "groups": [
            {
                "id": 1, "identifier": "tsg", "name": title, "short_name": title,
                "colour": "#ff66ab", "has_listing": False, "has_playmodes": False,
                "is_probationary": False, "playmodes": None,
            },
        ] if title else [],
        "discord": extra.get("discord"),
        "comments_count": extra.get("comments", 0),
        "is_online": extra.get("online", False),
        **{f"{name}_beatmapset_count": count for name, count in maps.items()},
        "profile_order": [
            name for name in ("recent_activity", "top_ranks", "medals", "historical", "beatmaps")
            if has.get(name, True)
        ],
    }


async def users(ids: list[int], mode: int | None = None) -> list[dict]:
    found = await asyncio.gather(*(profile(i, mode) for i in dict.fromkeys(ids)))
    return [user for user in found if user is not None]


async def friends(user_id: int) -> list[dict]:
    answer = await _lazer("friends", user_id=user_id)
    return await _relations(answer.get("friends", []))


async def friend_ids(user_id: int) -> set[int]:
    return {row["id"] for row in (await _lazer("friends", user_id=user_id)).get("friends", [])}


async def _blocked(answer: dict) -> list[dict]:
    rows = [{"id": i, "mutual": False} for i in answer.get("blocks", [])]
    return [{**relation, "relation_type": "block"} for relation in await _relations(rows)]


async def blocks(user_id: int) -> list[dict]:
    return await _blocked(await _lazer("blocks", user_id=user_id))


async def set_block(user_id: int, blocked_id: int, *, add: bool) -> dict | None:
    answer = await _lazer("block", user_id=user_id, blocked_id=blocked_id, add=add)
    return next((r for r in await _blocked(answer) if r["target_id"] == blocked_id), None)


async def _relations(rows: list[dict]) -> list[dict]:
    found = {user["id"]: user for user in await users([row["id"] for row in rows])}
    return [
        {
            "target_id": row["id"], "relation_type": "friend", "mutual": row["mutual"],
            "target": found[row["id"]],
        }
        for row in rows if row["id"] in found
    ]


async def set_friend(user_id: int, friend_id: int, *, add: bool) -> dict | None:
    """The new relation, None when there is no such player or after removing."""
    answer = await _lazer("friend", user_id=user_id, friend_id=friend_id, add=add)
    # the number of followers on the profile changed
    for key in [key for key in _counts if key[0] == friend_id]:
        del _counts[key]
    rows = [row for row in answer.get("friends", []) if row["id"] == friend_id]
    return (await _relations(rows) or [None])[0]


async def replay(score_id: int, viewer_id: int) -> bytes | None:
    """The .osr file of a score, None when there is nothing to watch."""
    try:
        response = await _get_client().post(
            "/v1/lazer/replay", json={"score_id": score_id, "user_id": viewer_id},
        )
    except httpx.HTTPError as e:
        logger.error("bancho unreachable: %r", e)
        raise BanchoUnavailable from e
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        logger.error("bancho answered %s for replay %s", response.status_code, score_id)
        raise BanchoUnavailable
    return response.content


async def player_scores(user_id: int, mode: int, scope: str, limit: int, offset: int) -> list[dict]:
    player = await _player(user_id)
    if player is None:
        return []
    info = player["info"]
    team = await clan_by_id(info.get("clan_id", 0))
    user = user_compact(info["id"], info["name"], info["country"], info["priv"], team)
    answer = await _lazer(
        "player_scores", user_id=user_id, mode=mode, scope=scope, limit=limit, offset=offset,
    )
    return [
        {
            **score(row, row["map_id"], user=user),
            "beatmap": beatmap(row, mode % 4),
            "beatmapset": beatmapset(row),
        }
        for row in answer.get("scores", [])
    ]


async def recent_activity(user_id: int, mode: int, limit: int, offset: int) -> list[dict]:
    """First places the player holds now, by the date of the play."""
    return [
        {
            "id": entry["id"],
            "createdAt": entry["ended_at"],
            "type": "rank",
            "scoreRank": entry["rank"],
            "rank": 1,
            "mode": RULESETS[entry["ruleset_id"]],
            "beatmap": {
                "title": f"{entry['beatmapset']['artist']} - {entry['beatmapset']['title']} "
                         f"[{entry['beatmap']['version']}]",
                "url": f"/b/{entry['beatmap']['id']}",
            },
            "user": {"username": entry["user"]["username"], "url": f"/u/{user_id}"},
        }
        for entry in await player_scores(user_id, mode, "firsts", limit, offset)
    ]


async def favourites(user_id: int) -> list[int]:
    return (await _lazer("favourites", user_id=user_id)).get("sets", [])


async def set_favourite(user_id: int, set_id: int, *, add: bool) -> list[int]:
    answer = await _lazer("favourite", user_id=user_id, set_id=set_id, add=add)
    for mode in range(9):  # the number on the profile changed
        _counts.pop((user_id, mode), None)
    return answer.get("sets", [])


async def map_tags(map_ids: list[int], user_id: int | None) -> list[dict]:
    answer = await _lazer("map_tags", map_ids=map_ids[:500], user_id=user_id or 0)
    return answer.get("tags", [])


async def tagged_sets(tag_id: int, limit: int, offset: int) -> list[int]:
    answer = await _lazer("tagged_sets", tag_id=tag_id, limit=limit, offset=offset)
    return answer.get("sets", [])


async def online(players: list[dict]) -> tuple[list[dict], dict[str, list]]:
    """Tell bancho who plays here, get to know who is in stable and whom of ours they watch."""
    answer = await _lazer("online", online=players)
    return answer.get("online", []), answer.get("stable_watchers", {})


async def clan_page(clan_id: int, tag: str, mode: int) -> dict | None:
    """A clan with members, the way the client expects a team."""
    found = await _lazer("clan", clan_id=clan_id, tag=tag, mode=mode)
    if not found:
        return None
    team = {
        "id": found["id"], "name": found["name"], "short_name": found["tag"],
        "flag_url": site.flag_url(found["id"], found["tag"]),
    }
    members = [
        {
            **user_compact(row["id"], row["name"], row["country"], row["priv"], team),
            "last_visit": _date(row["latest_activity"]),
            "statistics": {"pp": row["pp"], "ranked_score": row["rscore"]},
        }
        for row in found["members"]
    ]
    leader = next((m for m in members if m["id"] == found["owner"]), None)
    return {
        **team, "cover_url": None, "default_ruleset_id": mode % 4,
        "created_at": _date(found["created_at"]), "description": "", "is_open": False,
        "url": f"{settings.site_url.rstrip('/')}/clan/{found['id']}", "empty_slots": 0,
        "leader": leader or (members[0] if members else user_compact(1, "?", "xx")),
        "members": members,
        "statistics": {
            "play_count": sum(row["plays"] for row in found["members"]),
            "ranked_score": sum(row["rscore"] for row in found["members"]),
            "performance": sum(row["pp"] for row in found["members"]),
            "rank": found["rank"],
        },
    }


async def comments(set_id: int) -> list[dict]:
    return (await _lazer("comments", set_id=set_id)).get("comments", [])


async def most_played(user_id: int, mode: int, limit: int, offset: int) -> list[dict]:
    if offset + limit > 100:  # the most bancho gives
        limit = max(0, 100 - offset)
    if not limit:
        return []
    answer = await _v1("get_player_most_played", id=user_id, mode=mode, limit=offset + limit)
    return [
        {
            "beatmap_id": row["id"],
            "count": row["plays"],
            "beatmap": {
                "id": row["id"],
                "beatmapset_id": row["set_id"],
                "version": row["version"],
                "checksum": row["md5"],
                "status": MAP_STATUS.get(row["status"], "graveyard"),
                "mode_int": mode % 4,
            },
            "beatmapset": beatmapset(row),
        }
        for row in (answer or {}).get("maps", [])[offset:]
    ]


async def map_scores(
    map_id: int, mode: int, viewer: Any, *, limit: int = 50,
    mod_names: list[str] | None = None, country_only: bool = False, friends_only: bool = False,
    variant: str | None = None,
) -> dict:
    wanted = None
    names = {name.upper() for name in mod_names or ()} - CHEAT_MODS
    if variant in ("relax", "autopilot"):
        names.add("RX" if variant == "relax" else "AP")
    if variant in CHEAT_MODES:
        found = variant_mode(mode, variant)
        if found is None:
            return {"score_count": 0, "scores": [], "user_score": None}
        mode = found
        if names - {"RX", "CL"}:
            wanted = mods_to_bitmask([{"acronym": name} for name in names])
    elif names:
        # relax and autopilot are separate leaderboards here
        if "RX" in names and mode != 3:
            mode += 4
        elif "AP" in names and mode == 0:
            mode = 8
        if names - {"RX", "AP", "CL"} or mode < 4:
            wanted = mods_to_bitmask([{"acronym": name} for name in names])

    payload = {
        "map_id": map_id, "mode": mode, "limit": limit, "mods": wanted,
        "user_id": viewer.id if viewer else None,
        "country": viewer.country_acronym.lower() if viewer and country_only else None,
        "friends": friends_only,
    }
    answer = await _lazer("map_scores", **payload)

    def convert(row: dict) -> dict:
        user = user_compact(row["userid"], row["name"], row["country"], team=clan(row))
        return score(row, map_id, user=user)

    own = answer.get("own")
    return {
        "score_count": answer.get("count", 0),
        "scores": [convert(row) for row in answer.get("scores", [])],
        "user_score": (
            {"position": own["position"], "score": convert(own["score"])} if own else None
        ),
    }


async def rankings(
    mode: int, sort: str, page: int, size: int, country: str | None, season: int | None = None,
) -> dict:
    """`season`: only for modes with cheats, the one which is on when it is left out."""
    params = {"sort": sort, "mode": mode, "limit": size + 1, "offset": (page - 1) * size}
    rows, seasons = None, {}
    if mode >= 12:
        answer = await _lazer(
            "season_ranking", kind="cheat", season=season, mode=mode, limit=size + 1, offset=params["offset"],
        )
        if "rows" in answer:
            rows, seasons = answer["rows"], {"tsg_seasons": answer["seasons"], "tsg_season": answer["season"]}
    if country:
        params["country"] = country.lower()
    if rows is None:
        rows = (await _v1("get_leaderboard", **params) or {}).get("leaderboard", [])
    ranking = []
    for position, row in enumerate(rows[:size], start=(page - 1) * size + 1):
        entry = statistics({**row, "rank": position}, mode)
        entry["user"] = user_compact(
            row["player_id"], row["name"], row["country"], team=clan(row),
        ) | {"tsg_variant": variant_name(mode)}
        ranking.append(entry)
    more = len(rows) > size
    return {
        "ranking": ranking,
        "cursor": {"page": page + 1} if more else None,
        "total": (page - 1) * size + len(rows),
        **seasons,
    }


async def tilt_ranking(season: int | None) -> dict:
    answer = await _lazer("season_ranking", kind="tilt", season=season)
    return {
        "seasons": answer["seasons"], "season": answer["season"],
        "ranking": [
            {
                "user": user_compact(row["id"], row["name"], row["country"]),
                "nerves": row["nerves"], "won": row["won"], "lost": row["lost"],
            }
            for row in answer["rows"]
        ],
    }


async def countries(mode: int) -> list[dict]:
    totals: dict[str, dict] = {}
    offset = 0
    while offset < 1000:
        answer = await _v1("get_leaderboard", sort="pp", mode=mode, limit=100, offset=offset)
        rows = (answer or {}).get("leaderboard", [])
        for row in rows:
            code = row["country"].upper()
            entry = totals.setdefault(
                code,
                {"code": code, "active_users": 0, "play_count": 0,
                 "ranked_score": 0, "performance": 0},
            )
            entry["active_users"] += 1
            entry["play_count"] += row["plays"]
            entry["ranked_score"] += row["rscore"]
            entry["performance"] += row["pp"]
        if len(rows) < 100:
            break
        offset += 100
    return sorted(totals.values(), key=lambda c: c["performance"], reverse=True)


async def search(name: str, limit: int) -> list[dict]:
    if len(name) < 2:
        return []
    answer = await _v1("search_players", q=name)
    ids = [row["id"] for row in (answer or {}).get("result", []) if row["id"] >= 3][:limit]
    return await users(ids)


# --- saving scores --------------------------------------------------------


async def map_file(md5: str) -> dict | None:
    """{"id", "status", "mode", "osu" (base64)} of one exact version of a map."""
    return await _lazer("map_file", md5=md5) or None


class SubmitRefused(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"bancho answered {status}")
        self.status = status


async def submit(payload: dict) -> dict:
    try:
        # longer than usual: pp, rankings and announcements happen in between
        response = await _get_client().post("/v1/lazer/submit", json=payload, timeout=25.0)
    except httpx.HTTPError as e:
        logger.error("bancho did not confirm a score: %r", e)
        raise BanchoUnavailable from e
    if response.status_code != 200:
        logger.error("bancho refused a score: %s %s", response.status_code, response.text[:200])
        raise SubmitRefused(response.status_code)

    answer = response.json()
    row = answer["score"]
    # the client asks for the new numbers right after this
    _players.pop(row["userid"], None)
    for mode in range(9):
        _counts.pop((row["userid"], mode), None)
    user = user_compact(row["userid"], row["name"], row["country"])
    return {
        **score(row, answer["map_id"], user=user),
        "position": answer["position"],
        "medals": answer.get("medals", []),
    }
