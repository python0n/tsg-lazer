"""User endpoints, read from bancho."""

import logging
from datetime import UTC
from datetime import datetime
from typing import Literal

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from fastapi import status

from app.api.deps import DbSession
from app.api.deps import OptionalUser
from app.models.user import User
from app.services import bancho_data as data
from app.services import maps
from app.services.hub_state import get_hub_state_service

logger = logging.getLogger(__name__)
router = APIRouter()

NOT_FOUND = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
MAX_IDS = 50
Variant = Literal["normal", "relax", "autopilot", "cheat", "cheatrelax"]


def _ids(request: Request) -> list[int]:
    return [int(i) for i in request.query_params.getlist("ids[]") if i.isdigit()][:MAX_IDS]


@router.get("/users")
@router.get("/users/", include_in_schema=False)
async def get_users(request: Request) -> dict:
    return {"users": await data.users(_ids(request))}


@router.get("/users/lookup")
@router.get("/users/lookup/", include_in_schema=False)
async def lookup_users(request: Request, ruleset_id: int | None = Query(None, ge=0, le=3)) -> dict:
    found = await data.users(_ids(request), ruleset_id)
    for user in found:
        stats = user.pop("statistics") or {}
        user.pop("statistics_rulesets")
        if ruleset_id is not None:
            user["global_rank"] = {"rank": stats.get("global_rank"), "ruleset_id": ruleset_id}
    return {"users": found}


@router.get("/users/search")
async def search_users(
    query: str = Query(..., min_length=1, max_length=50),
    limit: int = Query(8, ge=1, le=20),
) -> list[dict]:
    return await data.search(query.strip(), limit)


async def _shown_mode(user_id: int, mode: str | None, variant: str | None) -> int | None:
    """The mode a profile is open in; older clients do not say it."""
    player = await data.profile(user_id)
    if player is None:
        raise NOT_FOUND
    return data.variant_mode(data.ruleset_id(mode or player["playmode"]), variant)


@router.get("/users/{user_id}/scores/{scope}")
async def get_user_scores(
    user_id: int,
    scope: str,
    mode: str | None = Query(None),
    variant: Variant | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100_000),
) -> list[dict]:
    if scope not in ("best", "firsts", "recent", "pinned"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Invalid score type")
    found = data.variant_mode(data.ruleset_id(mode), variant)
    if found is None:
        return []
    return await data.player_scores(user_id, found, scope, limit, offset)


@router.get("/users/{user_id}/beatmapsets/most_played")
async def get_most_played(
    user_id: int,
    mode: str | None = Query(None),
    variant: Variant | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100_000),
) -> list[dict]:
    found = await _shown_mode(user_id, mode, variant)
    return await data.most_played(user_id, found, limit, offset) if found is not None else []


@router.get("/users/{user_id}/beatmapsets/{section}")
async def get_user_beatmapsets(
    viewer: OptionalUser,
    user_id: int,
    section: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100_000),
) -> list[dict]:
    if await data.profile(user_id) is None:
        raise NOT_FOUND
    return await maps.of_player(user_id, section, limit, offset, viewer.id if viewer else None)


@router.get("/users/{user_id}/{kind}/{section}", include_in_schema=False)
async def empty_section(user_id: int, kind: str, section: str) -> list:
    """Kudosu and the like: sections TSG has nothing for."""
    return []


@router.get("/users/{user_id}/recent_activity")
async def recent_activity(
    user_id: int,
    mode: str | None = Query(None),
    variant: Variant | None = Query(None),
    limit: int = Query(5, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100_000),
) -> list[dict]:
    found = await _shown_mode(user_id, mode, variant)
    return await data.recent_activity(user_id, found, limit, offset) if found is not None else []


async def _seen_in_lazer(db: DbSession, user: dict) -> dict:
    """bancho knows only about stable; somebody playing lazer is online too."""
    try:
        presence = await (await get_hub_state_service()).get_presence(user["id"])
    except Exception as e:  # noqa: BLE001 (redis; the profile matters more)
        logger.warning("presence of %s: %r", user["id"], e)
        presence = None
    mirror = await db.get(User, user["id"])
    if mirror is not None and mirror.last_visit is not None:
        visit = mirror.last_visit.replace(tzinfo=UTC)
        if visit > datetime.fromisoformat(user["last_visit"]):
            user["last_visit"] = visit.isoformat()
    user["is_online"] = user["is_online"] or presence is not None
    return user


@router.get("/users/{user_id}")
@router.get("/users/{user_id}/", include_in_schema=False)
@router.get("/users/{user_id}/{mode}")
async def get_user(
    db: DbSession, user_id: str, mode: str | None = None, key: str | None = Query(None),
    variant: Variant | None = Query(None),
) -> dict:
    if key == "username" or not user_id.isdigit():
        found = await data.user_id_by_name(user_id.removeprefix("@"))
    else:
        found = int(user_id)
    wanted = data.ruleset_id(mode) if mode else None
    user = await data.profile(found, wanted, sections=True, variant=variant) if found else None
    if user is None:
        raise NOT_FOUND
    return await _seen_in_lazer(db, user)
