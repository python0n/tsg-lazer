"""The training center: numbers from replays on the disk of the player, and their profile."""

from typing import Annotated
from typing import Literal

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Query
from fastapi import status
from pydantic import BaseModel
from pydantic import Field

from app.api.deps import CurrentUser
from app.services import bancho_data

router = APIRouter()

MD5 = r"^[0-9a-f]{32}$"
CHANGE = r"^(reach|small|stay|streams):-?[0-9]{1,2}:[0-9]{1,6}$"
INT = 2_147_483_647


class Play(BaseModel):
    replay: str = Field(pattern=MD5)
    map_md5: str = Field(pattern=MD5)
    played_at: int
    score: int = Field(ge=-INT, le=INT)
    max_combo: int = Field(ge=0, le=65_535)
    misses: int = Field(ge=0, le=65_535)
    data: str | None = Field(None, max_length=2000)


class Plays(BaseModel):
    plays: list[Play] = Field(max_length=200)


@router.get("/tsg/training")
async def training_profile(user: CurrentUser, ask: bool = False) -> dict:
    """What the website says about the player. `ask` has it worked out again."""
    return await bancho_data.write("training_profile", user_id=user.id, ask=ask)


@router.get("/tsg/training/plays")
async def known_plays(user: CurrentUser) -> dict:
    """Beginnings of the hashes of replays which do not have to be sent again."""
    return await bancho_data.write("training_known", user_id=user.id)


@router.post("/tsg/training/plays")
async def import_plays(user: CurrentUser, sent: Plays) -> dict:
    return await bancho_data.write(
        "training_import", user_id=user.id, plays=[play.model_dump() for play in sent.plays],
    )


class Playcounts(BaseModel):
    plays: dict[str, int] = Field(max_length=400)


@router.put("/tsg/training/playcounts", status_code=status.HTTP_204_NO_CONTENT)
async def save_playcounts(user: CurrentUser, sent: Playcounts) -> None:
    """How much the player played on the official server, by months such as 2026-12."""
    await bancho_data.write("training_playcounts", user_id=user.id, plays=sent.plays)


@router.get("/tsg/training/plan")
async def plan(
    user: CurrentUser, harder: int = Query(0, ge=-10, le=10), seed: int = Query(0, ge=0, le=1_000_000),
    change: Annotated[list[Annotated[str, Field(pattern=CHANGE)]], Query(max_length=4)] = [],
) -> dict:
    """Exercises for today with maps for them. `change`: one exercise on its own, as key:harder:seed."""
    changes = {}
    for key, more, other in (one.split(":") for one in change):
        changes[key] = {"task": key, "harder": max(-10, min(10, int(more))), "seed": int(other)}
    return await bancho_data.write(
        "training_plan", user_id=user.id, harder=harder, seed=seed, changes=list(changes.values()),
    )


Skill = Literal[
    "jumps", "flow", "control", "streams", "speed", "bursts", "finger", "alt", "tech", "precision", "reading",
]


@router.get("/tsg/training/practice")
async def practice(
    user: CurrentUser, skill: Skill | None = None, mods: Annotated[list[Literal["EZ", "HD", "HR", "DT"]], Query()] = [],
    harder: int = Query(0, ge=-20, le=20), seed: int = Query(0, ge=0, le=1_000_000),
) -> dict:
    """Levels of the player in every skill with these mods, and maps for the chosen one."""
    if {"EZ", "HR"} <= set(mods):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    return await bancho_data.write(
        "training_practice", user_id=user.id, skill=skill, mods=list(dict.fromkeys(mods)), harder=harder, seed=seed,
    )


class Tick(BaseModel):
    task: Literal["reach", "small", "stay", "streams"]
    done: bool


@router.post("/tsg/training/plan", status_code=status.HTTP_204_NO_CONTENT)
async def tick(user: CurrentUser, sent: Tick) -> None:
    await bancho_data.write("training_tick", user_id=user.id, task=sent.task, done=sent.done)


@router.delete("/tsg/training/plays", status_code=status.HTTP_204_NO_CONTENT)
async def forget_plays(user: CurrentUser) -> None:
    await bancho_data.write("training_clear", user_id=user.id)
