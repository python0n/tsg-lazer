"""Notifications endpoints and WebSocket."""

import asyncio
import json
import logging
from datetime import UTC
from datetime import datetime

from fastapi import APIRouter
from fastapi import Request
from fastapi import WebSocket
from fastapi import WebSocketDisconnect

from app.api.deps import CurrentUser
from app.api.hubs.base import authenticate

logger = logging.getLogger(__name__)
router = APIRouter()

_connected: dict[int, set[WebSocket]] = {}


async def send_medal(user_id: int, medal: dict) -> None:
    """The client shows the medal on the whole screen when it gets this."""
    message = json.dumps({
        "event": "new",
        "data": {
            "id": 0,
            "name": "user_achievement_unlock",
            "created_at": datetime.now(UTC).isoformat(),
            "object_type": "achievement",
            "object_id": medal["id"],
            "source_user_id": user_id,
            "is_read": False,
            "details": {
                "achievement_id": medal["id"], "slug": medal["file"], "title": medal["name"],
                "description": medal["desc"], "user_id": user_id,
            },
        },
    })
    for websocket in list(_connected.get(user_id, ())):
        try:
            await websocket.send_text(message)
        except Exception as e:  # noqa: BLE001 (it is just closing)
            logger.info("medal not shown to %s: %r", user_id, e)


@router.get("/notifications")
async def get_notifications(user: CurrentUser, request: Request) -> dict:
    """Get user notifications."""
    # Build WebSocket URL for notifications.
    # Behind nginx the internal scheme is http, so trust X-Forwarded-Proto and
    # default to wss (the public deployment is HTTPS-only).
    forwarded_proto = request.headers.get("x-forwarded-proto", "").lower()
    scheme = "ws" if forwarded_proto == "http" else "wss"
    host = request.headers.get("host", "localhost:8000")
    notification_endpoint = f"{scheme}://{host}/api/v2/notifications/websocket"

    return {
        "has_more": False,
        "notifications": [],
        "notification_endpoint": notification_endpoint,
    }


@router.post("/notifications/mark-read")
async def mark_notifications_read(user: CurrentUser) -> dict:
    """Mark notifications as read."""
    return {}


@router.websocket("/notifications/websocket")
async def notifications_websocket(websocket: WebSocket) -> None:
    """WebSocket endpoint for real-time notifications.

    This uses a simple JSON protocol (not SignalR):
    - Messages are JSON objects with: event, data, error
    - No handshake required, just send/receive JSON
    """
    account = await authenticate(websocket)
    if account is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    _connected.setdefault(account.id, set()).add(websocket)
    logger.info("Notifications WebSocket connected")

    try:
        while True:
            try:
                # Wait for messages with timeout, send keepalive if needed
                message = await asyncio.wait_for(websocket.receive(), timeout=30.0)

                if message.get("type") == "websocket.disconnect":
                    break

                if "text" in message:
                    try:
                        data = json.loads(message["text"])
                        event = data.get("event", "")
                        logger.info(f"Notifications received event: {event}")

                        # Handle different event types
                        if event == "chat.start":
                            # Client wants to start receiving chat messages
                            await websocket.send_text(
                                json.dumps({
                                    "event": "chat.start",
                                    "data": {},
                                }),
                            )
                    except json.JSONDecodeError:
                        logger.warning(f"Invalid JSON in notifications: {message['text']!r}")

            except asyncio.TimeoutError:
                # Send a keepalive/ping to keep connection alive
                pass

    except WebSocketDisconnect:
        logger.info("Notifications WebSocket disconnected")
    except Exception as e:
        logger.exception(f"Notifications WebSocket error: {e}")
    finally:
        own = _connected.get(account.id, set())
        own.discard(websocket)
        if not own:
            _connected.pop(account.id, None)
        logger.info("Notifications WebSocket connection closed")
