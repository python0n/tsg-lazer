"""Beatmap and beatmapset endpoints."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi import Form
from fastapi import HTTPException
from fastapi import Query
from fastapi import status
from fastapi.responses import JSONResponse
from fastapi.responses import StreamingResponse

from app.api.deps import ActiveUser
from app.api.deps import DbSession
from app.api.v2.schemas import ScoreTokenResponse
from app.core.config import get_settings
from app.models.score import ScoreToken
from app.services import maps
from app.services.beatmaps import BeatmapService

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
    beatmapset_id: int,
    noVideo: int = Query(0, alias="noVideo"),
) -> StreamingResponse:
    """Download a beatmapset as .osz file."""
    service = BeatmapService()

    return StreamingResponse(
        service.download_beatmapset(beatmapset_id, no_video=bool(noVideo)),
        media_type="application/x-osu-beatmap-archive",
        headers={
            "Content-Disposition": f'attachment; filename="{beatmapset_id}.osz"',
        },
    )


@router.post("/beatmaps/{beatmap_id}/solo/scores", response_model=ScoreTokenResponse)
async def create_score_token(
    db: DbSession,
    user: ActiveUser,
    beatmap_id: int,
    beatmap_hash: str = Form(...),
    ruleset_id: int = Form(0),
    version_hash: str = Form(None),  # Client sends this but we don't use it currently
) -> ScoreTokenResponse:
    """Request a score token for score submission.

    Fetches beatmap from mirror if not in local database.
    Validates beatmap_hash but doesn't store it (matches official behavior).
    """
    if not get_settings().scores_enabled:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": "TSG does not save scores from lazer yet"},
        )

    service = BeatmapService(db)

    try:
        # Verify beatmap exists (fetches from mirror if needed)
        beatmap = await service.get_beatmap(beatmap_id)

        if not beatmap:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Beatmap not found",
            )

        # Validate beatmap hash (official does this but doesn't store it)
        if beatmap.checksum and beatmap.checksum != beatmap_hash:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Beatmap hash mismatch",
            )

        # Create score token (no expires_at - official tokens don't expire)
        token = ScoreToken(
            user_id=user.id,
            beatmap_id=beatmap_id,
            ruleset_id=ruleset_id,
            build_id=None,  # Could be set from version_hash lookup
        )
        db.add(token)
        await db.flush()

        return ScoreTokenResponse(
            id=token.id,
            created_at=token.created_at,
        )
    finally:
        await service.close()
