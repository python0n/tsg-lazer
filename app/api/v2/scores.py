"""Score endpoints."""

import asyncio
import json
import logging
from datetime import UTC
from datetime import datetime

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from fastapi import status
from sqlalchemy import and_
from sqlalchemy import func
from sqlalchemy import select

from app.api.deps import ActiveUser
from app.api.deps import DbSession
from app.api.deps import OptionalUser
from app.core.config import get_settings
from app.api.hubs.spectator import send_user_score_processed
from app.api.v2.schemas import BeatmapCompact
from app.api.v2.schemas import ModResponse
from app.api.v2.schemas import ScoreResponse
from app.api.v2.schemas import ScoreSubmissionRequest
from app.api.v2.schemas import UserCompact
from app.models.beatmap import BeatmapStatus
from app.models.score import Score
from app.models.score import ScoreToken
from app.models.user import GameMode
from app.models.user import User
from app.services import bancho_data
from app.services.beatmaps import BeatmapService
from app.usecases.osu_files import ensure_osu_file
from app.usecases.performance import calculate_pp
from app.usecases.stats import update_user_statistics

router = APIRouter()

logger = logging.getLogger(__name__)


def _mode_to_string(mode: GameMode) -> str:
    """Convert GameMode enum to string."""
    return {
        GameMode.OSU: "osu",
        GameMode.TAIKO: "taiko",
        GameMode.CATCH: "fruits",
        GameMode.MANIA: "mania",
    }.get(mode, "osu")


def _score_to_response(
    score: Score,
    include_user: bool = True,
    include_beatmap: bool = False,
    rank_global: int | None = None,
) -> ScoreResponse:
    """Convert Score model to ScoreResponse."""
    # Parse data JSON column (contains mods, statistics, maximum_statistics, total_score_without_mods)
    data = json.loads(score.data) if score.data else {}
    mods = data.get("mods", [])
    stats = data.get("statistics", {})
    max_stats = data.get("maximum_statistics", {})

    user_compact = None
    if include_user and score.user:
        user_compact = UserCompact(
            id=score.user.id,
            username=score.user.username,
            avatar_url=score.user.avatar_url,
            country_code=score.user.country_acronym,  # Map to API field name
            is_active=score.user.is_active,
            is_bot=score.user.is_bot,
            is_supporter=score.user.is_supporter,
        )

    beatmap_compact = None
    if include_beatmap and score.beatmap:
        beatmap_compact = BeatmapCompact(
            id=score.beatmap.id,
            beatmapset_id=score.beatmap.beatmapset_id,
            difficulty_name=score.beatmap.version,
            mode=_mode_to_string(score.beatmap.mode),
            status=score.beatmap.status.name.lower(),
            difficulty_rating=score.beatmap.difficulty_rating,
            total_length=score.beatmap.total_length,
            cs=score.beatmap.cs,
            ar=score.beatmap.ar,
            od=score.beatmap.od,
            hp=score.beatmap.hp,
            bpm=score.beatmap.bpm,
            max_combo=score.beatmap.max_combo,
            checksum=score.beatmap.checksum,
        )

    return ScoreResponse(
        id=score.id,
        user_id=score.user_id,
        beatmap_id=score.beatmap_id,
        ruleset_id=score.ruleset_id,
        total_score=score.total_score,
        accuracy=score.accuracy,
        pp=score.pp,
        max_combo=score.max_combo,
        rank=score.rank,
        passed=score.passed,
        ranked=score.ranked,
        mods=[ModResponse(acronym=m.get("acronym", ""), settings=m.get("settings", {})) for m in mods],
        statistics=stats,
        maximum_statistics=max_stats,
        ended_at=score.ended_at,
        has_replay=score.has_replay,
        rank_global=rank_global,
        user=user_compact,
        beatmap=beatmap_compact,
    )


@router.get("/beatmaps/{beatmap_id}/scores")
@router.get("/beatmaps/{beatmap_id}/solo-scores")
async def get_beatmap_scores(
    request: Request,
    user: OptionalUser,
    beatmap_id: int,
    mode: str | None = Query(None),
    type: str = Query("global"),
    limit: int = Query(50, ge=1, le=100),
) -> dict:
    """The leaderboard of a map, the same one players see in stable."""
    if type not in ("global", "country"):
        # friends and teams are not shared with bancho yet
        return {"score_count": 0, "scores": [], "user_score": None}
    return await bancho_data.map_scores(
        beatmap_id,
        bancho_data.ruleset_id(mode),
        user,
        limit=limit,
        mod_names=request.query_params.getlist("mods[]"),
        country_only=type == "country",
    )


