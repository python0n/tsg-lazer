"""Beatmap and beatmapset endpoints."""

from datetime import UTC
from datetime import datetime

from fastapi import APIRouter
from fastapi import Form
from fastapi import HTTPException
from fastapi import Path
from fastapi import Query
from fastapi import status
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse

from app.api.deps import ActiveUser
from app.api.deps import DbSession
from app.api.v2.schemas import ScoreTokenResponse
from app.core.config import get_settings
from app.models.score import PlayToken
from app.services import bancho_data
from app.services import maps

router = APIRouter()


@router.get("/beatmaps/lookup")
async def lookup_beatmap(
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
    return found


@router.get("/beatmaps/{beatmap_id}")
async def get_beatmap(beatmap_id: int) -> dict:
    found = await maps.lookup(map_id=beatmap_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Beatmap not found")
    return found


@router.get("/beatmapsets/search")
async def search_beatmapsets(
    q: str | None = Query(None, max_length=200),
    m: int | None = Query(None, ge=0, le=3),
    s: str = Query("leaderboard"),
    sort: str = Query("relevance_desc"),
    page: int = Query(1, alias="cursor[page]", ge=1, le=1000),
) -> dict:
    return await maps.search(q, m, s, sort, page)


@router.get("/beatmapsets/lookup")
async def lookup_beatmapset(beatmap_id: int) -> dict:
    found = await maps.lookup(map_id=beatmap_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Beatmapset not found")
    return await get_beatmapset(found["beatmapset_id"])


@router.get("/beatmapsets/{beatmapset_id}")
async def get_beatmapset(beatmapset_id: int) -> dict:
    found = await maps.get_set(beatmapset_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Beatmapset not found")
    return found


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
    return ScoreTokenResponse(id=token.id, created_at=token.created_at)
