"""Uploading maps from the editor, in the format of the official submission service.

bancho keeps the sets, gives out ids and checks who owns what; here only the
format of the requests changes.
"""

from __future__ import annotations

import json
import logging
import re
from email.header import decode_header
from email.header import make_header
from typing import Annotated
from urllib.parse import unquote

import httpx
from fastapi import APIRouter
from fastapi import Path
from fastapi import Request
from fastapi import Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pydantic import Field
from starlette.datastructures import UploadFile

from app.api.deps import ActiveUser
from app.services import bancho
from app.services import bancho_data

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/bss")

MAX_FILES = 500
# unpacking and calculating stars of a big set takes a while
TIMEOUT = 180.0

SetId = Annotated[int, Path(ge=1, le=2_147_483_647)]
Id = Annotated[int, Field(ge=1, le=2_147_483_647)]


class PutSetRequest(BaseModel):
    beatmapset_id: Id | None = None
    beatmaps_to_create: int = Field(0, ge=0, le=256)
    beatmaps_to_keep: list[Id] = Field(default_factory=list, max_length=256)


def _refused(reason: str) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": reason})


@router.put("/beatmapsets", response_model=None)
async def prepare(args: PutSetRequest, user: ActiveUser) -> JSONResponse | dict:
    """Ids for the set and its difficulties, and what the server already has of it."""
    answer = await bancho_data.write(
        "bss_prepare", user_id=user.id, set_id=args.beatmapset_id,
        keep=args.beatmaps_to_keep, create=args.beatmaps_to_create,
    )
    if reason := answer.get("refused"):
        return _refused(reason)
    return {
        "beatmapset_id": answer["set_id"],
        "beatmap_ids": answer["map_ids"],
        "files": [{"filename": f["name"], "sha2_hash": f["sha256"]} for f in answer["files"]],
    }


def file_name(upload: UploadFile) -> str:
    """The client writes names with other letters than ASCII in two ways, plain ones as they are."""
    header = upload.headers.get("content-disposition", "")
    if extended := re.search(r"filename\*=(?:utf-8|UTF-8)''([^;]+)", header):
        return unquote(extended[1].strip().strip('"'))
    name = upload.filename or ""
    return str(make_header(decode_header(name))) if name.startswith("=?") else name


async def _send(info: dict, files: dict[str, bytes]) -> Response:
    try:
        response = await bancho_data._get_client().post(
            "/v1/lazer/bss_upload", data={"info": json.dumps(info)}, files=files, timeout=TIMEOUT,
        )
    except httpx.HTTPError as e:
        logger.error("bancho unreachable: %r", e)
        raise bancho.BanchoUnavailable from e
    if response.status_code != 200:
        logger.error("bancho answered %s for an upload", response.status_code)
        raise bancho.BanchoUnavailable
    if reason := response.json().get("refused"):
        return _refused(reason)
    return Response(status_code=204)


@router.put("/beatmapsets/{set_id}")
async def replace(set_id: SetId, request: Request, user: ActiveUser) -> Response:
    """The whole package, for a new set."""
    async with request.form(max_files=1) as form:
        archive = form.get("beatmapArchive")
        if not isinstance(archive, UploadFile):
            return _refused("There is no package in this upload.")
        content = await archive.read()
    return await _send(
        {"user_id": user.id, "set_id": set_id, "changed": [], "deleted": []}, {"archive": content},
    )


@router.patch("/beatmapsets/{set_id}")
async def patch(set_id: SetId, request: Request, user: ActiveUser) -> Response:
    """Only what changed since the last upload."""
    async with request.form(max_files=MAX_FILES, max_fields=MAX_FILES) as form:
        uploads = [f for f in form.getlist("filesChanged") if isinstance(f, UploadFile)]
        names = [file_name(upload) for upload in uploads]
        files = {f"file{i}": await upload.read() for i, upload in enumerate(uploads)}
        deleted = [str(name) for name in form.getlist("filesDeleted")]
    # without any file httpx would not send a multipart form
    files = files or {"nothing": b""}
    return await _send(
        {"user_id": user.id, "set_id": set_id, "changed": names, "deleted": deleted}, files,
    )
