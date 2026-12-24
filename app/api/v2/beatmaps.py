"""Beatmap and beatmapset endpoints."""

import asyncio
import re
from datetime import UTC
from datetime import datetime
from typing import Literal

from fastapi import APIRouter
from fastapi import Form
from fastapi import HTTPException
from fastapi import Path
from fastapi import Query
from fastapi import Request
from fastapi import status
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse

from app.api.deps import ActiveUser
from app.api.deps import DbSession
from app.api.deps import OptionalUser
from app.api.hubs.metadata import broadcast_beatmap_updates
from app.api.v2.schemas import ScoreTokenResponse
from app.core.config import get_settings
from app.models.score import PlayToken
from app.services import bancho_data
from app.services import maps
from app.services import replays
from app.services import tags
from app.services.bancho import BanchoUnavailable

router = APIRouter()


@router.get("/beatmaps/lookup")
async def lookup_beatmap(
    user: OptionalUser,
    checksum: str | None = Query(None, min_length=32, max_length=32),
    id: int | None = Query(None),  # noqa: A002 (name from the osu! api)
) -> dict:
    """A map by its hash (what the client does on import) or id."""
    found = None
    if checksum:
        found = await maps.lookup(checksum=checksum.lower())
    if found is None and id is not None:
        found = await maps.lookup(map_id=id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Beatmap not found")
    return await tags.on_map(found, user.id if user else None)


@router.get("/beatmaps")
@router.get("/beatmaps/", include_in_schema=False)
async def get_beatmaps(request: Request) -> dict:
    """Several maps at once, for what others play and for multiplayer."""
    ids = [int(i) for i in request.query_params.getlist("ids[]") if i.isdigit()][:50]
    busy = asyncio.Semaphore(4)

    async def one(map_id: int) -> dict | None:
        async with busy:
            try:
                return await maps.lookup(map_id=map_id)
            except BanchoUnavailable:
                return None  # the others are still worth showing

    found = await asyncio.gather(*map(one, dict.fromkeys(ids)))
    return {"beatmaps": [entry for entry in found if entry is not None]}


@router.get("/beatmaps/{beatmap_id}")
async def get_beatmap(user: OptionalUser, beatmap_id: int) -> dict:
    found = await maps.lookup(map_id=beatmap_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Beatmap not found")
    return await tags.on_map(found, user.id if user else None)


@router.get("/beatmapsets/search")
async def search_beatmapsets(
    user: OptionalUser,
    q: str | None = Query(None, max_length=200),
    m: int | None = Query(None, ge=0, le=3),
    s: str = Query("leaderboard"),
    sort: str = Query("relevance_desc"),
    page: int = Query(1, alias="cursor[page]", ge=1, le=1000),
) -> dict:
    tag = tags.searched(q)
    if tag is not None:
        found = await maps.tagged(tag, page)
    else:
        found = await maps.search(q, m, s, sort, page, user.id if user else None)
    if user is None:
        return found
    liked = set(await bancho_data.favourites(user.id))
    return {
        **found,
        "beatmapsets": [
            {**entry, "has_favourited": entry["id"] in liked} for entry in found["beatmapsets"]
        ],
    }


@router.get("/beatmapsets/lookup")
async def lookup_beatmapset(user: OptionalUser, beatmap_id: int) -> dict:
    found = await maps.lookup(map_id=beatmap_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Beatmapset not found")
    return await get_beatmapset(user, found["beatmapset_id"])


@router.get("/beatmapsets/{beatmapset_id}")
async def get_beatmapset(user: OptionalUser, beatmapset_id: int) -> dict:
    found = await maps.get_set(beatmapset_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Beatmapset not found")
    own = await bancho_data.favourites(user.id) if user else []
    found = await tags.on_set(found, user.id if user else None)
    return {**found, "has_favourited": beatmapset_id in own}


MapStatus = Literal["ranked", "approved", "qualified", "loved", "pending"]
_background: set[asyncio.Task] = set()


async def _change_status(user: ActiveUser, new_status: str, **which: int) -> dict:
    """The whole set as it is after the change, so the client can update its own copy."""
    result = await bancho_data.change_map_status(user.id, new_status, **which)
    if not result["changed"]:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail="The map could not be downloaded")
    # everybody else who has this set sees the new status without selecting it
    task = asyncio.create_task(broadcast_beatmap_updates([result["set_id"]]))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {**await get_beatmapset(user, result["set_id"]), "tsg_not_changed": result["failed"]}


@router.put("/beatmapsets/{beatmapset_id}/status")
async def set_beatmapset_status(
    user: ActiveUser,
    beatmapset_id: int = Path(ge=1, le=2_147_483_647),
    new_status: MapStatus = Query(alias="status"),
) -> dict:
    """Every difficulty at once, only for nominators."""
    return await _change_status(user, new_status, set_id=beatmapset_id)


@router.put("/beatmaps/{beatmap_id}/status")
async def set_beatmap_status(
    user: ActiveUser,
    beatmap_id: int = Path(ge=1, le=2_147_483_647),
    new_status: MapStatus = Query(alias="status"),
) -> dict:
    return await _change_status(user, new_status, map_id=beatmap_id)


@router.post("/beatmapsets/{beatmapset_id}/favourites")
async def set_favourite(
    user: ActiveUser,
    beatmapset_id: int = Path(ge=1, le=2_147_483_647),
    action: Literal["favourite", "unfavourite"] = Form(...),
) -> dict:
    """The same favourites as in stable."""
    add = action == "favourite"
    if add and await maps.get_set(beatmapset_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Beatmapset not found")
    await bancho_data.set_favourite(user.id, beatmapset_id, add=add)
    return {}


@router.get("/beatmapsets/{beatmapset_id}/download")
async def download_beatmapset(
    beatmapset_id: int = Path(ge=1, le=2_147_483_647),
    no_video: int = Query(0, alias="noVideo"),
) -> RedirectResponse:
    """The client follows the redirect, so download limits count per player."""
    return RedirectResponse(maps.download_url(beatmapset_id, bool(no_video)), status_code=302)


@router.post("/beatmaps/{beatmap_id}/solo/scores", response_model=ScoreTokenResponse)
async def create_score_token(
    db: DbSession,
    user: ActiveUser,
    beatmap_id: int,
    beatmap_hash: str = Form(..., pattern="^[0-9a-f]{32}$"),
    ruleset_id: int = Form(0, ge=0, le=3),
    version_hash: str = Form("", max_length=64),
) -> ScoreTokenResponse | JSONResponse:
    """The client asks for this right before a play; no token, no score."""
    if not (get_settings().scores_enabled or get_settings().scores_test):
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": "TSG does not save scores from lazer yet"},
        )

    found = await maps.lookup(checksum=beatmap_hash)
    if found is None:
        # adds a map nobody has played here before
        found = await bancho_data.map_file(beatmap_hash)
    if found is None or found["id"] != beatmap_id:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"error": "invalid or missing beatmap_hash"},  # the client translates it
        )

    token = PlayToken(
        user_id=user.id, beatmap_id=beatmap_id, beatmap_md5=beatmap_hash,
        ruleset_id=ruleset_id, created_at=datetime.now(UTC),
    )
    db.add(token)
    await db.flush()
    if re.fullmatch("[0-9a-f]{32}", version_hash):
        replays.note_client(user.id, token.id, version_hash)
    return ScoreTokenResponse(id=token.id, created_at=token.created_at)
