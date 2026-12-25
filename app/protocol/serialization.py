"""Serialization utilities for SignalR protocol with MessagePack.

This module provides helpers for serializing protocol models to/from
MessagePack format compatible with the osu! client.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from typing import Protocol
from typing import TypeVar

import msgpack


class MessagePackSerializable(Protocol):
    """Protocol for objects that can be serialized to MessagePack arrays."""

    def to_msgpack(self) -> list: ...


T = TypeVar("T")

logger = logging.getLogger(__name__)


def serialize_argument(arg: Any) -> Any:
    """Recursively serialize an argument for SignalR.

    If the argument has a to_msgpack() method, call it.
    Otherwise, return the argument as-is.
    """
    if arg is None or isinstance(arg, ModSettings):
        return arg

    if hasattr(arg, "to_msgpack"):
        return arg.to_msgpack()

    if isinstance(arg, list):
        return [serialize_argument(item) for item in arg]

    if isinstance(arg, dict):
        return {k: serialize_argument(v) for k, v in arg.items()}

    return arg


def serialize_arguments(arguments: list[Any]) -> list[Any]:
    """Serialize a list of arguments for SignalR invocation."""
    return [serialize_argument(arg) for arg in arguments]


class ModSettings(dict):
    """Changed settings of a mod, in the format the client has for them (see `_unpack`)."""


def _pack(message: Any) -> bytes:
    packer = msgpack.Packer(autoreset=False)

    def write(value: Any) -> None:
        if isinstance(value, ModSettings):
            packer.pack_array_header(len(value))
            for key, setting in value.items():
                packer.pack(key)
                packer.pack(setting)
        elif isinstance(value, dict):
            packer.pack_map_header(len(value))
            for key, item in value.items():
                write(key)
                write(item)
        elif isinstance(value, (list, tuple)):
            packer.pack_array_header(len(value))
            for item in value:
                write(item)
        else:
            packer.pack(value)

    write(message)
    return packer.bytes()


def pack_invocation(target: str, arguments: list[Any]) -> bytes:
    """Pack a SignalR invocation message.

    Args:
        target: The method name to invoke
        arguments: The arguments to pass (will be serialized)

    Returns:
        Length-prefixed MessagePack bytes
    """
    serialized_args = serialize_arguments(arguments)
    # SignalR invocation format: [type=1, headers={}, invocationId=null, target, arguments]
    message = [1, {}, None, target, serialized_args]
    packed = _pack(message)
    return _write_varint(len(packed)) + packed


def pack_completion(invocation_id: str | None, result: Any) -> bytes:
    """Pack a SignalR completion message with a result.

    Args:
        invocation_id: The invocation ID to respond to
        result: The result value (will be serialized)

    Returns:
        Length-prefixed MessagePack bytes
    """
    serialized_result = serialize_argument(result)
    # SignalR completion format: [type=3, headers={}, invocationId, resultKind=3, result]
    # resultKind: 1=error, 2=void, 3=non-void (has result)
    message = [3, {}, invocation_id, 3, serialized_result]
    packed = _pack(message)
    return _write_varint(len(packed)) + packed


def pack_void_completion(invocation_id: str, error: str | None = None) -> bytes:
    """Tell the client that a call without a result is done (or failed)."""
    message = [3, {}, invocation_id, 1, error] if error else [3, {}, invocation_id, 2]
    packed = _pack(message)
    return _write_varint(len(packed)) + packed


def pack_ping() -> bytes:
    """Pack a SignalR ping message."""
    packed = msgpack.packb([6])
    return _write_varint(len(packed)) + packed


_ACRONYM = re.compile(r"[0-9A-Z]{2,3}\Z")


def _is_array(byte: int) -> bool:
    return 0x90 <= byte <= 0x9F or byte in (0xDC, 0xDD)


def _is_map(byte: int) -> bool:
    return 0x80 <= byte <= 0x8F or byte in (0xDE, 0xDF)


def _unpack(data: bytes) -> Any:
    """One message, also when it has a mod with changed settings.

    The client writes such settings as an array of N items followed by N keys
    and N values, which is not valid MessagePack (ModSettingsDictionaryFormatter).
    """
    try:
        return msgpack.unpackb(data, raw=False, strict_map_key=False)
    except ValueError:  # what is left over after such an array
        pass

    unpacker = msgpack.Unpacker(raw=False, strict_map_key=False)
    unpacker.feed(data)

    def pairs(count: int) -> dict:
        result = {}
        for _ in range(count):
            key = read()
            result[key] = read()
        return result

    def read() -> Any:
        byte = data[unpacker.tell()]
        if _is_map(byte):
            return pairs(unpacker.read_map_header())
        if not _is_array(byte):
            return unpacker.unpack()
        items: list = []
        count = unpacker.read_array_header()
        for i in range(count):
            is_settings = (
                count == 2 and i == 1 and isinstance(items[0], str)
                and _ACRONYM.match(items[0]) and _is_array(data[unpacker.tell()])
            )
            items.append(pairs(unpacker.read_array_header()) if is_settings else read())
        return items

    return read()


def unpack_messages(data: bytes) -> list[dict[str, Any]]:
    """Unpack SignalR MessagePack protocol messages.

    Args:
        data: Raw bytes from WebSocket

    Returns:
        List of parsed message dicts
    """
    messages = []
    offset = 0

    while offset < len(data):
        try:
            # Read length prefix
            msg_len, varint_size = _read_varint(data, offset)
            offset += varint_size

            if offset + msg_len > len(data):
                break

            # Unpack the message
            msg_data = data[offset:offset + msg_len]
            offset += msg_len

            unpacked = _unpack(msg_data)
            if isinstance(unpacked, list) and len(unpacked) > 0:
                msg_type = unpacked[0]
                msg: dict[str, Any] = {"type": msg_type}

                if msg_type == 1 and len(unpacked) >= 5:  # Invocation
                    msg["headers"] = unpacked[1] if len(unpacked) > 1 else {}
                    msg["invocationId"] = unpacked[2] if len(unpacked) > 2 else None
                    msg["target"] = unpacked[3] if len(unpacked) > 3 else ""
                    msg["arguments"] = unpacked[4] if len(unpacked) > 4 else []

                messages.append(msg)

        except Exception:
            # nothing after it in this packet can be trusted
            logger.exception("message of %d bytes could not be read", len(data))
            break

    return messages


def _read_varint(data: bytes, offset: int = 0) -> tuple[int, int]:
    """Read a variable-length integer from bytes."""
    result = 0
    shift = 0
    bytes_read = 0

    while True:
        if offset + bytes_read >= len(data):
            raise ValueError("Incomplete varint")
        byte = data[offset + bytes_read]
        bytes_read += 1
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            break
        shift += 7

    return result, bytes_read


def _write_varint(value: int) -> bytes:
    """Write an integer as a variable-length integer."""
    result = bytearray()

    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            byte |= 0x80
        result.append(byte)
        if not value:
            break

    return bytes(result)
