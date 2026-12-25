"""Shared SignalR hub utilities and base classes.

This module provides common functionality for SignalR WebSocket hubs:
- Connection ID generation
- Negotiate response creation
- Handshake handling
- Message parsing (JSON and MessagePack)
- Ping/pong handling
- Invocation sending
"""

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi import WebSocket
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection

from app.api.deps import account_from_token
from app.protocol.serialization import pack_invocation
from app.protocol.serialization import pack_ping
from app.protocol.serialization import pack_void_completion
from app.protocol.serialization import serialize_argument
from app.protocol.serialization import unpack_messages
from app.services import bancho

logger = logging.getLogger(__name__)

# SignalR protocol constants
SIGNALR_RECORD_SEPARATOR = "\x1e"

# The client hangs up after 30 s without anything from the server, no matter how
# much it sends itself (during a play it sends frames all the time)
PING_INTERVAL = 10.0


class HubError(Exception):
    """The client shows the text to the player."""


@dataclass
class SignalRConnection:
    """Base connection tracking for SignalR hubs."""

    connection_id: str
    websocket: WebSocket
    user_id: int = 0
    use_messagepack: bool = False


async def authenticate(connection: HTTPConnection) -> bancho.BanchoAccount | None:
    """The account behind the bearer token of a negotiate request or websocket."""
    scheme, _, token = connection.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    try:
        return await account_from_token(token)
    except bancho.BanchoUnavailable:
        return None


async def negotiate(request: Request) -> JSONResponse:
    if await authenticate(request) is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse(create_negotiate_response())


def generate_connection_id() -> str:
    """Generate a unique connection ID."""
    return secrets.token_urlsafe(16)


def create_negotiate_response() -> dict:
    """Create a SignalR negotiate response."""
    connection_id = generate_connection_id()
    return {
        "connectionId": connection_id,
        "connectionToken": connection_id,
        "negotiateVersion": 1,
        "availableTransports": [
            {
                "transport": "WebSockets",
                "transferFormats": ["Text", "Binary"],
            },
        ],
    }


async def handle_handshake(websocket: WebSocket) -> tuple[bool, bool]:
    """Handle SignalR handshake.

    Returns:
        Tuple of (success, use_messagepack)
    """
    message = await websocket.receive()

    if "text" in message:
        handshake_data = message["text"]
    elif "bytes" in message:
        handshake_data = message["bytes"].decode("utf-8")
    else:
        return False, False

    handshake_msg = handshake_data.rstrip(SIGNALR_RECORD_SEPARATOR)

    try:
        handshake = json.loads(handshake_msg)
        use_messagepack = handshake.get("protocol") == "messagepack"
    except json.JSONDecodeError:
        return False, False

    # Send handshake response (empty object means success, always JSON)
    await websocket.send_text("{}" + SIGNALR_RECORD_SEPARATOR)

    return True, use_messagepack


def parse_messages(data: bytes | str, use_messagepack: bool) -> list[dict[str, Any]]:
    """Parse incoming SignalR messages.

    Args:
        data: Raw message data (bytes for MessagePack, str for JSON)
        use_messagepack: Whether to parse as MessagePack or JSON

    Returns:
        List of parsed message dicts
    """
    if use_messagepack:
        if not isinstance(data, bytes):
            return []
        return unpack_messages(data)
    else:
        if not isinstance(data, str):
            return []
        msgs = []
        for msg_str in data.split(SIGNALR_RECORD_SEPARATOR):
            if msg_str:
                try:
                    msgs.append(json.loads(msg_str))
                except json.JSONDecodeError:
                    pass
        return msgs


async def send_ping(websocket: WebSocket, use_messagepack: bool) -> None:
    """Send a SignalR ping message."""
    if use_messagepack:
        await websocket.send_bytes(pack_ping())
    else:
        await websocket.send_text(json.dumps({"type": 6}) + SIGNALR_RECORD_SEPARATOR)


