"""User endpoints, read from bancho."""

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from fastapi import status

from app.services import bancho_data as data

router = APIRouter()

NOT_FOUND = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
MAX_IDS = 50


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


@router.get("/users/{user_id}/scores/{scope}")
async def get_user_scores(
    user_id: int,
    scope: str,
    mode: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100_000),
) -> list[dict]:
    if scope not in ("best", "firsts", "recent", "pinned"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Invalid score type")
    return await data.player_scores(user_id, data.ruleset_id(mode), scope, limit, offset)


@router.get("/users/{user_id}/beatmapsets/most_played")
async def get_most_played(
    user_id: int,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100_000),
) -> list[dict]:
    player = await data.profile(user_id)
    if player is None:
        raise NOT_FOUND
    return await data.most_played(user_id, data.ruleset_id(player["playmode"]), limit, offset)


@router.get("/users/{user_id}/{kind}/{section}", include_in_schema=False)
async def empty_section(user_id: int, kind: str, section: str) -> list:
    """Uploaded maps, kudosu and the like: sections TSG has nothing for."""
    return []


@router.get("/users/{user_id}/recent_activity", include_in_schema=False)
async def recent_activity(user_id: int) -> list:
    return []


@router.get("/users/{user_id}")
@router.get("/users/{user_id}/", include_in_schema=False)
@router.get("/users/{user_id}/{mode}")
async def get_user(user_id: str, mode: str | None = None, key: str | None = Query(None)) -> dict:
    if key == "username" or not user_id.isdigit():
        found = await data.user_id_by_name(user_id.removeprefix("@"))
    else:
        found = int(user_id)
    wanted = data.ruleset_id(mode) if mode else None
    user = await data.profile(found, wanted, sections=True) if found else None
    if user is None:
        raise NOT_FOUND
    return user
