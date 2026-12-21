"""Beatmap and beatmapset endpoints."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi import Form
from fastapi import HTTPException
from fastapi import Query
from fastapi import status
from fastapi.responses import StreamingResponse
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.deps import ActiveUser
from app.api.deps import DbSession
from fastapi.responses import JSONResponse
from app.core.config import get_settings
from app.api.v2.schemas import BeatmapCompact
from app.api.v2.schemas import BeatmapResponse
from app.api.v2.schemas import BeatmapsetCompact
from app.api.v2.schemas import BeatmapsetResponse
from app.api.v2.schemas import ScoreTokenResponse
from app.models.beatmap import Beatmap
from app.models.beatmap import BeatmapSet
from app.models.beatmap import BeatmapStatus
from app.models.score import ScoreToken
from app.models.user import GameMode
from app.services.beatmaps import BeatmapService

router = APIRouter()


def _mode_to_string(mode: GameMode) -> str:
    """Convert GameMode enum to string."""
    return {
        GameMode.OSU: "osu",
        GameMode.TAIKO: "taiko",
        GameMode.CATCH: "fruits",
        GameMode.MANIA: "mania",
    }.get(mode, "osu")


def _status_to_string(status: BeatmapStatus) -> str:
    """Convert BeatmapStatus enum to string."""
    return {
        BeatmapStatus.GRAVEYARD: "graveyard",
        BeatmapStatus.WIP: "wip",
        BeatmapStatus.PENDING: "pending",
        BeatmapStatus.RANKED: "ranked",
        BeatmapStatus.APPROVED: "approved",
        BeatmapStatus.QUALIFIED: "qualified",
        BeatmapStatus.LOVED: "loved",
    }.get(status, "pending")


def _beatmapset_to_api_dict(bs: BeatmapSet) -> dict:
    """Faithful osu! API v2 beatmapset object."""
    return {
        "id": bs.id,
        "user_id": bs.user_id or 0,
        "artist": bs.artist,
        "artist_unicode": bs.artist_unicode or bs.artist,
        "title": bs.title,
        "title_unicode": bs.title_unicode or bs.title,
        "creator": bs.creator,
        "source": bs.source or "",
        "tags": bs.tags or "",
        "status": _status_to_string(bs.status),
        "ranked": int(bs.status),
        "play_count": bs.play_count,
        "favourite_count": bs.favourite_count,
        "bpm": bs.bpm,
        "preview_url": bs.preview_url or "",
        "video": bs.has_video,
        "storyboard": bs.has_storyboard,
        "nsfw": bs.nsfw,
        "ranked_date": bs.ranked_date.isoformat() if bs.ranked_date else None,
        "submitted_date": bs.submitted_date.isoformat() if bs.submitted_date else None,
        "last_updated": bs.last_updated.isoformat() if bs.last_updated else None,
        "covers": {},
    }


def _beatmap_to_api_dict(beatmap: Beatmap) -> dict:
    """Faithful osu! API v2 beatmap object (the shape osu!lazer expects)."""
    bs = beatmap.beatmapset
    data = {
        "id": beatmap.id,
        "beatmapset_id": beatmap.beatmapset_id,
        "difficulty_rating": beatmap.difficulty_rating,
        "mode": _mode_to_string(beatmap.mode),
        "mode_int": int(beatmap.mode),
        "status": _status_to_string(beatmap.status),
        "ranked": int(beatmap.status),
        "total_length": beatmap.total_length,
        "hit_length": beatmap.hit_length,
        "user_id": (bs.user_id if bs and bs.user_id else 0),
        "version": beatmap.version,
        "accuracy": beatmap.od,
        "ar": beatmap.ar,
        "cs": beatmap.cs,
        "drain": beatmap.hp,
        "bpm": beatmap.bpm,
        "convert": False,
        "count_circles": beatmap.count_circles,
        "count_sliders": beatmap.count_sliders,
        "count_spinners": beatmap.count_spinners,
        "last_updated": beatmap.last_updated.isoformat() if beatmap.last_updated else None,
        "passcount": beatmap.pass_count,
        "playcount": beatmap.play_count,
        "checksum": beatmap.checksum,
        "max_combo": beatmap.max_combo,
        "is_scoreable": True,
        "url": f"https://osu.ppy.sh/beatmaps/{beatmap.id}",
    }
    if bs:
        data["beatmapset"] = _beatmapset_to_api_dict(bs)
    return data


def _beatmap_to_compact(beatmap: Beatmap) -> BeatmapCompact:
    """Convert Beatmap model to BeatmapCompact."""
    return BeatmapCompact(
        id=beatmap.id,
        beatmapset_id=beatmap.beatmapset_id,
        difficulty_name=beatmap.version,
        mode=_mode_to_string(beatmap.mode),
        status=_status_to_string(beatmap.status),
        difficulty_rating=beatmap.difficulty_rating,
        total_length=beatmap.total_length,
        cs=beatmap.cs,
        ar=beatmap.ar,
        od=beatmap.od,
        hp=beatmap.hp,
        bpm=beatmap.bpm,
        max_combo=beatmap.max_combo,
        checksum=beatmap.checksum,
    )


def _beatmapset_to_compact(beatmapset: BeatmapSet) -> BeatmapsetCompact:
    """Convert BeatmapSet model to BeatmapsetCompact."""
    return BeatmapsetCompact(
        id=beatmapset.id,
        artist=beatmapset.artist,
        artist_unicode=beatmapset.artist_unicode,
        title=beatmapset.title,
        title_unicode=beatmapset.title_unicode,
        creator=beatmapset.creator,
        user_id=beatmapset.user_id,
        status=_status_to_string(beatmapset.status),
        play_count=beatmapset.play_count,
        favourite_count=beatmapset.favourite_count,
    )


@router.get("/beatmaps/lookup")
async def lookup_beatmap(
    db: DbSession,
    checksum: str | None = Query(None),
    filename: str | None = Query(None),
    id: int | None = Query(None),
) -> dict:
    """Lookup a beatmap by checksum, filename, or ID.

    Checks local database first, then fetches from external source if not found.
    Note: Checksum lookup requires osu! API (mirror doesn't support it).
    """
    service = BeatmapService(db)

    try:
        beatmap: Beatmap | None = None

        if id:
            # ID lookup supports both mirror and osu! API
            beatmap = await service.get_beatmap(id)
        elif checksum:
            # Checksum lookup - local DB first, then osu! API (not mirror)
            beatmap = await service.get_beatmap_by_checksum(checksum, filename)
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Must provide id, checksum, or filename",
            )

        if not beatmap:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Beatmap not found",
            )

        return _beatmap_to_api_dict(beatmap)
    finally:
        await service.close()


@router.get("/beatmaps/{beatmap_id}")
async def get_beatmap(db: DbSession, beatmap_id: int) -> dict:
    """Get a beatmap by ID.

    Checks local database first, then fetches from mirror if not found.
    """
    service = BeatmapService(db)

    try:
        beatmap = await service.get_beatmap(beatmap_id)

        if not beatmap:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Beatmap not found",
            )

        return _beatmap_to_api_dict(beatmap)
    finally:
        await service.close()


async def _search_beatmapsets_db(
    db: DbSession,
    q: str | None,
    m: int | None,
    s: str | None,
    sort: str,
    cursor_string: str | None,
) -> dict:
    """Search for beatmapsets in the local database.

    This is currently unused but kept for future use when we have indexed more maps.
    """
    query = select(BeatmapSet).options(selectinload(BeatmapSet.beatmaps))

    # Search filter
    if q:
        search_term = f"%{q}%"
        query = query.where(
            or_(
                BeatmapSet.title.ilike(search_term),
                BeatmapSet.artist.ilike(search_term),
                BeatmapSet.creator.ilike(search_term),
                BeatmapSet.tags.ilike(search_term),
            ),
        )

    # Status filter
    if s:
        status_map = {
            "ranked": BeatmapStatus.RANKED,
            "qualified": BeatmapStatus.QUALIFIED,
            "loved": BeatmapStatus.LOVED,
            "pending": BeatmapStatus.PENDING,
            "wip": BeatmapStatus.WIP,
            "graveyard": BeatmapStatus.GRAVEYARD,
        }
        if s in status_map:
            query = query.where(BeatmapSet.status == status_map[s])

    # Sort
    if sort == "ranked_desc":
        query = query.order_by(BeatmapSet.ranked_date.desc().nullslast())
    elif sort == "plays_desc":
        query = query.order_by(BeatmapSet.play_count.desc())
    elif sort == "favourites_desc":
        query = query.order_by(BeatmapSet.favourite_count.desc())
    else:
        query = query.order_by(BeatmapSet.id.desc())

    # Pagination
    query = query.limit(50)

    result = await db.execute(query)
    beatmapsets = result.scalars().all()

    return {
        "beatmapsets": [
            BeatmapsetResponse(
                id=bs.id,
                artist=bs.artist,
                artist_unicode=bs.artist_unicode,
                title=bs.title,
                title_unicode=bs.title_unicode,
                creator=bs.creator,
                user_id=bs.user_id,
                status=_status_to_string(bs.status),
                play_count=bs.play_count,
                favourite_count=bs.favourite_count,
                source=bs.source,
                tags=bs.tags,
                ranked_date=bs.ranked_date,
                submitted_date=bs.submitted_date,
                last_updated=bs.last_updated,
                bpm=bs.bpm,
                preview_url=bs.preview_url,
                has_video=bs.has_video,
                has_storyboard=bs.has_storyboard,
                nsfw=bs.nsfw,
                beatmaps=[_beatmap_to_compact(b) for b in bs.beatmaps],
            )
            for bs in beatmapsets
        ],
        "cursor_string": None,
        "total": len(beatmapsets),
    }


async def _search_beatmapsets_api(
    db: DbSession,
    q: str | None,
    m: int | None,
    s: str | None,
    sort: str,
    cursor_string: str | None,
) -> dict:
    """Search for beatmapsets using the mirror API."""
    service = BeatmapService(db)

    try:
        result = await service.search_beatmapsets(
            query=q,
            mode=m,
            status=s,
            sort=sort,
            cursor_string=cursor_string,
        )

        return {
            "beatmapsets": result.beatmapsets,
            "cursor_string": result.cursor_string,
            "total": result.total,
        }
    finally:
        await service.close()


@router.get("/beatmapsets/search")
async def search_beatmapsets(
    db: DbSession,
    q: str | None = Query(None, description="Search query"),
    m: int | None = Query(None, description="Game mode (0-3)"),
    s: str | None = Query(None, description="Status filter"),
    sort: str = Query("relevance_desc", description="Sort order"),
    cursor_string: str | None = Query(None, description="Pagination cursor"),
) -> dict:
    """Search for beatmapsets.

    Uses the mirror API to search for beatmapsets. The local database search
    is available via _search_beatmapsets_db but currently unused.
    """
    # Use API-based search (mirror service)
    return await _search_beatmapsets_api(db, q, m, s, sort, cursor_string)


@router.get("/beatmapsets/{beatmapset_id}", response_model=BeatmapsetResponse)
async def get_beatmapset(db: DbSession, beatmapset_id: int) -> BeatmapsetResponse:
    """Get a beatmapset by ID.

    Checks local database first, then fetches from mirror if not found.
    """
    service = BeatmapService(db)

    try:
        beatmapset = await service.get_beatmapset(beatmapset_id)

        if not beatmapset:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Beatmapset not found",
            )

        beatmaps = [_beatmap_to_compact(b) for b in beatmapset.beatmaps]

        return BeatmapsetResponse(
            id=beatmapset.id,
            artist=beatmapset.artist,
            artist_unicode=beatmapset.artist_unicode,
            title=beatmapset.title,
            title_unicode=beatmapset.title_unicode,
            creator=beatmapset.creator,
            user_id=beatmapset.user_id,
            status=_status_to_string(beatmapset.status),
            play_count=beatmapset.play_count,
            favourite_count=beatmapset.favourite_count,
            source=beatmapset.source,
            tags=beatmapset.tags,
            ranked_date=beatmapset.ranked_date,
            submitted_date=beatmapset.submitted_date,
            last_updated=beatmapset.last_updated,
            bpm=beatmapset.bpm,
            preview_url=beatmapset.preview_url,
            has_video=beatmapset.has_video,
            has_storyboard=beatmapset.has_storyboard,
            nsfw=beatmapset.nsfw,
            beatmaps=beatmaps,
        )
    finally:
        await service.close()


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
