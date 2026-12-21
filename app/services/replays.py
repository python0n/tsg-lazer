"""Plays recorded from the frames the client streams while playing.

Lazer does not send a replay file with a score: the frames go to the spectator
hub during the play. They are kept in memory until the score arrives.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from dataclasses import field
from typing import Any

from app.protocol.models import FrameDataBundle
from app.protocol.models import SpectatorState

logger = logging.getLogger(__name__)

# results that every hit object gets exactly one of
MAIN_RESULTS = ("miss", "meh", "ok", "good", "great", "perfect")

MAX_FRAMES = 600_000  # over two hours of play
MAX_PACKETS = 60_000
KEEP_FINISHED = 300.0  # seconds a play waits for its score
KEEP_SILENT = 3600.0  # a pause sends no frames


@dataclass
class Recording:
    user_id: int
    token: int
    beatmap_id: int | None
    ruleset_id: int | None
    mods: list[str]
    started: float = field(default_factory=time.monotonic)
    updated: float = field(default_factory=time.monotonic)
    frames: list[list[float | None]] = field(default_factory=list)
    packets: list[dict[str, Any]] = field(default_factory=list)
    finished: bool = False
    too_long: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def is_complete(self, statistics: dict[str, int]) -> bool:
        """Whether the last packet already has every hit of the score."""
        if not self.packets:
            return False
        last = self.packets[-1]["statistics"]
        return all(last.get(name, 0) == (statistics.get(name) or 0) for name in MAIN_RESULTS)


_recordings: dict[tuple[int, int], Recording] = {}


def _drop_old() -> None:
    now = time.monotonic()
    for key, recording in list(_recordings.items()):
        limit = KEEP_FINISHED if recording.finished else KEEP_SILENT
        if now - recording.updated > limit:
            del _recordings[key]


def begin(user_id: int, token: int | None, state: SpectatorState) -> None:
    if token is None:
        return  # nothing will be submitted for this play
    _drop_old()
    existing = _recordings.get((user_id, token))
    if existing is not None:
        # the client says "begin" again after a lost connection
        existing.finished = False
        existing.updated = time.monotonic()
        return
    # one play at a time: an unfinished one was left without saying so
    for key, other in list(_recordings.items()):
        if key[0] == user_id and not other.finished:
            del _recordings[key]
    _recordings[user_id, token] = Recording(
        user_id=user_id, token=token, beatmap_id=state.beatmap_id, ruleset_id=state.ruleset_id,
        mods=[mod.acronym for mod in state.mods],
    )


def add(user_id: int, token: int | None, bundle: FrameDataBundle) -> None:
    recording = _recordings.get((user_id, token)) if token is not None else None
    if recording is None or recording.finished:
        return
    if len(recording.frames) > MAX_FRAMES or len(recording.packets) > MAX_PACKETS:
        recording.too_long = True
        return
    recording.frames.extend(
        [frame.time, frame.mouse_x, frame.mouse_y, int(frame.button_state)]
        for frame in bundle.frames
    )
    time_of_packet = (
        bundle.frames[-1].time if bundle.frames
        else recording.packets[-1]["time"] if recording.packets else 0.0
    )
    recording.packets.append(
        {
            "time": time_of_packet,
            "combo": bundle.header.combo,
            "statistics": dict(bundle.header.statistics),
        },
    )
    recording.updated = time.monotonic()
    recording.changed.set()


def finish(user_id: int, token: int | None) -> None:
    recording = _recordings.get((user_id, token)) if token is not None else None
    if recording is not None:
        recording.finished = True
        recording.updated = time.monotonic()
        recording.changed.set()


def discard(user_id: int, token: int) -> None:
    _recordings.pop((user_id, token), None)


async def wait_for(
    user_id: int, token: int, statistics: dict[str, int], timeout: float = 5.0,
) -> Recording | None:
    """The recording of a play whose score has just arrived.

    The client submits the score before the last frames and before it says the
    play is over, so the end of the recording may still be on its way.
    """
    deadline = time.monotonic() + timeout
    while True:
        recording = _recordings.get((user_id, token))
        if recording is not None and recording.is_complete(statistics):
            return recording
        left = deadline - time.monotonic()
        if left <= 0:
            return recording
        if recording is None:
            await asyncio.sleep(min(left, 0.1))
            continue
        recording.changed.clear()
        try:
            await asyncio.wait_for(recording.changed.wait(), left)
        except TimeoutError:
            pass
