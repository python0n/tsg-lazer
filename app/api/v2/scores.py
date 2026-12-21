"""Score endpoints."""

import asyncio
from datetime import UTC
from datetime import datetime

from fastapi import APIRouter
from fastapi import Query
from fastapi import Request
from fastapi import status
from fastapi.responses import JSONResponse
from sqlalchemy import update

from app.api.deps import ActiveUser
from app.api.deps import DbSession
from app.api.deps import OptionalUser
from app.api.hubs.spectator import send_user_score_processed
from app.api.v2.schemas import ScoreSubmissionRequest
from app.core.config import get_settings
from app.models.score import PlayToken
from app.services import bancho_data
from app.services import submission

router = APIRouter()

_background: set[asyncio.Task] = set()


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


def _error(message: str, code: int = status.HTTP_422_UNPROCESSABLE_ENTITY) -> JSONResponse:
    # the client shows the text of "error" to the player
    return JSONResponse(status_code=code, content={"error": message})


async def _tell_processed(user_id: int, score_id: int) -> None:
    """The client starts waiting for this only after it gets the answer with the score."""
    await asyncio.sleep(1.5)
    await send_user_score_processed(user_id, score_id)


@router.put("/beatmaps/{beatmap_id}/solo/scores/{token_id}", response_model=None)
async def submit_score(
    db: DbSession,
    user: ActiveUser,
    beatmap_id: int,
    token_id: int,
    sent: ScoreSubmissionRequest,
) -> JSONResponse | dict:
    """A finished (or failed) play, exchanged for the token given before it."""
    if not (get_settings().scores_enabled or get_settings().scores_test):
        return _error("TSG does not save scores from lazer yet", status.HTTP_503_SERVICE_UNAVAILABLE)

    token = await db.get(PlayToken, token_id)
    if token is None or token.user_id != user.id or token.beatmap_id != beatmap_id:
        return _error("invalid token")  # the client translates it

    # taken in one step, so two requests cannot save the same play
    taken = await db.execute(
        update(PlayToken)
        .where(PlayToken.id == token_id, PlayToken.used_at.is_(None))
        .values(used_at=datetime.now(UTC)),
    )
    await db.commit()
    if taken.rowcount != 1:
        return _error("this score was already sent", status.HTTP_409_CONFLICT)

    try:
        saved = await submission.save(user, token, sent)
    except submission.Refused as e:
        return _error(str(e))
    except bancho_data.SubmitRefused as e:
        if e.status == status.HTTP_409_CONFLICT:
            return _error("this score was already sent", status.HTTP_409_CONFLICT)
        return _error("TSG could not save this score")

    await db.execute(
        update(PlayToken).where(PlayToken.id == token_id).values(score_id=saved["id"]),
    )
    task = asyncio.create_task(_tell_processed(user.id, saved["id"]))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return saved
