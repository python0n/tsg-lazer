"""Spectator hub for live gameplay streaming.

This hub handles:
- Players broadcasting their gameplay (BeginPlaySession, SendFrameData, EndPlaySession)
- Spectators watching players (StartWatchingUser, EndWatchingUser)
- Score processing notifications (UserScoreProcessed)
"""

import logging
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Request
from fastapi import WebSocket
from fastapi import WebSocketDisconnect
from fastapi.responses import JSONResponse

from app.api.hubs import metadata
from app.api.hubs.base import SignalRConnection
from app.api.hubs.base import authenticate
from app.api.hubs.base import generate_connection_id
from app.api.hubs.base import handle_handshake
from app.api.hubs.base import negotiate
from app.api.hubs.base import run_message_loop
from app.api.hubs.base import send_invocation
from app.protocol.enums import SpectatedUserState
from app.protocol.models import FrameDataBundle
from app.protocol.models import SpectatorState
from app.protocol.models import SpectatorUser
from app.services import replays
from app.services import rooms
from app.services import spectating
from app.services.bancho import BanchoUnavailable
from app.services.hub_state import get_hub_state_service

logger = logging.getLogger(__name__)
router = APIRouter()


@dataclass
class SpectatorConnection(SignalRConnection):
    """Connection state for spectator hub."""

    watching_users: set[int] = field(default_factory=set)
    is_playing: bool = False


# In-memory connection tracking (WebSocket objects can't be serialized to Redis)
# User state (playing, watches) is stored in Redis for persistence
connections: dict[str, SpectatorConnection] = {}  # connection_id -> connection
user_connections: dict[int, str] = {}  # user_id -> connection_id


@router.post("/spectator/negotiate")
async def spectator_negotiate(request: Request) -> JSONResponse:
    """SignalR negotiate endpoint for spectator hub."""
    return await negotiate(request)


async def _broadcast_to_watchers(target_user_id: int, target: str, arguments: list) -> None:
    """Broadcast a message to all users watching a specific user."""
    hub_state = await get_hub_state_service()
    watcher_user_ids = await hub_state.get_watchers(target_user_id)

    for watcher_user_id in watcher_user_ids:
        conn_id = user_connections.get(watcher_user_id)
        if not conn_id:
            continue

        conn = connections.get(conn_id)
        if not conn or not conn.websocket:
            continue

        try:
            await send_invocation(conn.websocket, conn.use_messagepack, target, arguments)
        except Exception as e:
            logger.warning(f"Failed to send to spectator watcher user {watcher_user_id}: {e}")


async def send_to_user(user_id: int, target: str, arguments: list) -> None:
    """Send a message to a specific user on the spectator hub."""
    conn_id = user_connections.get(user_id)
    if not conn_id:
        return

    conn = connections.get(conn_id)
    if not conn or not conn.websocket:
        return

    try:
        await send_invocation(conn.websocket, conn.use_messagepack, target, arguments)
    except Exception as e:
        logger.warning(f"Failed to send to spectator user {user_id}: {e}")


async def send_user_score_processed(user_id: int, score_id: int) -> None:
    """Notify a user that their score has been processed.

    This is called after score submission to trigger the client to
    fetch updated user statistics for the "Overall Ranking" panel.
    """
    await send_to_user(user_id, "UserScoreProcessed", [user_id, score_id])
    logger.info(f"Sent UserScoreProcessed for user {user_id}, score {score_id}")


