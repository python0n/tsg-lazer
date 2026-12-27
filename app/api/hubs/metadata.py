"""Metadata hub for user presence and beatmap updates.

This hub handles:
- User presence tracking (activity and status)
- Presence watching (subscribe to other users' presence changes)
- Beatmap metadata updates (GetChangesSince, BeatmapSetsUpdated)
"""

import asyncio
import logging
from dataclasses import dataclass

from fastapi import APIRouter
from fastapi import Request
from fastapi import WebSocket
from fastapi import WebSocketDisconnect
from fastapi.responses import JSONResponse

from app.api.hubs.base import SignalRConnection
from app.api.hubs.base import authenticate
from app.api.hubs.base import generate_connection_id
from app.api.hubs.base import handle_handshake
from app.api.hubs.base import negotiate
from app.api.hubs.base import run_message_loop
from app.api.hubs.base import send_completion
from app.api.hubs.base import send_invocation
from app.core.ratelimit import client_ip
from app.protocol.enums import UserActivityType
from app.protocol.enums import UserStatus
from app.protocol.models import BeatmapUpdates
from app.protocol.models import UserActivity
from app.protocol.models import UserPresence
from app.services import bancho_data
from app.services import rooms
from app.services import spectating
from app.services.bancho import BanchoUnavailable
from app.services.hub_state import get_hub_state_service

logger = logging.getLogger(__name__)
router = APIRouter()


@dataclass
class MetadataConnection(SignalRConnection):
    """Connection state for metadata hub."""

    watching_presence: bool = False
    activity: UserActivity | None = None
    status: UserStatus = UserStatus.ONLINE
    friends: frozenset[int] = frozenset()
    ip: str = ""
    friends_missing: bool = False  # bancho did not answer, keep_in_sync() asks again


# In-memory connection tracking (WebSocket objects can't be serialized to Redis)
# User state (presence) is stored in Redis for persistence
connections: dict[str, MetadataConnection] = {}  # connection_id -> connection
user_connections: dict[int, str] = {}  # user_id -> connection_id

# players of stable (and of the chat on the website), as bancho told last time
elsewhere: dict[int, UserPresence] = {}
SYNC_SECONDS = 2
# not more often than this when players do something here
SYNC_PAUSE = 0.5
_changed = asyncio.Event()


@router.post("/metadata/negotiate")
async def metadata_negotiate(request: Request) -> JSONResponse:
    """SignalR negotiate endpoint for metadata hub."""
    return await negotiate(request)


async def _broadcast_presence_update(
    user_id: int,
    activity: UserActivity | None,
    status: UserStatus | None,
) -> None:
    """Broadcast a user presence update to all watchers.

    Args:
        user_id: The user whose presence changed
        activity: The user's current activity (None if offline)
        status: The user's status (None if offline)
    """
    presence_data = None
    if status is not None:
        presence_data = UserPresence(activity=activity, status=status).to_msgpack()

    if user_id in user_connections or presence_data is None:
        _changed.set()
    for conn in list(connections.values()):
        try:
            if conn.watching_presence:
                await _send_presence(conn, "UserPresenceUpdated", user_id, presence_data)
            if user_id in conn.friends:
                await _send_presence(conn, "FriendPresenceUpdated", user_id, presence_data)
        except Exception as e:  # noqa: BLE001 (that player is just leaving)
            logger.warning(f"Failed to send presence update to user {conn.user_id}: {e}")


async def _send_presence(
    conn: MetadataConnection, target: str, user_id: int, presence_data: list | None,
) -> None:
    await send_invocation(conn.websocket, conn.use_messagepack, target, [user_id, presence_data])


def _present() -> dict[int, UserPresence]:
    """Everybody who is online, here or in stable."""
    found = dict(elsewhere)
    for conn_id in user_connections.values():
        conn = connections.get(conn_id)
        if conn is not None:
            found[conn.user_id] = UserPresence(activity=conn.activity, status=conn.status)
    return found


async def refresh_friends(user_id: int) -> None:
    """After connecting and after every change of the friend list."""
    conn = connections.get(user_connections.get(user_id, ""))
    if conn is None:
        return
    try:
        friends = frozenset(await bancho_data.friend_ids(user_id))
    except BanchoUnavailable:
        conn.friends_missing = True
        return
    conn.friends_missing = False
    present = _present()
    for friend in friends - conn.friends:
        if friend in present:
            await _send_presence(conn, "FriendPresenceUpdated", friend, present[friend].to_msgpack())
    for friend in conn.friends - friends:
        await _send_presence(conn, "FriendPresenceUpdated", friend, None)
    conn.friends = friends


# --- one list of online players with stable -------------------------------

