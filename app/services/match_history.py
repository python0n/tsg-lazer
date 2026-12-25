"""What happens in multiplayer rooms goes to bancho, for the list of matches on the website.

Entries of a room wait in a queue and are written one after another, so nobody in the room
waits for the database, and a restart of bancho loses nothing.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.services import bancho_data
from app.services.bancho import BanchoUnavailable

logger = logging.getLogger(__name__)

PAUSES = (1, 2, 5, 10, 20, 30, 30)  # seconds between attempts, bancho may be restarting
_running: set[asyncio.Task] = set()


async def _write(path: str, **payload: Any) -> dict:
    for pause in (*PAUSES, None):
        try:
            return await bancho_data.write(path, **payload)
        except BanchoUnavailable:
            if pause is None:
                raise
            await asyncio.sleep(pause)
    raise BanchoUnavailable


class History:
    def __init__(self, user_id: int, name: str) -> None:
        self.match_id: int | None = None
        self._game_id: int | None = None
        self._waiting: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self.put("open", user_id=user_id, name=name)
        self._task = asyncio.create_task(self._work())
        _running.add(self._task)
        self._task.add_done_callback(_running.discard)

    def put(self, kind: str, **payload: Any) -> None:
        """open, name, event, game, game_end, close"""
        self._waiting.put_nowait((kind, payload))

    async def _work(self) -> None:
        kind = "open"
        try:
            while kind != "close":
                kind, payload = await self._waiting.get()
                if kind == "open":
                    self.match_id = (await _write("match_open", **payload))["match_id"]
                elif kind == "game":
                    answer = await _write("match_game", match_id=self.match_id, **payload)
                    self._game_id = answer["game_id"]
                elif kind == "game_end":
                    await _write("match_game_end", game_id=self._game_id, **payload)
                else:
                    await _write(f"match_{kind}", match_id=self.match_id, **payload)
        except Exception as e:  # noqa: BLE001 (a room works also without its history)
            self.match_id = None
            logger.error("history of a match stopped at %s: %r", kind, e)


async def close_old() -> None:
    """Rooms from before a restart are gone."""
    try:
        await _write("match_close")
    except Exception as e:  # noqa: BLE001
        logger.error("old matches not closed: %r", e)
