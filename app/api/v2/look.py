"""The look of the game for videos of replays: the skin of the player and the settings which can be seen or heard."""

import asyncio
import json
import time
import zipfile
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Request
from fastapi import status
from pydantic import BaseModel
from pydantic import Field

from app.api.deps import CurrentUser
from app.core.config import get_settings

router = APIRouter()

MAX_SKIN = 60 * 1024 * 1024
KEEP_SECONDS = 86_400  # the recorder takes them within a minute

Volume = Annotated[float, Field(ge=0, le=1)]


class Look(BaseModel):
    """What is not sent stays the way it is set on the website."""

    skin: str = Field("", max_length=100)
    has_skin: bool = False
    dim: Volume | None = None
    lighten_breaks: bool | None = None
    music_volume: Volume | None = None
    hitsound_volume: Volume | None = None
    cursor_size: float | None = Field(None, ge=0.1, le=5)
    cursor_scale_cs: bool | None = None
    cursor_ripples: bool | None = None
    storyboard: bool | None = None
    beatmap_colours: bool | None = None
    beatmap_hitsounds: bool | None = None
    hit_lighting: bool | None = None
    snaking_in: bool | None = None
    snaking_out: bool | None = None
    borders: bool | None = None
    leaderboard: bool | None = None
    key_overlay: bool | None = None
    pp_counter: bool | None = None
    unstable_rate: bool | None = None
    hit_error_meter: bool | None = None
    aim_error_meter: bool | None = None
    hit_counter: bool | None = None
    # only in osu!mania
    scroll_speed: float | None = Field(None, ge=1, le=40)
    scroll_up: bool | None = None


def _folder() -> Path:
    folder = Path(get_settings().looks_path)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _clean(folder: Path) -> None:
    for file in folder.iterdir():
        try:
            if time.time() - file.stat().st_mtime > KEEP_SECONDS:
                file.unlink()
        except FileNotFoundError:
            pass


def _is_skin(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            return any(name.lower().endswith((".png", ".wav", ".ogg", ".mp3", ".jpg")) for name in archive.namelist())
    except (zipfile.BadZipFile, OSError, ValueError):
        return False


@router.put("/tsg/videos/skin", status_code=status.HTTP_204_NO_CONTENT)
async def save_skin(user: CurrentUser, request: Request) -> None:
    """The skin as an .osk file. It is used after the settings are sent."""
    folder = await asyncio.to_thread(_folder)
    await asyncio.to_thread(_clean, folder)
    part = folder / f"{user.id}.{time.monotonic_ns()}.part"
    size = 0
    try:
        with part.open("wb") as file:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_SKIN:
                    raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "The skin is too big.")
                await asyncio.to_thread(file.write, chunk)
        if not await asyncio.to_thread(_is_skin, part):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "This is not a skin.")
        part.replace(folder / f"{user.id}.osk")
    finally:
        part.unlink(missing_ok=True)


@router.post("/tsg/videos/look", status_code=status.HTTP_204_NO_CONTENT)
async def save_look(user: CurrentUser, look: Look) -> None:
    folder = await asyncio.to_thread(_folder)
    if look.has_skin and not (folder / f"{user.id}.osk").is_file():
        raise HTTPException(status.HTTP_409_CONFLICT, "Send the skin first.")
    part = folder / f"{user.id}.look.part"
    part.write_text(json.dumps(look.model_dump(exclude_none=True)))
    part.replace(folder / f"{user.id}.json")
