"""TSG!tilt: duels in which maps and misses make you lose your temper."""

from typing import Annotated
from typing import Literal

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Query
from fastapi import status
from pydantic import BaseModel
from pydantic import Field

from app.api.deps import ActiveUser
from app.services import bancho_data
from app.services.tilt import live
from app.services.tilt.rules import STORY_LIMITS
from app.services.tilt.rules import WINS_FOR_LEVEL
from app.services.tilt.rules import NotAllowed

router = APIRouter()


def _refused(e: NotAllowed) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, detail=str(e))


@router.get("/tsg/duel")
async def duel_state(user: ActiveUser, known: int = Query(0, ge=0)) -> dict:
    """Where the player is; with `known` the answer waits for something newer."""
    return await live.state(user.id, known)


@router.get("/tsg/duel/me")
async def duel_player(user: ActiveUser) -> dict:
    """Stars of the maps this player would get, and how far they are with tsgsama."""
    player = await bancho_data.write("duel_player", user_id=user.id)
    return player | {"limits": list(STORY_LIMITS), "wins_for_level": WINS_FOR_LEVEL}


@router.get("/tsg/duel/ranking")
async def duel_ranking(user: ActiveUser, season: int | None = Query(None, ge=0, le=100_000)) -> dict:
    """Nerves of the season which is on, or of one of the past ones."""
    return await bancho_data.tilt_ranking(season)


class Join(BaseModel):
    program: bool = False
    # games from before both played at the same time do not send it, and would wait for their turn
    together: bool = False
    # and older ones do not know mods with a speed
    rates: bool = False


@router.post("/tsg/duel")
async def join(user: ActiveUser, sent: Join) -> dict:
    if not sent.together:
        raise _refused(NotAllowed("old_client"))
    try:
        await live.join(user.id, user.username, program=sent.program, rates=sent.rates)
    except NotAllowed as e:
        raise _refused(e) from e
    return await live.state(user.id)


class Move(BaseModel):
    action: Literal["announce", "accept", "change_rule", "change_maps", "lock_in", "card", "pick", "ready", "give_up", "leave"]
    index: int = Field(0, ge=0, le=10)
    target: int | None = Field(None, ge=0, le=10)
    name: str = Field("", max_length=20)


@router.post("/tsg/duel/move")
async def move(user: ActiveUser, sent: Move) -> dict:
    try:
        await live.move(user.id, sent.action, index=sent.index, target=sent.target, name=sent.name)
    except NotAllowed as e:
        raise _refused(e) from e
    return await live.state(user.id)


@router.delete("/tsg/duel", status_code=status.HTTP_204_NO_CONTENT)
async def leave(user: ActiveUser) -> None:
    """Out of the queue, or away from a finished duel."""
    live.leave_queue(user.id)
    live.close(user.id)


class Emote(BaseModel):
    name: Literal["poke", "laugh", "cry", "rage", "clap"]


@router.post("/tsg/duel/emote", status_code=status.HTTP_204_NO_CONTENT)
async def emote(user: ActiveUser, sent: Emote) -> None:
    try:
        live.emote(user.id, sent.name)
    except NotAllowed as e:
        raise _refused(e) from e


class Ghost(BaseModel):
    ghost: Literal["fullcombo", "retry", "afk", "farm", "energy", "sniper", "choke", "teacher", "sleep"]


@router.post("/tsg/duel/ghost")
async def take_ghost(user: ActiveUser, sent: Ghost) -> dict:
    """One of the ghosts offered after a win over tsgsama."""
    return await bancho_data.write("duel_ghost", user_id=user.id, ghost=sent.ghost)


class Here(BaseModel):
    level: float = Field(ge=0, le=15)
    maps: list[int] = Field(max_length=10_000)
    # it can also play as good as it was on each of these levels
    levels: list[Annotated[float, Field(ge=0, le=15)]] = Field(default=[], max_length=100)
    rates: bool = False


def _only_program(user: ActiveUser) -> None:
    if user.id != live.program_id():
        raise HTTPException(status.HTTP_403_FORBIDDEN)


@router.post("/tsg/duel/here", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(_only_program)])
async def program_is_here(sent: Here) -> None:
    live.program_is_here(sent.level, sent.maps, sent.levels, rates=sent.rates)


class ProgramResult(BaseModel):
    beatmap_id: int
    misses: int = Field(ge=0)
    missed: float = Field(ge=0, le=1)
    passed: bool
    accuracy: float = Field(ge=0, le=1)
    max_combo: int = Field(ge=0)
    # the part of notes a person of this level would have missed
    grade: float = Field(ge=0, le=1)


@router.post("/tsg/duel/result", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(_only_program)])
async def program_result(sent: ProgramResult) -> None:
    result = sent.model_dump(exclude={"beatmap_id", "grade"})
    try:
        await live.program_result(sent.beatmap_id, result, sent.grade)
    except NotAllowed as e:
        raise _refused(e) from e
