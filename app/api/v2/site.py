"""Pages of the game that show what the website has: changelog, docs, comments, images."""

import html
import re
from datetime import UTC
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter
from fastapi import Depends
from fastapi import Form
from fastapi import HTTPException
from fastapi import Path
from fastapi import Query
from fastapi import Request
from fastapi import Response
from fastapi import status

from app.api.deps import ActiveUser
from app.api.deps import CurrentUser
from app.services import bancho_data
from app.services import site

router = APIRouter()

LISTED_BUILDS = 20
NOT_FOUND = HTTPException(status.HTTP_404_NOT_FOUND, detail="Not found")


def _english(request: Request) -> bool:
    return not request.headers.get("accept-language", "").lower().startswith("pl")


English = Annotated[bool, Depends(_english)]


# --- images ---------------------------------------------------------------


def _image(content: bytes) -> Response:
    return Response(
        content, media_type="image/png", headers={"Cache-Control": "public, max-age=604800"},
    )


@router.get("/covers/default.png")
def get_default_cover() -> Response:
    return _image(site.default_cover())


@router.get("/clans/{clan_id}/flag.png")
async def get_clan_flag(clan_id: int = Path(ge=1, le=2_147_483_647)) -> Response:
    clan = await bancho_data.clan_by_id(clan_id)
    if clan is None:
        raise NOT_FOUND
    return _image(site.clan_flag(clan_id, clan["short_name"]))


# --- changelog, wiki, news ------------------------------------------------


@router.get("/changelog")
async def get_changelog(english: English) -> dict:
    builds = await site.changelog(english)
    if not builds:
        return {"builds": [], "streams": []}
    return {
        "builds": builds[:LISTED_BUILDS],
        "streams": [{**site.STREAM, "latest_build": builds[0]}],
    }


@router.get("/changelog/{stream}/{version}")
async def get_changelog_build(stream: str, version: str, english: English) -> dict:
    builds = await site.changelog(english)
    for i, build in enumerate(builds):
        if build["version"] == version:
            return {
                **build,
                "versions": {
                    "next": builds[i - 1] if i else None,
                    "previous": builds[i + 1] if i + 1 < len(builds) else None,
                },
            }
    raise NOT_FOUND


@router.get("/wiki/{locale}/{path:path}")
def get_wiki_page(locale: str, path: str) -> dict:
    page = site.wiki_page(path, locale.lower() != "pl")
    if page is None:
        raise NOT_FOUND
    return page


@router.get("/news")
async def get_news() -> dict:
    """There are no news on TSG, what is new is in the changelog."""
    year = datetime.now(UTC).year
    return {
        "news_posts": [],
        "news_sidebar": {"current_year": year, "news_posts": [], "years": [year]},
        "cursor_string": None,
    }


# --- rankings TSG does not have -------------------------------------------


@router.get("/spotlights")
async def get_spotlights() -> dict:
    return {"spotlights": []}


@router.get("/rankings/kudosu")
async def get_kudosu_ranking() -> dict:
    return {"ranking": []}


# --- players and comments -------------------------------------------------


@router.get("/search")
async def search(
    user: CurrentUser,
    query: str = Query("", max_length=50),
    mode: str = Query("user"),
) -> dict:
    found = await bancho_data.search(query.strip(), 20) if mode == "user" else []
    return {"user": {"data": found, "total": len(found)}}


def _markdown(text: str) -> str:
    """Comments are plain text (the website saves them escaped for html)."""
    return re.sub(r"([\\`*_\[\]()<>#!|~])", r"\\\1", html.unescape(text))


@router.get("/comments")
async def get_comments(
    commentable_id: int = Query(0, ge=0, le=2_147_483_647),
    commentable_type: str = Query(""),
    page: int = Query(1, ge=1),
) -> dict:
    """Comments of all difficulties of a set, on the website they are under one of them."""
    rows = []
    if commentable_type == "beatmapset" and commentable_id and page == 1:
        rows = await bancho_data.comments(commentable_id)
    users = {
        row["userid"]: bancho_data.user_compact(
            row["userid"], row["name"], row["country"], row["priv"],
        )
        for row in rows
    }
    return {
        "comments": [
            {
                "id": row["id"], "parent_id": None, "user_id": row["userid"],
                "message": (
                    (f"**{_markdown(row['version'])}** " if row["version"] else "")
                    + _markdown(row["comment"])
                ),
                "replies_count": 0, "votes_count": 0, "pinned": False,
                "commentable_type": commentable_type, "commentable_id": commentable_id,
                # not known; the TSG client does not show it
                "created_at": "1970-01-01T00:00:00+00:00",
            }
            for row in rows
        ],
        "commentable_meta": [
            {
                "id": commentable_id, "type": commentable_type, "title": "", "url": "",
                "owner_id": None, "owner_title": None,
                "current_user_attributes": {"can_new_comment_reason": None},
            },
        ],
        "included_comments": [], "pinned_comments": [], "user_votes": [], "user_follow": False,
        "users": list(users.values()),
        "has_more": False, "has_more_id": None,
        "total": len(rows), "top_level_count": len(rows),
    }


@router.post("/comments")
async def add_comment(
    user: ActiveUser,
    commentable_type: str = Form(alias="comment[commentable_type]"),
    commentable_id: int = Form(alias="comment[commentable_id]", ge=1, le=2_147_483_647),
    message: str = Form(alias="comment[message]"),
    parent_id: int | None = Form(None, alias="comment[parent_id]"),
) -> dict:
    """The website has no replies and at most 80 characters."""
    message = " ".join(message.split())
    if commentable_type != "beatmapset" or parent_id is not None or not 0 < len(message) <= 80:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, detail="A comment can have up to 80 characters",
        )
    added = await bancho_data.write(
        "comment", user_id=user.id, set_id=commentable_id, message=message,
    )
    found = await get_comments(commentable_id, commentable_type, 1)
    return {**found, "comments": [c for c in found["comments"] if c["id"] == added["id"]]}


@router.delete("/comments/{comment_id}")
async def delete_comment(
    user: ActiveUser, comment_id: int = Path(ge=1, le=2_147_483_647),
) -> dict:
    await bancho_data.write("comment_delete", user_id=user.id, comment_id=comment_id)
    return {"comments": [], "users": [], "included_comments": [], "pinned_comments": []}


# --- clans ----------------------------------------------------------------


@router.get("/teams/{key}")
@router.get("/teams/{key}/", include_in_schema=False)
@router.get("/teams/{key}/{ruleset}")
async def get_team(key: str, ruleset: str = "osu") -> dict:
    """A clan by its id or @tag."""
    clan_id = int(key) if key.isascii() and key.isdigit() and len(key) < 10 else 0
    tag = key[1:7] if key.startswith("@") else ""
    found = None
    if clan_id or tag:
        found = await bancho_data.clan_page(clan_id, tag, bancho_data.ruleset_id(ruleset))
    if found is None:
        raise NOT_FOUND
    return found
