"""Score endpoints."""

import asyncio
from datetime import UTC
from datetime import datetime

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Path
from fastapi import Query
from fastapi import Request
from fastapi import Response
from fastapi import status
from fastapi.responses import JSONResponse
from sqlalchemy import update

from app.api.deps import ActiveUser
from app.api.deps import DbSession
from app.api.deps import OptionalUser
from app.api.hubs.spectator import send_user_score_processed
from app.api.v2.notifications import send_medal
from app.api.v2.schemas import ScoreSubmissionRequest
from app.core.config import get_settings
from app.models.score import PlayToken
from app.services import bancho_data
from app.services import replays
from app.services import submission
from app.services.tilt import live as duels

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
    variant: str | None = Query(None),
) -> dict:
    """The leaderboard of a map, the same one players see in stable."""
    if type not in ("global", "country", "friend") or (type == "friend" and user is None):
        # there are no teams in bancho
        return {"score_count": 0, "scores": [], "user_score": None}
    return await bancho_data.map_scores(
        beatmap_id,
        bancho_data.ruleset_id(mode),
        user,
        limit=limit,
        mod_names=request.query_params.getlist("mods[]"),
        country_only=type == "country",
        friends_only=type == "friend",
        variant=variant,
    )


@router.get("/scores/{score_id}/download")
async def download_replay(user: ActiveUser, score_id: int) -> Response:
    """A replay to watch, from stable or lazer."""
    if not 0 < score_id < 2**63:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Replay not found")
    content = await replays.osr_file(score_id, user.id)
    if content is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Replay not found")
    return Response(
        content, media_type="application/x-osu-replay",
        headers={"Content-Disposition": f'attachment; filename="replay-{score_id}.osr"'},
    )


@router.put("/scores/{score_id}/pin", status_code=status.HTTP_204_NO_CONTENT)
async def pin_score(user: ActiveUser, score_id: int = Path(ge=1, lt=2**63)) -> None:
    await bancho_data.pin_score(user.id, score_id, pin=True)


@router.delete("/scores/{score_id}/pin", status_code=status.HTTP_204_NO_CONTENT)
async def unpin_score(user: ActiveUser, score_id: int = Path(ge=1, lt=2**63)) -> None:
    await bancho_data.pin_score(user.id, score_id, pin=False)


def _error(message: str, code: int = status.HTTP_422_UNPROCESSABLE_ENTITY) -> JSONResponse:
    # the client shows the text of "error" to the player
    return JSONResponse(status_code=code, content={"error": message})


async def _tell_processed(user_id: int, score_id: int, medals: list[dict]) -> None:
    """The client starts waiting for this only after it gets the answer with the score."""
    await asyncio.sleep(1.5)
    await send_user_score_processed(user_id, score_id)
    for medal in medals:
        await send_medal(user_id, medal)


async def _tell_duel(user_id: int, beatmap_id: int, sent: ScoreSubmissionRequest, score_id: int | None) -> None:
    await duels.score_saved(
        user_id, beatmap_id, [mod.acronym for mod in sent.mods], sent.statistics, sent.maximum_statistics,
        sent.passed, score_id, accuracy=sent.accuracy, max_combo=sent.max_combo, rate=submission.steady_rate(sent.mods),
    )


@router.put("/beatmaps/{beatmap_id}/solo/scores/{token_id}", response_model=None)
async def submit_score(
    db: DbSession,
    user: ActiveUser,
    beatmap_id: int,
    token_id: int,
    sent: ScoreSubmissionRequest,
    duel: bool = False,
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

    if duel and user.id == duels.program_id():
        # the program learns on its profile, and duels are not a part of that: they are kept only as duels
        replays.discard(user.id, token_id)
        await _tell_duel(user.id, beatmap_id, sent, None)
        return {}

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
    await _tell_duel(user.id, beatmap_id, sent, saved["id"])
    medals = saved.pop("medals", [])
    task = asyncio.create_task(_tell_processed(user.id, saved["id"], medals))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return saved