async def send_invocation(
    websocket: WebSocket,
    use_messagepack: bool,
    target: str,
    arguments: list,
) -> None:
    """Send a SignalR invocation to a client."""
    serialized_args = [serialize_argument(arg) for arg in arguments]

    if use_messagepack:
        await websocket.send_bytes(pack_invocation(target, serialized_args))
    else:
        msg = {
            "type": 1,
            "target": target,
            "arguments": serialized_args,
        }
        await websocket.send_text(json.dumps(msg) + SIGNALR_RECORD_SEPARATOR)


async def send_completion(
    websocket: WebSocket,
    use_messagepack: bool,
    invocation_id: str | None,
    result: Any,
) -> None:
    """Send a SignalR completion message with result."""
    from app.protocol.serialization import pack_completion

    if use_messagepack:
        await websocket.send_bytes(pack_completion(invocation_id, result))
    else:
        completion_msg = {
            "type": 3,  # Completion
            "invocationId": invocation_id,
            "result": serialize_argument(result),
        }
        await websocket.send_text(json.dumps(completion_msg) + SIGNALR_RECORD_SEPARATOR)


async def _handle(websocket: WebSocket, use_messagepack: bool, message_handler, parsed: dict) -> None:
    """Run one call of the client and tell it when that is done.

    A handler that sends an answer of its own returns True.
    """
    invocation_id = parsed.get("invocationId")
    error = None
    try:
        if await message_handler(parsed):
            return
    except HubError as e:
        error = f"HubException: {e}"  # the client drops what is before the colon
    except Exception:
        logger.exception("hub method %s failed", parsed.get("target"))
        error = "An error occurred on the server"
    if not invocation_id:
        return
    if use_messagepack:
        await websocket.send_bytes(pack_void_completion(invocation_id, error))
    else:
        message = {"type": 3, "invocationId": invocation_id} | ({"error": error} if error else {})
        await websocket.send_text(json.dumps(message) + SIGNALR_RECORD_SEPARATOR)


async def _keep_alive(websocket: WebSocket, use_messagepack: bool) -> None:
    while True:
        await asyncio.sleep(PING_INTERVAL)
        try:
            await send_ping(websocket, use_messagepack)
        except Exception:
            return  # closed; the message loop notices it by itself


async def run_message_loop(
    websocket: WebSocket,
    use_messagepack: bool,
    message_handler,
    timeout: float = 30.0,
    on_ping=None,
) -> None:
    """Handle messages until the client leaves, and keep the connection alive."""
    pings = asyncio.create_task(_keep_alive(websocket, use_messagepack))
    try:
        await _receive_messages(websocket, use_messagepack, message_handler, timeout, on_ping)
    finally:
        pings.cancel()


async def _receive_messages(
    websocket: WebSocket,
    use_messagepack: bool,
    message_handler,
    timeout: float = 30.0,
    on_ping=None,
) -> None:
    """Run the main SignalR message loop.

    Args:
        websocket: The WebSocket connection
        use_messagepack: Whether to use MessagePack protocol
        message_handler: Async function(parsed_message) to handle invocations
        timeout: Seconds to wait before sending keepalive ping
        on_ping: Optional async function() called on each ping (for TTL refresh etc)
    """
    while True:
        try:
            message = await asyncio.wait_for(websocket.receive(), timeout=timeout)

            # Clean exit on disconnect (avoids calling receive() again -> 1012)
            if message.get("type") == "websocket.disconnect":
                break

            # Extract data based on protocol
            if use_messagepack:
                if "bytes" not in message:
                    continue
                data = message["bytes"]
            else:
                if "text" not in message:
                    continue
                data = message["text"]

            # Parse messages
            msgs = parse_messages(data, use_messagepack)

            for parsed in msgs:
                msg_type = parsed.get("type")

                if msg_type == 6:  # Ping
                    if on_ping:
                        await on_ping()
                    await send_ping(websocket, use_messagepack)

                elif msg_type == 1:  # Invocation
                    await _handle(websocket, use_messagepack, message_handler, parsed)

        except asyncio.TimeoutError:
            # Send keepalive ping
            if on_ping:
                await on_ping()
            try:
                await send_ping(websocket, use_messagepack)
            except Exception:
                break


def get_online_user_count(connections: dict) -> int:
    """Get count of unique online users from a connections dict."""
    user_ids = {conn.user_id for conn in connections.values() if conn.user_id}
    return len(user_ids)
