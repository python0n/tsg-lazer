"""Current user (/me) endpoints."""

import io
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path as FsPath

from fastapi import APIRouter
from fastapi import File
from fastapi import HTTPException
from fastapi import UploadFile
from fastapi import status
from PIL import Image
from PIL import ImageOps
from pydantic import BaseModel

from app.api.deps import CurrentUser
from app.api.deps import DbSession
from app.core.config import settings
from app.services import bancho_data

router = APIRouter()


@router.get("/me/beatmapset-favourites")
async def get_favourites(user: CurrentUser) -> dict:
    return {"beatmapset_ids": await bancho_data.favourites(user.id)}


@router.get("/me")
@router.get("/me/", include_in_schema=False)
@router.get("/me/{mode}")
async def get_current_user(user: CurrentUser, mode: str | None = None) -> dict:
    """The logged-in player, with statistics read from bancho."""
    profile = await bancho_data.profile(user.id, bancho_data.ruleset_id(mode) if mode else None)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    # the column has no zone, it is UTC and has to say so
    visit = (user.last_visit or datetime.now(UTC)).replace(tzinfo=UTC)
    return profile | {
        "last_visit": visit.isoformat(),
        # opens the friend, country and mod leaderboards; stable has them open for everyone too
        "is_supporter": True,
    }


# ---------------------------------------------------------------------------
# Profile customization (avatar / cover / username / country)
#
# No supporter gating: any user may change these. Files are written under
# settings.avatars_path / settings.covers_path as "{user_id}.{ext}" and served
# publicly at settings.assets_base_url (the operator points their asset host /
# reverse proxy at those folders). avatar_url / cover_url are stored on the user
# row with a cache-busting ?v= so clients pick up changes immediately.
# ---------------------------------------------------------------------------

# content-type -> stored extension. JPEG is re-encoded to PNG.
_COVER_TYPES = {"image/png": "png", "image/jpeg": "png"}


def _public_url(kind: str, filename: str) -> str:
    """Build the cache-busted public URL for a stored asset."""
    base = settings.assets_base_url.rstrip("/")
    return f"{base}/{kind}/{filename}?v={int(time.time())}"


def _clear_existing(directory: FsPath, user_id: int) -> None:
    """Delete any previously stored file for this user (png/jpg/jpeg/gif)."""
    for old in directory.glob(f"{user_id}.*"):
        try:
            old.unlink()
        except OSError:
            pass


async def _store_image(
    upload: UploadFile,
    *,
    directory_path: str,
    user_id: int,
    allowed: dict[str, str],
    max_mb: int,
    fit: tuple[int, int] | None,
    square: bool = False,
) -> str:
    """Validate, (optionally) resize and persist an uploaded image.

    Returns the stored filename ("{id}.{ext}"). Raises HTTPException on bad input.
    """
    ext = allowed.get((upload.content_type or "").lower())
    if ext is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Unsupported file type (PNG, JPEG"
            + (" or GIF" if "image/gif" in allowed else "") + " only)",
        )

    raw = await upload.read()
    if len(raw) > max_mb * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large (max {max_mb} MB)",
        )

    directory = FsPath(directory_path)
    directory.mkdir(parents=True, exist_ok=True)
    _clear_existing(directory, user_id)
    dest = directory / f"{user_id}.{ext}"

    if ext == "gif":
        dest.write_bytes(raw)
    else:
        try:
            img = Image.open(io.BytesIO(raw))
            img = img.convert("RGB")
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or corrupt image",
            )
        if square and fit is not None:
            # Exact square crop-to-center (osu-web style avatars).
            img = ImageOps.fit(
                img, fit, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5),
            )
        elif fit is not None:
            img.thumbnail(fit)  # preserves aspect ratio, never upscales
        img.save(dest, format="PNG")

    return f"{user_id}.{ext}"


@router.post("/me/cover")
async def upload_cover(
    user: CurrentUser,
    db: DbSession,
    cover: UploadFile = File(...),
) -> dict:
    """Upload/replace the current user's profile cover/banner (PNG/JPEG)."""
    filename = await _store_image(
        cover,
        directory_path=settings.covers_path,
        user_id=user.id,
        allowed=_COVER_TYPES,
        max_mb=settings.cover_max_mb,
        fit=(2400, 1000),
    )
    user.cover_url = _public_url("covers", filename)
    await db.commit()
    await db.refresh(user)
    return await get_current_user(user)


# ---------------------------------------------------------------------------
# User page ("me!" section) & profile section order
# ---------------------------------------------------------------------------

from app.api.v2.schemas import PROFILE_SECTIONS  # noqa: E402
from app.core.bbcode import MAX_PAGE_LENGTH  # noqa: E402
from app.core.bbcode import render_user_page  # noqa: E402


class UserPageBody(BaseModel):
    content: str


@router.put("/me/page")
async def set_my_page(user: CurrentUser, db: DbSession, payload: UserPageBody) -> dict:
    """Set the current user's "me!" page (raw BBCode, rendered server-side)."""
    if len(payload.content) > MAX_PAGE_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Page content too long (max {MAX_PAGE_LENGTH} characters)",
        )
    raw = payload.content.strip()
    user.user_page = raw or None
    user.user_page_html = render_user_page(raw) if raw else None
    await db.commit()
    return {"raw": user.user_page or "", "html": user.user_page_html or ""}


@router.post("/me/page/preview")
async def preview_page(user: CurrentUser, payload: UserPageBody) -> dict:
    """Render BBCode to HTML without saving (editor preview). Authed, no DB write."""
    if len(payload.content) > MAX_PAGE_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Page content too long (max {MAX_PAGE_LENGTH} characters)",
        )
    return {"html": render_user_page(payload.content.strip())}


class ProfileOrderBody(BaseModel):
    order: list[str]


@router.put("/me/profile-order", status_code=status.HTTP_204_NO_CONTENT)
async def set_my_profile_order(
    user: CurrentUser, db: DbSession, payload: ProfileOrderBody,
) -> None:
    """Set profile section order (osu-web extras_order style).

    The order must be a permutation of the known sections.
    """
    if sorted(payload.order) != sorted(PROFILE_SECTIONS):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Order must contain exactly: {', '.join(PROFILE_SECTIONS)}",
        )
    user.profile_order = ",".join(payload.order)
    await db.commit()
