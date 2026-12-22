"""What players send in: reports, screenshots and errors of the game."""

import base64
import hashlib
import re

from fastapi import APIRouter
from fastapi import File
from fastapi import Form
from fastapi import HTTPException
from fastapi import UploadFile
from fastapi import status
from pydantic import BaseModel
from pydantic import Field

from app.api.deps import ActiveUser
from app.api.deps import CurrentUser
from app.services import bancho_data

router = APIRouter()

SCREENSHOT_MAX = 4 * 1024 * 1024


@router.post("/reports", status_code=status.HTTP_204_NO_CONTENT)
async def report(
    user: CurrentUser,
    reportable_type: str = Form(...),
    reportable_id: int = Form(..., ge=1),
    reason: str = Form("Other", max_length=32),
    comments: str = Form("", max_length=1000),
) -> None:
    """The staff read them in the panel on the website."""
    kinds = {"user": "user", "comment": "comment", "message": "message"}
    if reportable_type not in kinds:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Can't report that")
    await bancho_data.write(
        "report", user_id=user.id, target_type=kinds[reportable_type], target_id=reportable_id,
        reason=reason, comment=comments,
    )


@router.post("/screenshots")
async def upload_screenshot(user: ActiveUser, screenshot: UploadFile = File(...)) -> dict:
    content = await screenshot.read(SCREENSHOT_MAX + 1)
    if len(content) > SCREENSHOT_MAX or not content.startswith(b"\xff\xd8\xff"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Not a JPEG under 4 MB")
    return await bancho_data.write(
        "screenshot", user_id=user.id, image=base64.b64encode(content).decode(),
    )


class ClientError(BaseModel):
    type: str = Field(max_length=200)
    message: str = Field("", max_length=5000)
    stack: str = Field("", max_length=60_000)
    context: str = Field("", max_length=20_000)
    version: str = Field("", max_length=64)
    system: str = Field("", max_length=300)
    crash: bool = False


def fingerprint(error: ClientError) -> str:
    """The same for the same error: its type and where it happened, without line numbers."""
    frames = re.findall(r"^\s*at (.+?)(?: in .*)?$", error.stack, re.MULTILINE)[:6]
    # names of generated classes change with every build
    where = [re.sub(r"<>c__DisplayClass[\d_]+|\bb__[\d_]+|\[0x[0-9a-f]+\]|d__\d+", "", f) for f in frames]
    parts = [error.type, *(where or [re.sub(r"\d+", "0", error.message)])]
    return hashlib.md5("\n".join(parts).encode()).hexdigest()


@router.post("/client-errors", status_code=status.HTTP_204_NO_CONTENT)
async def client_error(user: CurrentUser, error: ClientError) -> None:
    await bancho_data.write(
        "error", user_id=user.id, fingerprint=fingerprint(error), type=error.type,
        message=error.message[:1000], stack=error.stack[:16_000], context=error.context[-4000:],
        version=error.version, system=error.system[:128], crash=error.crash,
    )
