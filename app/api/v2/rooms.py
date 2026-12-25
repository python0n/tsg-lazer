"""Multiplayer rooms: the list of them, plays in them and their results.

Everything that happens inside a room goes through the hub (`app.api.hubs.multiplayer`).
"""

from datetime import datetime
from typing import Annotated
from typing import Literal

from fastapi import APIRouter
from fastapi import Form
from fastapi import HTTPException
from fastapi import Path
from fastapi import Query
from fastapi import status
from fastapi.responses import JSONResponse

from app.api.deps import ActiveUser
from app.api.deps import CurrentUser
from app.api.deps import DbSession
from app.api.v2.beatmaps import create_score_token
from app.api.v2.schemas import ScoreSubmissionRequest
from app.api.v2.schemas import ScoreTokenResponse
from app.api.v2.scores import submit_score
from app.models.score import PlayToken
from app.protocol.enums import MatchType
from app.protocol.enums import MultiplayerRoomState
from app.protocol.enums import QueueMode
from app.protocol.models import APIMod
from app.protocol.models import MultiplayerPlaylistItem
from app.services import bancho_data
from app.services import maps
from app.services import rooms

router = APIRouter()

RoomId = Annotated[int, Path(ge=1, le=2**53)]
ItemId = Annotated[int, Path(ge=1, le=2**53)]
SHOWN_PLAYERS = 12


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _mods(mods: list[APIMod]) -> list[dict]:
    return [{"acronym": m.acronym, "settings": m.settings or {}} for m in mods]


async def _item(item: MultiplayerPlaylistItem, room_id: int) -> dict:
    described = rooms.map_description(item.beatmap_id)
    if described is None and (described := await maps.lookup(map_id=item.beatmap_id)) is not None:
        rooms.remember_map(described)
    return {
        "id": item.id, "room_id": room_id, "owner_id": item.owner_id, "beatmap_id": item.beatmap_id,
        "ruleset_id": item.ruleset_id, "required_mods": _mods(item.required_mods),
        "allowed_mods": _mods(item.allowed_mods), "freestyle": item.freestyle,
        "expired": item.expired, "playlist_order": item.playlist_order,
        "played_at": _time(item.played_at),
        "beatmap": described or {"id": item.beatmap_id, "checksum": item.beatmap_checksum},
    }


def _host(room: rooms.Room) -> int:
    if room.data.host is not None:
        return room.data.host.user_id
    return room.creator if room.shared else room.seen[0]


async def _room(room: rooms.Room, people: dict[int, dict], *, whole: bool = False) -> dict:
    settings, playlist = room.settings, room.data.playlist
    waiting = [i for i in playlist if not i.expired] or playlist
    inside = [u.user_id for u in room.users]
    # a room made by a referee may be empty
    shown = inside or ([] if room.shared else room.seen)
    return {
        "id": room.id,
        "name": settings.name,
        "host": people.get(_host(room)),
        "category": "normal",
        "type": MatchType(settings.match_type).name.lower(),
        "status": "idle" if room.data.state in (
            MultiplayerRoomState.OPEN, MultiplayerRoomState.CLOSED,
        ) else "playing",
        "queue_mode": QueueMode(settings.queue_mode).name.lower(),
        "shared": room.shared,
        "has_password": bool(settings.password),
        "max_participants": settings.max_participants,
        "participant_count": len(shown),
        "recent_participants": [people[i] for i in shown[:SHOWN_PLAYERS] if i in people],
        "auto_start_duration": int(settings.auto_start_duration.total_seconds()),
        "auto_skip": settings.auto_skip,
        "starts_at": _time(room.created),
        "ends_at": _time(room.ended),
        "channel_id": room.data.channel_id,
        "current_playlist_item": await _item(room.current, room.id),
        "playlist": [await _item(i, room.id) for i in playlist] if whole else [],
        "playlist_item_stats": {
            "count_active": sum(not i.expired for i in playlist), "count_total": len(playlist),
            "ruleset_ids": sorted({i.ruleset_id for i in playlist}),
        },
        "difficulty_range": {
            "min": min(i.star_rating for i in waiting), "max": max(i.star_rating for i in waiting),
        },
    }


async def _people(found: list[rooms.Room]) -> dict[int, dict]:
    wanted = set()
    for room in found:
        wanted.update(([u.user_id for u in room.users] or room.seen)[:SHOWN_PLAYERS])
        wanted.add(_host(room))
    return {u["id"]: u for u in await bancho_data.users(sorted(wanted))} if wanted else {}


def _known(room_id: int) -> rooms.Room:
    room = rooms.find(room_id)
    if room is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Room not found")
    return room


def _refused(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content={"error": message},
    )


@router.get("/rooms")
async def get_rooms(
    user: CurrentUser,
    mode: Literal["open", "ended", "participated", "owned"] = "open",
    state: Annotated[Literal["idle", "playing"] | None, Query(alias="status")] = None,
    category: str = "",
) -> list:
    if category not in ("", "normal", "realtime"):
        return []  # playlists, daily challenge: TSG does not have them
    if mode == "open":
        found = rooms.open_rooms()
        if state is not None:
            idle = MultiplayerRoomState.OPEN
            found = [r for r in found if (r.data.state == idle) == (state == "idle")]
    else:
        found = rooms.ended_rooms()
        if mode == "participated":
            found = [r for r in rooms.open_rooms() + found if user.id in r.seen]
        elif mode == "owned":
            found = [r for r in rooms.open_rooms() + found if r.seen and r.seen[0] == user.id]
    found = found[:50]
    people = await _people(found)
    return [await _room(room, people) for room in found]