_ACTIONS = {
    UserActivityType.IN_SOLO_GAME: "playing",
    UserActivityType.IN_PLAYLIST_GAME: "playing",
    UserActivityType.PLAYING_DAILY_CHALLENGE: "playing",
    UserActivityType.IN_MULTIPLAYER_GAME: "multiplaying",
    UserActivityType.SPECTATING_MULTIPLAYER_GAME: "watching",
    UserActivityType.WATCHING_REPLAY: "watching",
    UserActivityType.SPECTATING_USER: "watching",
    UserActivityType.SEARCHING_FOR_LOBBY: "lobby",
    UserActivityType.IN_LOBBY: "lobby",
    UserActivityType.EDITING_BEATMAP: "editing",
    UserActivityType.MODDING_BEATMAP: "modding",
    UserActivityType.TESTING_BEATMAP: "testing",
}
_VERBS = ("Clicking circles", "Bashing drums", "Catching fruit", "Smashing keys")


def to_stable(user_id: int, activity: UserActivity | None) -> dict:
    """What a player does here in the words of stable."""
    kind = activity.activity_type if activity else None
    entry = {"user_id": user_id, "action": _ACTIONS.get(kind, "idle")}
    if activity is not None and entry["action"] != "idle":
        entry["text"] = activity.beatmap_display_title[:300]
        # the id is negative for maps which are only on the disk of the player
        entry["map_id"] = activity.beatmap_id if 0 < activity.beatmap_id < 2**31 else 0
        entry["mode"] = activity.ruleset_id if activity.ruleset_id in range(4) else 0
    return entry


def from_stable(entry: dict) -> UserPresence:
    kind = {
        "playing": UserActivityType.IN_SOLO_GAME, "multiplaying": UserActivityType.IN_MULTIPLAYER_GAME,
        "editing": UserActivityType.EDITING_BEATMAP, "testing": UserActivityType.TESTING_BEATMAP,
        "modding": UserActivityType.MODDING_BEATMAP,
    }.get(entry["action"])
    activity = None
    if kind is not None and entry["text"]:
        activity = UserActivity(
            activity_type=kind, beatmap_id=entry["map_id"], beatmap_display_title=entry["text"],
            ruleset_id=entry["mode"], ruleset_playing_verb=_VERBS[entry["mode"]],
        )
    return UserPresence(activity=activity, status=UserStatus.ONLINE)


def _watched_in_stable(user_id: int) -> int:
    """The player of stable whom this one watches, 0 when there is none."""
    from app.api.hubs import spectator

    conn = spectator.connections.get(spectator.user_connections.get(user_id, ""))
    watched = conn.watching_users if conn is not None else set()
    if rooms.room_of(user_id) is not None:
        return 0  # the leaderboard of a match; how they play comes with the room
    return next((other for other in sorted(watched) if other in elsewhere), 0)


async def watched_users_changed() -> None:
    """Somebody began or stopped watching a player, who may be in stable."""
    try:
        await sync_with_stable()
    except BanchoUnavailable:
        pass  # keep_in_sync() asks again


async def sync_with_stable() -> None:
    here = [
        to_stable(conn.user_id, conn.activity) | {
            "ip": conn.ip[:45], "watching": _watched_in_stable(conn.user_id),
            "mods": spectating.mods_of(conn.user_id),
        }
        for conn in (connections.get(conn_id) for conn_id in list(user_connections.values()))
        if conn is not None and conn.status != UserStatus.OFFLINE
    ]
    answer, watchers = await bancho_data.online(here)
    from app.api.hubs.spectator import send_to_user

    for host in list(user_connections):
        await spectating.set_watchers(host, watchers.get(str(host), []), send_to_user)
    # somebody with both open is shown with what they do here
    now = {row["id"]: from_stable(row) for row in answer if row["id"] not in user_connections}
    before = dict(elsewhere)
    elsewhere.clear()
    elsewhere.update(now)
    await spectating.left(before.keys() - now.keys(), send_to_user)
    for user_id in before.keys() - now.keys():
        if user_id not in user_connections:
            await _broadcast_presence_update(user_id, None, None)
    for user_id, presence in now.items():
        old = before.get(user_id)
        if old is None or old.to_msgpack() != presence.to_msgpack():
            await _broadcast_presence_update(user_id, presence.activity, presence.status)


async def keep_in_sync() -> None:
    """Runs as long as the server does."""
    quiet = False
    while True:
        # what happens here is known in stable and on the website at once, the other way it has to be asked for
        await asyncio.sleep(SYNC_PAUSE)
        try:
            await asyncio.wait_for(_changed.wait(), SYNC_SECONDS - SYNC_PAUSE)
        except TimeoutError:
            pass
        _changed.clear()
        if quiet and not user_connections:
            continue  # bancho knows there is nobody here
        try:
            await sync_with_stable()
            quiet = not user_connections
            for user_id, conn_id in list(user_connections.items()):
                conn = connections.get(conn_id)
                if conn is not None and conn.friends_missing:
                    await refresh_friends(user_id)
        except BanchoUnavailable:
            pass  # restarting, the next one will do
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Online players: {e}")


