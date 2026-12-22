"""Tags of maps, given by players who passed them."""

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Path
from fastapi import status

from app.api.deps import ActiveUser
from app.services import bancho_data
from app.services import tags

router = APIRouter()


@router.get("/tags")
async def get_tags() -> dict:
    return {"tags": tags.everything()}


async def _vote(user_id: int, beatmap_id: int, tag_id: int, *, add: bool) -> None:
    if not tags.exists(tag_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No such tag")
    await bancho_data.write(
        "map_tag", user_id=user_id, map_id=beatmap_id, tag_id=tag_id, add=add,
    )


@router.put("/beatmaps/{beatmap_id}/tags/{tag_id}", status_code=status.HTTP_204_NO_CONTENT)
async def add_tag(
    user: ActiveUser, tag_id: int, beatmap_id: int = Path(ge=1, le=2_147_483_647),
) -> None:
    await _vote(user.id, beatmap_id, tag_id, add=True)


@router.delete("/beatmaps/{beatmap_id}/tags/{tag_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_tag(
    user: ActiveUser, tag_id: int, beatmap_id: int = Path(ge=1, le=2_147_483_647),
) -> None:
    await _vote(user.id, beatmap_id, tag_id, add=False)