@router.get("/rooms/{room_id}")
async def get_room(user: CurrentUser, room_id: RoomId) -> dict:
    room = _known(room_id)
    return await _room(room, await _people([room]), whole=True)


# --- plays ----------------------------------------------------------------


@router.post("/rooms/{room_id}/playlist/{item_id}/scores", response_model=ScoreTokenResponse)
async def begin_play(
    db: DbSession,
    user: ActiveUser,
    room_id: RoomId,
    item_id: ItemId,
    beatmap_id: Annotated[int, Form()],
    beatmap_hash: Annotated[str, Form(pattern="^[0-9a-f]{32}$")],
    ruleset_id: Annotated[int, Form(ge=0, le=3)] = 0,
    version_hash: Annotated[str, Form(max_length=64)] = "",
) -> ScoreTokenResponse | JSONResponse:
    """The same as before a play outside of a room."""
    room = rooms.room_of(user.id)
    if room is None or room.id != room_id or room.settings.playlist_item_id != item_id:
        return _refused("this map is not being played in your room")
    item, chosen = room.current, room.user(user.id)
    if beatmap_id != (chosen.beatmap_id or item.beatmap_id):
        return _refused("this map is not being played in your room")
    return await create_score_token(db, user, beatmap_id, beatmap_hash, ruleset_id, version_hash)


@router.put("/rooms/{room_id}/playlist/{item_id}/scores/{token_id}", response_model=None)
async def end_play(
    db: DbSession,
    user: ActiveUser,
    room_id: RoomId,
    item_id: ItemId,
    token_id: Annotated[int, Path(ge=1, lt=2**63)],
    sent: ScoreSubmissionRequest,
) -> JSONResponse | dict:
    """Saved like any other play, and shown in the results of the room."""
    token = await db.get(PlayToken, token_id)
    if token is None or token.user_id != user.id:
        return _refused("invalid token")
    saved = await submit_score(db, user, token.beatmap_id, token_id, sent)
    room = rooms.find(room_id)
    if isinstance(saved, dict) and room is not None and user.id in room.seen:
        room.add_score(
            item_id, user.id, saved, [APIMod(m.acronym, m.settings or {}) for m in sent.mods],
        )
        if room.shared and not saved["passed"]:
            await room.failed(user.id)
    return saved


def _results(room_id: int, item_id: int) -> list[dict]:
    """From the best one."""
    scores = _known(room_id).scores.get(item_id, {}).values()
    ordered = sorted(scores, key=lambda s: (-s["total_score"], s["id"]))
    return [{**score, "position": place} for place, score in enumerate(ordered, 1)]


def _with_neighbours(results: list[dict], wanted: dict | None) -> dict:
    if wanted is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    place = wanted["position"] - 1
    return {**wanted, "scores_around": {
        # both from the nearest one
        "higher": {"scores": results[:place][::-1], "params": {}},
        "lower": {"scores": results[place + 1 :], "params": {}},
    }}


@router.get("/rooms/{room_id}/playlist/{item_id}/scores")
async def get_results(user: CurrentUser, room_id: RoomId, item_id: ItemId) -> dict:
    results = _results(room_id, item_id)
    return {
        "scores": results, "total": len(results), "params": {},
        "user_score": next((s for s in results if s["user_id"] == user.id), None),
    }


@router.get("/rooms/{room_id}/playlist/{item_id}/scores/users/{user_id}")
async def get_result_of_player(
    user: CurrentUser, room_id: RoomId, item_id: ItemId, user_id: int,
) -> dict:
    results = _results(room_id, item_id)
    return _with_neighbours(results, next((s for s in results if s["user_id"] == user_id), None))


@router.get("/rooms/{room_id}/playlist/{item_id}/scores/{score_id}")
async def get_result(user: CurrentUser, room_id: RoomId, item_id: ItemId, score_id: int) -> dict:
    results = _results(room_id, item_id)
    return _with_neighbours(results, next((s for s in results if s["id"] == score_id), None))


@router.get("/rooms/{room_id}/leaderboard")
async def get_room_leaderboard(user: CurrentUser, room_id: RoomId) -> dict:
    """Everybody's plays in the room added up."""
    totals: dict[int, dict] = {}
    for scores in _known(room_id).scores.values():
        for user_id, score in scores.items():
            entry = totals.setdefault(user_id, {
                "user_id": user_id, "room_id": room_id, "user": score["user"], "attempts": 0,
                "completed": 0, "total_score": 0, "accuracy": 0.0, "pp": 0.0,
            })
            entry["attempts"] += 1
            entry["completed"] += score["passed"]
            entry["total_score"] += score["total_score"]
            entry["accuracy"] += score["accuracy"]
            entry["pp"] += score["pp"] or 0
    ordered = sorted(totals.values(), key=lambda e: -e["total_score"])
    for place, entry in enumerate(ordered, 1):
        entry["accuracy"] /= entry["attempts"]
        entry["position"] = place
    return {"leaderboard": ordered, "user_score": totals.get(user.id)}