@router.websocket("/spectator")
async def spectator_websocket(websocket: WebSocket) -> None:
    """SignalR WebSocket endpoint for spectator hub.

    State is persisted to Redis for:
    - Playing users (survives brief disconnects)
    - Watch relationships (can be restored on reconnect)
    """
    account = await authenticate(websocket)
    if account is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    connection_id = generate_connection_id()
    logger.info(f"Spectator hub connected: {connection_id}")

    hub_state = await get_hub_state_service()

    # Create connection tracking
    conn = SpectatorConnection(
        connection_id=connection_id,
        websocket=websocket,
        user_id=account.id,
    )
    connections[connection_id] = conn
    user_connections[conn.user_id] = connection_id

    # Track current play state locally (also persisted to Redis)
    current_state: SpectatorState | None = None
    score_token: int | None = None

    try:
        # Handle handshake
        success, use_messagepack = await handle_handshake(websocket)
        if not success:
            await websocket.close()
            return

        conn.use_messagepack = use_messagepack
        logger.info(f"Spectator hub handshake complete: {connection_id} (msgpack={use_messagepack})")

        # Restore previous watch state on reconnect
        previous_watches = await hub_state.get_watching(conn.user_id)
        if previous_watches:
            logger.info(f"User {conn.user_id} reconnected, restoring {len(previous_watches)} watches")
            conn.watching_users = previous_watches

        async def handle_message(parsed: dict) -> None:
            nonlocal current_state, score_token

            target = parsed.get("target", "")
            args = parsed.get("arguments", [])
            logger.debug(f"Spectator hub: {target}({len(args)} args)")

            if target in ("BeginPlaySession", "BeginPlaySessionV2"):
                score_token = args[0] if args else None
                state_data = args[1] if len(args) > 1 else {}
                current_state = SpectatorState.from_msgpack(state_data)
                conn.is_playing = True
                replays.begin(conn.user_id, score_token, current_state)

                await hub_state.set_playing(conn.user_id, current_state, score_token)
                await _broadcast_to_watchers(
                    conn.user_id,
                    "UserBeganPlaying",
                    [conn.user_id, current_state.to_msgpack()],
                )
                spectating.began(conn.user_id, current_state)
                logger.info(f"User {conn.user_id} began playing beatmap {current_state.beatmap_id}")

            elif target in ("SendFrameData", "SendFrameDataV2"):
                # V2 puts the token of the play before the frames
                token = args[0] if target.endswith("V2") else score_token
                frame_bundle = FrameDataBundle.from_msgpack(args[-1])
                replays.add(conn.user_id, token, frame_bundle)
                await _broadcast_to_watchers(
                    conn.user_id,
                    "UserSentFrames",
                    [conn.user_id, frame_bundle.to_msgpack()],
                )
                spectating.sent_frames(conn.user_id, frame_bundle)
                room = rooms.room_of(conn.user_id)
                if room is not None and room.shared:
                    try:
                        await room.lazer_frame(conn.user_id, frame_bundle)
                    except (BanchoUnavailable, HTTPException) as e:
                        logger.warning("frame for room %s: %r", room.id, e)

            elif target in ("EndPlaySession", "EndPlaySessionV2"):
                if target.endswith("V2"):
                    # only the token and how the play ended
                    token = args[0]
                    final_state = replace(
                        current_state or SpectatorState(), state=SpectatedUserState(args[1]),
                    )
                else:
                    token = score_token
                    final_state = SpectatorState.from_msgpack(args[0] if args else {})
                replays.finish(conn.user_id, token)
                if token != score_token:
                    return  # the end of an earlier play, a new one is already going on
                conn.is_playing = False

                await hub_state.remove_playing(conn.user_id)
                await _broadcast_to_watchers(
                    conn.user_id,
                    "UserFinishedPlaying",
                    [conn.user_id, final_state.to_msgpack()],
                )
                spectating.finished(conn.user_id, final_state.state)
                current_state = None
                score_token = None
                logger.info(f"User {conn.user_id} finished playing")

            elif target == "StartWatchingUser":
                target_user_id = args[0] if args else 0
                conn.watching_users.add(target_user_id)

                await hub_state.add_watcher(conn.user_id, target_user_id)

                # Send current playing state if target is playing
                target_playing = await hub_state.get_playing(target_user_id)
                if target_playing:
                    await send_invocation(
                        websocket,
                        conn.use_messagepack,
                        "UserBeganPlaying",
                        [target_user_id, target_playing.state.to_msgpack()],
                    )
                    logger.info(f"Sent playing state: user {target_user_id} is playing")

                # Notify target user
                watcher = SpectatorUser(online_id=conn.user_id, username=account.name)
                await send_to_user(
                    target_user_id,
                    "UserStartedWatching",
                    [[watcher.to_msgpack()]],
                )
                await metadata.watched_users_changed()
                logger.info(f"User {conn.user_id} started watching user {target_user_id}")

            elif target == "EndWatchingUser":
                target_user_id = args[0] if args else 0
                conn.watching_users.discard(target_user_id)

                await hub_state.remove_watcher(conn.user_id, target_user_id)
                await send_to_user(target_user_id, "UserEndedWatching", [conn.user_id])
                spectating.stopped_watching(conn.user_id, target_user_id)
                await metadata.watched_users_changed()
                logger.info(f"User {conn.user_id} stopped watching user {target_user_id}")

        # Run message loop
        await run_message_loop(websocket, conn.use_messagepack, handle_message)

    except WebSocketDisconnect:
        logger.info(f"Spectator hub disconnected: {connection_id}")
    except Exception as e:
        logger.exception(f"Spectator hub error: {e}")
    finally:
        # Cleanup Redis state
        if conn.is_playing:
            spectating.finished(conn.user_id, SpectatedUserState.QUIT)
            await hub_state.remove_playing(conn.user_id)
            if current_state:
                await _broadcast_to_watchers(
                    conn.user_id,
                    "UserFinishedPlaying",
                    [conn.user_id, current_state.to_msgpack()],
                )

        # The client may already be back on a newer connection; leave that one alone.
        if user_connections.get(conn.user_id) == connection_id:
            await hub_state.clear_user_watches(conn.user_id)
            user_connections.pop(conn.user_id, None)
        connections.pop(connection_id, None)
        logger.info(f"Spectator hub closed: {connection_id}")
