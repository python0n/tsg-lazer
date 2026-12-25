"""Chat endpoints; new messages come through the websocket of notifications."""

from typing import Annotated

from fastapi import APIRouter
from fastapi import Form
from fastapi import HTTPException
from fastapi import Path
from fastapi import Query
from fastapi import status
from fastapi.responses import JSONResponse

from app.api.deps import ActiveUser
from app.api.deps import CurrentUser
from app.api.v2.notifications import send_to
from app.services import chat
from app.services import rooms

router = APIRouter()

ChannelId = Annotated[int, Path(ge=1, le=2_147_483_647)]
UserId = Annotated[int, Form(ge=1, le=1_000_000_000)]
Text = Annotated[str, Form(max_length=5000)]

PM_CHANNELS = 1_000_000_000  # as in bancho: + id of the other player


def _room(user_id: int, channel_id: int) -> rooms.Room | None:
    """The multiplayer room of the player, when this is its channel."""
    room = rooms.room_of(user_id)
    return room if room is not None and room.data.channel_id == channel_id else None


def _refused(reason: str) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": reason})


@router.post("/chat/ack")
async def chat_ack(
    user: CurrentUser,
    since: Annotated[int | None, Form()] = None,
    history_since: Annotated[int | None, Form()] = None,
) -> dict:
    """Asked every minute; says whose messages have to disappear."""
    # numbers of messages are milliseconds, numbers of silences are seconds
    after = history_since if history_since is not None else since // 1000 if since else None
    return {"silences": chat.silences(after)}


@router.get("/chat/channels")
async def get_channels(user: CurrentUser) -> list:
    """Channels to choose from."""
    return await chat.channels(user.id)


@router.post("/chat/channels", response_model=None)
async def open_private(user: ActiveUser, target_id: UserId) -> dict | JSONResponse:
    """A private chat with a player."""
    channel_id = PM_CHANNELS + target_id
    if target_id == user.id or await chat.one(user.id, channel_id, join=True) is None:
        return _refused("You can't talk with this player.")
    return {
        "channel_id": channel_id, "recent_messages": await chat.messages(user.id, channel_id) or [],
    }


@router.post("/chat/new", response_model=None)
async def first_message(
    user: ActiveUser, target_id: UserId, message: Text,
    is_action: Annotated[bool, Form()] = False, uuid: Annotated[str, Form()] = "",
) -> dict | JSONResponse:
    channel_id = PM_CHANNELS + target_id
    if target_id == user.id or await chat.one(user.id, channel_id, join=True) is None:
        return _refused("You can't talk with this player.")
    sent = await chat.send(user.id, channel_id, message, is_action, uuid)
    return _refused(sent) if isinstance(sent, str) else {"new_channel_id": channel_id, "message": sent}


@router.get("/chat/channels/{channel_id}")
async def get_channel(user: CurrentUser, channel_id: ChannelId) -> dict:
    room = _room(user.id, channel_id)
    found = chat.room_channel(room) if room else await chat.one(user.id, channel_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return {"channel": found, "users": []}


@router.put("/chat/channels/{channel_id}/users/{user_id}")
async def join(user: CurrentUser, channel_id: ChannelId, user_id: int) -> dict:
    if room := _room(user.id, channel_id):
        return chat.room_channel(room)
    found = await chat.one(user.id, channel_id, join=True) if user_id == user.id else None
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return found


@router.delete(
    "/chat/channels/{channel_id}/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT,
)
async def leave(user: CurrentUser, channel_id: ChannelId, user_id: int) -> None:
    if user_id == user.id and not rooms.is_channel(channel_id):
        await chat.leave(user.id, channel_id)


@router.get("/chat/channels/{channel_id}/messages")
async def get_messages(
    user: CurrentUser, channel_id: ChannelId, limit: int = Query(50, ge=1, le=50),
) -> list:
    if room := _room(user.id, channel_id):
        return room.messages[-limit:]
    found = await chat.messages(user.id, channel_id, limit)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return found


@router.post("/chat/channels/{channel_id}/messages", response_model=None)
async def post_message(
    user: ActiveUser, channel_id: ChannelId, message: Text,
    is_action: Annotated[bool, Form()] = False, uuid: Annotated[str, Form()] = "",
) -> dict | JSONResponse:
    if room := _room(user.id, channel_id):
        sent = await chat.send_to_room(room, user.id, message, is_action, uuid, send_to)
    else:
        sent = await chat.send(user.id, channel_id, message, is_action, uuid)
    return _refused(sent) if isinstance(sent, str) else sent


@router.put(
    "/chat/channels/{channel_id}/mark-as-read/{message_id}", status_code=status.HTTP_204_NO_CONTENT,
)
async def mark_as_read(
    user: CurrentUser, channel_id: ChannelId, message_id: Annotated[int, Path(ge=0, le=2**62)],
) -> None:
    if not rooms.is_channel(channel_id):
        await chat.read(user.id, channel_id, message_id)


@router.get("/chat/presence")
async def get_presence(user: CurrentUser) -> list:
    return await chat.joined(user.id)


@router.get("/chat/updates")
async def get_chat_updates(user: CurrentUser) -> dict:
    """Channels which were open last time; their messages are fetched one by one."""
    return {"messages": [], "presence": await chat.joined(user.id), "silences": []}
