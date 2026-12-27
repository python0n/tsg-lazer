"""Multiplayer hub: calls of the game go to `services.rooms`, changes of a room come back."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from dataclasses import field

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Request
from fastapi import WebSocket
from fastapi import WebSocketDisconnect
from fastapi.responses import JSONResponse

from app.api.hubs.base import HubError
from app.api.hubs.base import authenticate
from app.api.hubs.base import handle_handshake
from app.api.hubs.base import negotiate
from app.api.hubs.base import run_message_loop
from app.protocol.enums import MultiplayerUserState
from app.protocol.models import APIMod
from app.protocol.models import BeatmapAvailability
from app.protocol.models import MultiplayerPlaylistItem
from app.protocol.models import MultiplayerRoom
from app.protocol.models import MultiplayerRoomSettings
from app.protocol.serialization import pack_completion
from app.protocol.serialization import pack_invocation
from app.services import bancho_data
from app.services import maps
from app.services import rooms
from app.services import shared_rooms
from app.services.bancho import BanchoUnavailable

logger = logging.getLogger(__name__)
router = APIRouter()

WAITING_MESSAGES = 2000  # a game which does not read any more is disconnected
INVITE_PAUSE = 10.0
MAX_MODS = 100  # the game has fewer


@dataclass(eq=False)
class Connection:
    """Messages wait in a queue, so one slow game does not stop the whole room."""

    user_id: int
    websocket: WebSocket
    active: bool
    waiting: asyncio.Queue[bytes] = field(default_factory=lambda: asyncio.Queue(WAITING_MESSAGES))

    def put(self, message: bytes) -> None:
        try:
            self.waiting.put_nowait(message)
        except asyncio.QueueFull:
            logger.warning("the game of %s does not read messages of its room", self.user_id)

    async def write(self) -> None:
        try:
            while True:
                await self.websocket.send_bytes(await self.waiting.get())
        except (RuntimeError, WebSocketDisconnect):
            return  # closed; the message loop notices it by itself


_connections: dict[int, Connection] = {}
_invited: dict[tuple[int, int], float] = {}


async def _send(user_id: int, target: str, arguments: list) -> None:
    # packed at once: the objects change before the message leaves
    if (connection := _connections.get(user_id)) is not None:
        connection.put(pack_invocation(target, arguments))


async def on_shared_room(event: dict) -> None:
    """What happened in a room of stable."""
    if "room" in event:
        shared_rooms.on_picture(event["room"], _send)
    elif "room_gone" in event:
        await shared_rooms.on_gone(event["room_gone"])
    elif "room_frame" in event:
        if (room := shared_rooms.by_number(event["room_frame"])) is not None:
            await room.stable_frame(event)
    elif "room_invite" in event:
        await _send(event["user_id"], "Invited", [
            event["by"], shared_rooms.SHARED + event["room_invite"], event["password"],
        ])


async def reload_shared_rooms() -> None:
    await shared_rooms.reload(_send)


async def _check_map(item: MultiplayerPlaylistItem) -> None:
    """Only maps everybody can get from here."""
    if len(item.required_mods) + len(item.allowed_mods) > MAX_MODS:
        raise HubError("There are too many mods.")
    if any(m.acronym in bancho_data.CHEAT_MODS for m in item.required_mods + item.allowed_mods):
        raise HubError("TSG!cheat mods can't be used in multiplayer.")
    if item.ruleset_id not in range(4):
        raise HubError("TSG does not have this game mode.")
    found = await maps.lookup(map_id=item.beatmap_id)
    if found is None:
        raise HubError("This map is not on TSG.")
    if found["checksum"] != item.beatmap_checksum:
        raise HubError("Your version of this map is out of date, update it first.")
    rooms.remember_map(found)


async def _invite(user_id: int, other_id: int) -> None:
    room = rooms.must_be_in(user_id)
    if room.shared:
        async with room.lock:
            await room.invite(user_id, other_id)
        return
    if other_id not in _connections:
        raise HubError(
            "This player is not in TSG Lazer right now, and this room is only for TSG Lazer. "
            "Make a room with \"Stable and lazer\" to invite players of stable.",
        )
    if any(row["target_id"] == user_id for row in await bancho_data.blocks(other_id)):
        raise HubError("Cannot perform action due to user being blocked.")  # translated by the client
    now = time.monotonic()
    if now - _invited.get((user_id, other_id), -INVITE_PAUSE) < INVITE_PAUSE:
        raise HubError("You have just invited this player.")
    _invited[user_id, other_id] = now
    await _send(other_id, "Invited", [user_id, room.id, room.settings.password])


async def _call(connection: Connection, target: str, args: list) -> list | None:
    """One method of the hub, returns the whole room when the player has just come in."""
    user_id = connection.user_id
    if target in ("CreateRoom", "JoinRoom", "JoinRoomWithPassword") and not connection.active:
        raise HubError("Your account is restricted.")
    if target == "CreateRoom":
        wanted = MultiplayerRoom.from_msgpack(args[0])
        for item in wanted.playlist[:rooms.ITEMS_PER_HOST]:
            await _check_map(item)
        if wanted.settings.shared:
            if rooms.room_of(user_id) is not None:
                raise HubError("You are already in a room.")
            return await shared_rooms.create(user_id, wanted, _send)
        return await rooms.create(user_id, wanted, _send, keep_history=True)
    if target in ("JoinRoom", "JoinRoomWithPassword"):
        password = (args[1] or "") if len(args) > 1 else ""
        found = rooms.find(args[0])
        if found is not None and found.shared and found.ended is None:
            if rooms.room_of(user_id) is not None:
                raise HubError("You are already in a room.")
            return await shared_rooms.join(user_id, found, password, _send)
        return await rooms.join(user_id, args[0], password)
    if target == "LeaveRoom":
        await rooms.leave(user_id)
        return None
    if target == "KickUser":
        await rooms.kick(user_id, args[0])
        return None
    if target == "InvitePlayer":
        await _invite(user_id, args[0])
        return None

    room = rooms.must_be_in(user_id)
    item = None
    if target in ("AddPlaylistItem", "EditPlaylistItem"):
        item = MultiplayerPlaylistItem.from_msgpack(args[0])
        await _check_map(item)
    async with room.lock:
        match target:
            case "TransferHost":
                await room.give_host(user_id, args[0])
            case "ChangeSettings":
                await room.change_settings(user_id, MultiplayerRoomSettings.from_msgpack(args[0]))
            case "ChangeState":
                await room.change_state(user_id, MultiplayerUserState(args[0]))
            case "ChangeBeatmapAvailability":
                await room.availability(user_id, BeatmapAvailability.from_msgpack(args[0]))
            case "ChangeUserStyle":
                await room.change_style(user_id, args[0], args[1])
            case "ChangeUserMods":
                chosen = APIMod.from_list((args[0] or [])[:MAX_MODS])
                if any(m.acronym in bancho_data.CHEAT_MODS for m in chosen):
                    raise HubError("TSG!cheat mods can't be used in multiplayer.")
                await room.change_mods(user_id, chosen)
            case "SendMatchRequest":
                await room.request(user_id, args[0][0], args[0][1])
            case "StartMatch":
                await room.start(user_id)
            case "AbortMatch":
                await room.abort_match(user_id)
            case "AbortGameplay":
                await room.abort_gameplay(user_id)
            case "VoteToSkipIntro":
                await room.vote_to_skip(user_id)
            case "AddPlaylistItem":
                await room.add_item(user_id, item)
            case "EditPlaylistItem":
                await room.edit_item(user_id, item)
            case "RemovePlaylistItem":
                await room.remove_item(user_id, args[0])
            case _:
                raise HubError("TSG does not have that.")
    return None


@router.post("/multiplayer/negotiate")
async def multiplayer_negotiate(request: Request) -> JSONResponse:
    """SignalR negotiate endpoint for multiplayer hub."""
    return await negotiate(request)


@router.websocket("/multiplayer")
async def multiplayer_websocket(websocket: WebSocket) -> None:
    account = await authenticate(websocket)
    if account is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    connection = Connection(account.id, websocket, bool(account.priv & 1))
    writer = None
    try:
        success, use_messagepack = await handle_handshake(websocket)
        if not success or not use_messagepack:
            await websocket.close()
            return

        # a second game of the same player takes over
        await rooms.leave(connection.user_id)
        _connections[connection.user_id] = connection
        writer = asyncio.create_task(connection.write())

        async def handle_message(parsed: dict) -> bool:
            target, args = parsed.get("target", ""), parsed.get("arguments", [])
            if _connections.get(connection.user_id) is not connection:
                raise HubError("You are playing in another window.")
            if target.startswith(("Matchmaking", "GetMatchmaking")):
                return False  # quick play, hidden in our client; it gets an empty answer
            try:
                room = await _call(connection, target, args)
            except rooms.RoomError as e:
                raise HubError(str(e)) from e
            except (BanchoUnavailable, HTTPException) as e:
                raise HubError("TSG does not answer, try again in a moment.") from e
            if room is None:
                return False
            # in the same queue as the changes, so none of them comes before it
            connection.put(pack_completion(parsed.get("invocationId"), room))
            return True

        await run_message_loop(websocket, use_messagepack, handle_message)

    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        logger.exception(f"Multiplayer hub error: {e}")
    finally:
        if writer is not None:
            writer.cancel()
        if _connections.get(connection.user_id) is connection:
            del _connections[connection.user_id]
            await rooms.leave(connection.user_id)
