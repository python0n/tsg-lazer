"""Asked by bancho, never by a player: replays from lazer sent in as files on the website."""

import hmac

import httpx
from fastapi import APIRouter
from fastapi import Header
from fastapi import HTTPException
from fastapi import status
from pydantic import BaseModel
from pydantic import Field

from app.core.config import get_settings

router = APIRouter(prefix="/internal", include_in_schema=False)


class ReplayFile(BaseModel):
    # both in base64
    osr: str = Field(max_length=20_000_000)
    osu: str = Field(max_length=40_000_000)
    beatmap_id: int
    user_id: int
    username: str


@router.post("/replay_file")
async def convert_replay_file(file: ReplayFile, x_lazer_key: str = Header("")) -> dict:
    """Score v1, counts and mods of stable for a replay of lazer, with everything the file says."""
    key = get_settings().bancho_lazer_key
    if not key or not hmac.compare_digest(x_lazer_key.encode(), key.encode()):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    try:
        async with httpx.AsyncClient(base_url=get_settings().rules_url, timeout=60.0) as client:
            response = await client.post("/file", json=file.model_dump())
    except httpx.HTTPError as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE) from e
    if response.status_code != 200:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    answer = response.json()
    answer.pop("osr", None)
    return answer