@router.put("/beatmaps/{beatmap_id}/solo/scores/{token_id}", response_model=ScoreResponse)
async def submit_score(
    db: DbSession,
    user: ActiveUser,
    beatmap_id: int,
    token_id: int,
    score_data: ScoreSubmissionRequest,
) -> ScoreResponse:
    """Submit a score using a score token."""
    if not get_settings().scores_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scores are disabled",
        )

    # Verify token (check score_id is None to see if unused - official doesn't use is_used flag)
    result = await db.execute(
        select(ScoreToken).where(
            and_(
                ScoreToken.id == token_id,
                ScoreToken.user_id == user.id,
                ScoreToken.beatmap_id == beatmap_id,
                ScoreToken.score_id.is_(None),  # Token is unused if score_id is null
            ),
        ),
    )
    token = result.scalar_one_or_none()

    if not token:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Score token not found or already used",
        )

    # Note: Official implementation doesn't expire tokens, so we skip expiry check

    # Fetch beatmap (should already exist from token creation, but verify)
    service = BeatmapService(db)
    try:
        beatmap = await service.get_beatmap(beatmap_id)
    finally:
        await service.close()

    if not beatmap:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Beatmap not found",
        )

    # Determine if score should be ranked (anything with leaderboard)
    ranked = score_data.passed and beatmap.status in (
        BeatmapStatus.RANKED,
        BeatmapStatus.APPROVED,
        BeatmapStatus.LOVED,
        BeatmapStatus.QUALIFIED,
    )

    # Build data JSON (matches official ScoreData format)
    data = {
        "mods": [m.model_dump() for m in score_data.mods],
        "statistics": score_data.statistics,
        "maximum_statistics": score_data.maximum_statistics,
    }
    if score_data.total_score_without_mods:
        data["total_score_without_mods"] = score_data.total_score_without_mods

    # Server-side PP - never trust client-submitted pp
    computed_pp = 0.0
    if score_data.passed:
        osu_path = await ensure_osu_file(beatmap_id)
        if osu_path:
            computed_pp, _stars = await asyncio.to_thread(
                calculate_pp,
                osu_path,
                token.ruleset_id,
                [m.model_dump() for m in score_data.mods],
                score_data.statistics,
                score_data.max_combo,
            )

    # Create score
    ended_at = score_data.ended_at if score_data.ended_at else datetime.now(UTC)
    score = Score(
        user_id=user.id,
        beatmap_id=beatmap_id,
        ruleset_id=token.ruleset_id,
        data=json.dumps(data),
        total_score=score_data.total_score,
        accuracy=score_data.accuracy,
        pp=computed_pp,
        max_combo=score_data.max_combo,
        rank=score_data.rank,
        passed=score_data.passed,
        ranked=ranked,
        preserve=score_data.passed,  # Preserve passing scores like official
        started_at=token.created_at,  # Use token creation as start time like official
        ended_at=ended_at,
        build_id=token.build_id,
    )
    db.add(score)
    await db.flush()  # Get score ID

    # Mark token as used by setting score_id
    token.score_id = score.id

    # Update beatmap play count
    beatmap.play_count += 1
    if score_data.passed:
        beatmap.pass_count += 1

    await db.flush()

    # Recompute the user's profile statistics (pp, accuracy, ranks, playcount)
    try:
        await update_user_statistics(db, user, GameMode(token.ruleset_id))
    except Exception:
        logger.exception("Failed to update user statistics for user %s", user.id)

    # Calculate rank on leaderboard (count scores with higher total_score)
    rank_global = None
    if score_data.passed and ranked:
        rank_result = await db.execute(
            select(func.count(Score.id) + 1).where(
                and_(
                    Score.beatmap_id == beatmap_id,
                    Score.passed.is_(True),
                    Score.ranked.is_(True),
                    Score.total_score > score.total_score,
                ),
            ),
        )
        rank_global = rank_result.scalar()

    # Load user for response
    result = await db.execute(select(User).where(User.id == user.id))
    score.user = result.scalar_one()

    # Notify client that score has been processed (for "Overall Ranking" panel)
    await send_user_score_processed(user.id, score.id)

    return _score_to_response(score, rank_global=rank_global)
