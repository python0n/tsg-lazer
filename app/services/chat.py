"""Chat: bancho has the channels and messages, players of lazer get them over the websocket.

bancho is asked for news with a request it answers as soon as something happens.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable
from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from typing import Any

import httpx

from app.services import bancho_data
from app.services import shared_rooms
from app.services import spectating
from app.services.bancho import BanchoUnavailable
from app.services.rooms import Room

logger = logging.getLogger(__name__)

WAIT = 20.0
MESSAGE_LENGTH = 450

# (when, who): messages of silenced players disappear from open games
_silences: deque[tuple[int, int]] = deque(maxlen=200)


def message(row: dict, channel_id: int) -> dict:
    sender = row["sender"]
    return {
        "message_id": row["id"],
        "channel_id": channel_id,
        "is_action": row["action"],
        "type": "action" if row["action"] else "plain",
        "timestamp": datetime.fromtimestamp(row["id"] / 1000, UTC).isoformat(),
        "content": row["text"],
        "sender_id": sender["id"],
        "sender": bancho_data.user_compact(
            sender["id"], sender["name"], sender["country"], sender["priv"],
        ),
        "uuid": row.get("uuid") or "",
    }


def channel(row: dict, user_id: int) -> dict:
    private = row["type"] == "PM"
    return {
        "channel_id": row["id"],
        "name": row["name"],
        "description": row["topic"],
        "type": row["type"],
        "icon": bancho_data.user_compact(row["with"], row["name"], "xx")["avatar_url"] if private else None,
        "last_message_id": row.get("last"),
        "last_read_id": row.get("read"),
        "message_length_limit": MESSAGE_LENGTH,
        "active_user_count": None if private else row["users"],
        "users": [user_id, row["with"]] if private else [],
    }


async def channels(user_id: int) -> list[dict]:
    answer = await bancho_data._lazer("chat_channels", user_id=user_id)
    return [channel(row, user_id) for row in answer["channels"]]


async def joined(user_id: int) -> list[dict]:
    answer = await bancho_data._lazer("chat_joined", user_id=user_id)
    return [channel(row, user_id) for row in answer["channels"]]


async def one(user_id: int, channel_id: int, *, join: bool = False) -> dict | None:
    answer = await bancho_data._lazer(
        "chat_join" if join else "chat_channel", user_id=user_id, channel_id=channel_id,
    )
    return channel(answer["channel"], user_id) if answer.get("channel") else None


async def leave(user_id: int, channel_id: int) -> None:
    await bancho_data._lazer("chat_leave", user_id=user_id, channel_id=channel_id)


async def read(user_id: int, channel_id: int, message_id: int) -> None:
    await bancho_data._lazer(
        "chat_read", user_id=user_id, channel_id=channel_id, message_id=message_id,
    )


async def messages(user_id: int, channel_id: int, limit: int = 50) -> list[dict] | None:
    answer = await bancho_data._lazer(
        "chat_messages", user_id=user_id, channel_id=channel_id, limit=limit,
    )
    if "messages" not in answer:
        return None
    return [message(row, channel_id) for row in answer["messages"]]


async def send(user_id: int, channel_id: int, text: str, action: bool, uuid: str) -> dict | str:
    """The message as everybody sees it, or why it was not sent."""
    answer = await bancho_data.write(
        "chat_send", user_id=user_id, channel_id=channel_id, text=text[:2000], action=action,
        uuid=uuid[:64],
    )
    return answer.get("refused") or message(answer["message"], channel_id)


async def send_to_room(
    room: Room, user_id: int, text: str, action: bool, uuid: str,
    deliver: Callable[[int, dict], Awaitable[None]],
) -> dict | str:
    """Rooms are known only here, bancho just checks whether the player may write."""
    if room.shared:  # everybody gets it with the other messages of the room, see `_pass_on`
        answer = await bancho_data.write(
            "room_say", user_id=user_id, text=text[:2000], action=action, uuid=uuid[:64],
        )
        return answer.get("refused") or message(answer["message"], room.data.channel_id)
    answer = await bancho_data.write(
        "chat_room_message", user_id=user_id, channel_id=room.data.channel_id, text=text[:2000],
        action=action, uuid=uuid[:64],
        match_id=room.history.match_id if room.history else None,
    )
    if "refused" in answer:
        return answer["refused"]
    return await _show(room, answer["message"], deliver)


async def _show(
    room: Room, row: dict, deliver: Callable[[int, dict], Awaitable[None]],
) -> dict:
    new = message(row, room.data.channel_id)
    room.messages = [*room.messages[-99:], new]
    for user in list(room.users):
        await deliver(user.user_id, {
            "event": "chat.message.new", "data": {"messages": [new], "users": [new["sender"]]},
        })
    return new


async def invite_from_stable(
    room: Room, user_id: int, other_id: int, deliver: Callable[[int, dict], Awaitable[None]],
) -> str | None:
    """
    Somebody who is not in lazer can't come to a room only for lazer: BanchoBot tells them why,
    and the room too. Returns why it was not possible even to tell.
    """
    answer = await bancho_data.write(
        "invite_only_lazer", user_id=user_id, target_id=other_id, name=room.settings.name[:100],
    )
    if "refused" in answer:
        return answer["refused"]
    await _show(room, answer["message"], deliver)
    return None


def room_channel(room: Room) -> dict:
    return channel({
        "id": room.data.channel_id, "name": f"#lazermp_{room.id}", "topic": room.settings.name,
        "type": "MULTIPLAYER", "users": len(room.users),
        "last": room.messages[-1]["message_id"] if room.messages else None,
    }, 0)


def silences(since: int | None) -> list[dict]:
    """Silences given after `since` (seconds)."""
    if since is None:
        return []
    return [{"id": when, "user_id": user_id} for when, user_id in _silences if when > since]


async def listen(deliver: Callable[[int, dict], Awaitable[None]]) -> None:
    """Runs as long as the server does; `deliver` sends a websocket event to a player."""
    from app.api.hubs.multiplayer import reload_shared_rooms

    last, boot = 0, None
    while True:
        try:
            response = await bancho_data._get_client().post(
                "/v1/lazer/chat_events", json={"after": last, "wait": WAIT}, timeout=WAIT + 10,
            )
            if response.status_code != 200:
                raise BanchoUnavailable
            answer = response.json()
            if answer["boot"] != boot:
                await reload_shared_rooms()
                boot = answer["boot"]
        except (httpx.HTTPError, BanchoUnavailable):
            await asyncio.sleep(2)  # restarting
            continue
        last = answer["last"]
        for event in answer["events"]:
            try:
                await _pass_on(event, deliver)
            except Exception as e:  # noqa: BLE001 (one odd message is no reason to stop)
                logger.exception(f"Chat: {e}")


async def _pass_on(event: dict[str, Any], deliver: Callable[[int, dict], Awaitable[None]]) -> None:
    if "play" in event or "stable_watchers" in event:
        from app.api.hubs.spectator import send_to_user

        if "play" in event:
            await spectating.on_event(event, send_to_user)
        else:
            await spectating.set_watchers(event["host"], event["stable_watchers"], send_to_user)
        return
    if "room_message" in event:
        room = shared_rooms.by_number(event["room_message"])
        if room is None:
            return
        new = message(event["message"], room.data.channel_id)
        room.messages = [*room.messages[-99:], new]
        for user_id in event["users"]:
            await deliver(user_id, {
                "event": "chat.message.new", "data": {"messages": [new], "users": [new["sender"]]},
            })
        return
    if event.keys() & {"room", "room_gone", "room_frame", "room_invite"}:
        from app.api.hubs.multiplayer import on_shared_room

        await on_shared_room(event)
        return
    if "silenced" in event:
        _silences.append((int(time.time()), event["silenced"]))
        return
    for user_id, channel_id in event["channels"].items():
        new = message(event["message"], channel_id)
        await deliver(int(user_id), {
            "event": "chat.message.new", "data": {"messages": [new], "users": [new["sender"]]},
        })