async def broadcast_beatmap_updates(beatmap_set_ids: list[int], queue_id: int = 1) -> int:
    """Broadcast beatmap updates to all connected metadata clients.

    This triggers the client to re-fetch metadata for the specified beatmapsets.
    Returns the number of clients notified.
    """
    if not beatmap_set_ids:
        return 0

    updates = BeatmapUpdates(
        beatmap_set_ids=beatmap_set_ids,
        last_processed_queue_id=queue_id,
    )

    notified = 0
    for conn in list(connections.values()):
        try:
            await send_invocation(
                conn.websocket,
                conn.use_messagepack,
                "BeatmapSetsUpdated",
                [updates],
            )
            notified += 1
            logger.info(f"Sent beatmap update to connection {conn.connection_id}")
        except Exception as e:
            logger.warning(f"Failed to send beatmap update to {conn.connection_id}: {e}")

    return notified


def get_online_count() -> int:
    """Get the number of unique online users."""
    user_ids = {conn.user_id for conn in connections.values() if conn.user_id}
    return len(user_ids)


@router.websocket("/metadata")
async def metadata_websocket(websocket: WebSocket) -> None:
    """SignalR WebSocket endpoint for metadata hub with user presence tracking.

    State is persisted to Redis for:
    - User presence (activity + status) - survives brief disconnects
    - Presence watcher subscriptions
    """
    account = await authenticate(websocket)
    if account is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    connection_id = generate_connection_id()
    logger.info(f"Metadata hub connected: {connection_id}")

    hub_state = await get_hub_state_service()

    # Create connection tracking with initial online status
    conn = MetadataConnection(
        connection_id=connection_id,
        websocket=websocket,
        user_id=account.id,
        status=UserStatus.ONLINE,
        ip=client_ip(websocket),
    )
    connections[connection_id] = conn
    user_connections[conn.user_id] = connection_id

    try:
        # Handle handshake
        success, use_messagepack = await handle_handshake(websocket)
        if not success:
            await websocket.close()
            return

        conn.use_messagepack = use_messagepack
        logger.info(f"Metadata hub handshake complete: {connection_id} (msgpack={use_messagepack})")

        # Store initial presence in Redis and broadcast to watchers
        await hub_state.set_presence(conn.user_id, conn.activity, conn.status)
        await _broadcast_presence_update(conn.user_id, conn.activity, conn.status)
        await refresh_friends(conn.user_id)
        # the chat needs them on the list in bancho right away
        await watched_users_changed()

        async def on_ping() -> None:
            """Refresh presence TTL on ping."""
            await hub_state.refresh_presence_ttl(conn.user_id)

        async def handle_message(parsed: dict) -> bool | None:
            target = parsed.get("target", "")
            args = parsed.get("arguments", [])
            invocation_id = parsed.get("invocationId")
            logger.info(f"Metadata hub: {target}({len(args)} args)")

            if target == "BeginWatchingUserPresence":
                await hub_state.add_presence_watcher(conn.user_id)
                conn.watching_presence = True

                for user_id, presence in _present().items():
                    if user_id != conn.user_id:
                        await _send_presence(
                            conn, "UserPresenceUpdated", user_id, presence.to_msgpack(),
                        )

            elif target == "EndWatchingUserPresence":
                await hub_state.remove_presence_watcher(conn.user_id)
                conn.watching_presence = False

            elif target == "UpdateActivity":
                activity_data = args[0] if args else None
                conn.activity = UserActivity.from_msgpack(activity_data)

                await hub_state.set_presence(conn.user_id, conn.activity, conn.status)
                await _broadcast_presence_update(conn.user_id, conn.activity, conn.status)

            elif target == "UpdateStatus":
                if args and args[0] is not None:
                    try:
                        conn.status = UserStatus(args[0])
                    except ValueError:
                        conn.status = UserStatus.ONLINE
                else:
                    conn.status = UserStatus.ONLINE

                await hub_state.set_presence(conn.user_id, conn.activity, conn.status)
                await _broadcast_presence_update(conn.user_id, conn.activity, conn.status)

            elif target == "GetChangesSince":
                last_queue_id = args[0] if args else 0
                updates = BeatmapUpdates(
                    beatmap_set_ids=[],
                    last_processed_queue_id=last_queue_id,
                )
                await send_completion(websocket, conn.use_messagepack, invocation_id, updates)
                return True

        # Run message loop
        await run_message_loop(websocket, conn.use_messagepack, handle_message, on_ping=on_ping)

    except WebSocketDisconnect:
        logger.info(f"Metadata hub disconnected: {connection_id}")
    except Exception as e:
        logger.exception(f"Metadata hub error: {e}")
    finally:
        # The client may already be back on a newer connection; leave that one alone.
        if user_connections.get(conn.user_id) == connection_id:
            user_connections.pop(conn.user_id, None)
            await hub_state.remove_presence(conn.user_id)
            await hub_state.remove_presence_watcher(conn.user_id)
            await _broadcast_presence_update(conn.user_id, None, None)
        connections.pop(connection_id, None)
        logger.info(f"Metadata hub closed: {connection_id}")
