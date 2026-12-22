"""Blocked players, the same list as in stable."""

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Query
from fastapi import status

from app.api.deps import CurrentUser
from app.api.hubs.metadata import refresh_friends
from app.services import bancho_data

router = APIRouter()

MAX_ID = 2_147_483_647


@router.get("/blocks")
async def get_blocks(user: CurrentUser) -> list[dict]:
    return await bancho_data.blocks(user.id)


@router.post("/blocks")
async def add_block(user: CurrentUser, target: int = Query(ge=1, le=MAX_ID)) -> dict:
    if target == user.id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="That is you")
    relation = await bancho_data.set_block(user.id, target, add=True)
    if relation is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found")
    await refresh_friends(user.id)  # no longer a friend
    return {"user_relation": relation}


@router.delete("/blocks/{target_id}")
async def remove_block(target_id: int, user: CurrentUser) -> dict:
    await bancho_data.set_block(user.id, target_id, add=False)
    return {}
