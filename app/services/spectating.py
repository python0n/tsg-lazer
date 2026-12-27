"""Watching plays live between lazer and stable.

Lazer players watch each other over the spectator hub alone. bancho takes part when one of
the two is in stable: it passes frames of its player as events (`on_event`) and takes frames
of ours when somebody there watches.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from typing import Any

from app.protocol.enums import ReplayButtonState
from app.protocol.enums import SpectatedUserState
from app.protocol.models import APIMod
from app.protocol.models import FrameDataBundle
from app.protocol.models import FrameHeader
from app.protocol.models import LegacyReplayFrame
from app.protocol.models import SpectatorState
from app.services import bancho_data
from app.usecases.performance import mods_to_bitmask
from app.usecases.performance import statistics_to_counts

logger = logging.getLogger(__name__)

Send = Callable[[int, str, list], Awaitable[None]]

# what a spectator in stable can see; the cheats leave ordinary cursor movement and keys behind
STABLE_MODS = {
    "NF", "EZ", "TD", "HD", "HR", "SD", "DT", "RX", "HT", "NC", "FL", "SO", "AP", "PF",
    "FI", "MR", "1K", "2K", "3K", "4K", "5K", "6K", "7K", "8K", "9K",
}
INVISIBLE_MODS = {"CL", "AA", "RXC", "HDR", "FLR", "ARC", "SSC", "ADC", "CAS", "CGD"}

_FINISHED = {
    "Completion": SpectatedUserState.PASSED, "Fail": SpectatedUserState.FAILED,
    "SongSelect": SpectatedUserState.QUIT,
}


# --- a player of stable watched from lazer --------------------------------


@dataclass
class _StablePlay:
    state: SpectatorState
    last_time: int = -(2**31)
    watchers: set[int] = field(default_factory=set)  # who knows about this play


_stable_plays: dict[int, _StablePlay] = {}


def _state(play: dict, state: SpectatedUserState) -> SpectatorState:
    return SpectatorState(
        beatmap_id=play["map_id"], ruleset_id=play["mode"],
        mods=APIMod.from_list(bancho_data.mods(play["mods"])), state=state,
    )


def _bundle(play: dict) -> FrameDataBundle:
    score = play["score"]
    statistics, _ = bancho_data.hits(score, play["mode"])
    return FrameDataBundle(
        header=FrameHeader(
            total_score=score["total"], accuracy=1.0, combo=score["combo"],
            max_combo=score["max_combo"], statistics=statistics,
            mods=APIMod.from_list(bancho_data.mods(play["mods"])),
            # with no statistics of the score processor the client knows it is from stable
            stable_score=score["total"],
        ),
        frames=[
            LegacyReplayFrame(time, x, y, ReplayButtonState(buttons & 31))
            for time, x, y, buttons in play["frames"]
        ],
    )


async def on_event(event: dict, send: Send) -> None:
    """Frames of a player of stable, for those who watch from lazer."""
    play, watchers = event["play"], set(event["watchers"])
    host = play["host"]
    if play["map_id"] <= 0:
        return  # a map that is not on any server
    playing = _state(play, SpectatedUserState.PLAYING)
    current = _stable_plays.get(host)
    times = [frame[0] for frame in play["frames"]]

    if (
        current is None or current.state != playing
        # the same map from the beginning; a few frames may come twice when somebody joins
        or (times and times[0] < current.last_time - 1000)
    ):
        if play["action"] in _FINISHED and current is None:
            return
        current = _stable_plays[host] = _StablePlay(playing)
    for user_id in watchers - current.watchers:
        await send(user_id, "UserBeganPlaying", [host, playing.to_msgpack()])
        current.watchers.add(user_id)

    if times:
        current.last_time = max(current.last_time, times[-1])
        bundle = _bundle(play).to_msgpack()
        for user_id in watchers:
            await send(user_id, "UserSentFrames", [host, bundle])

    if (finished := _FINISHED.get(play["action"])) is not None:
        await _finish(host, finished, send)


async def _finish(host: int, state: SpectatedUserState, send: Send) -> None:
    current = _stable_plays.pop(host, None)
    if current is None:
        return
    current.state.state = state
    for user_id in current.watchers:
        await send(user_id, "UserFinishedPlaying", [host, current.state.to_msgpack()])


async def left(hosts: set[int], send: Send) -> None:
    """These players of stable are not online any more."""
    for host in hosts & _stable_plays.keys():
        await _finish(host, SpectatedUserState.QUIT, send)


def stopped_watching(user_id: int, host: int) -> None:
    if (current := _stable_plays.get(host)) is not None:
        current.watchers.discard(user_id)


# --- a lazer player watched from stable -----------------------------------

_stable_watchers: dict[int, dict[int, str]] = {}  # host -> {id: name}
_playing: dict[int, SpectatorState] = {}
_md5s: dict[int, str] = {}
_outbox: asyncio.Queue[dict] = asyncio.Queue(maxsize=2000)


def unsupported(state: SpectatorState) -> str:
    """Mods which stable has no way to show, empty when it can show the play."""
    found = []
    for mod in state.mods:
        if mod.acronym in INVISIBLE_MODS:
            continue
        speed = (mod.settings or {}).get("speed_change")
        if speed is not None:
            found.append(f"{mod.acronym} {float(speed):g}x")
        elif mod.acronym not in STABLE_MODS or mod.settings:
            found.append(mod.acronym)
    if not state.beatmap_id or state.beatmap_id <= 0:
        found.append("a map that is not online")
    return ", ".join(found)[:200]


def mods_of(user_id: int) -> int:
    """Mods of the play going on, for the list of online players."""
    state = _playing.get(user_id)
    return mods_to_bitmask([{"acronym": mod.acronym} for mod in state.mods]) if state else 0


async def set_watchers(host: int, watchers: list[list[Any]], send: Send) -> None:
    now = {user_id: name for user_id, name in watchers}
    before = _stable_watchers.get(host, {})
    if now:
        _stable_watchers[host] = now
    else:
        _stable_watchers.pop(host, None)
    if new := now.keys() - before.keys():
        await send(host, "UserStartedWatching", [[[user_id, now[user_id]] for user_id in new]])
        if host in _playing:
            _pass_on(host, "start")
    for user_id in before.keys() - now.keys():
        await send(host, "UserEndedWatching", [user_id])


def began(user_id: int, state: SpectatorState) -> None:
    _playing[user_id] = state
    _pass_on(user_id, "start")


def sent_frames(user_id: int, bundle: FrameDataBundle) -> None:
    if user_id in _stable_watchers:
        _pass_on(user_id, "play", bundle)


def finished(user_id: int, state: SpectatedUserState) -> None:
    action = {SpectatedUserState.PASSED: "passed", SpectatedUserState.FAILED: "failed"}
    _pass_on(user_id, action.get(state, "quit"))
    _playing.pop(user_id, None)
    _last_header.pop(user_id, None)


_last_header: dict[int, FrameHeader] = {}


def _pass_on(host: int, action: str, bundle: FrameDataBundle | None = None) -> None:
    state = _playing.get(host)
    if state is None or host not in _stable_watchers:
        return
    if bundle is not None:
        _last_header[host] = bundle.header
    header = _last_header.get(host) or FrameHeader()
    counts = statistics_to_counts(state.ruleset_id or 0, header.statistics)
    total = header.total_score if header.stable_score is None else header.stable_score
    try:
        _outbox.put_nowait({
            "host": host, "action": action, "map_id": max(state.beatmap_id or 0, 0),
            "mode": state.ruleset_id or 0, "mods": mods_of(host), "unsupported": unsupported(state),
            "frames": [
                [round(f.time), f.mouse_x or 0.0, f.mouse_y or 0.0, int(f.button_state)]
                for f in bundle.frames
            ] if bundle else [],
            "score": {
                **{name: min(count, 65535) for name, count in counts.items()},
                "total": min(total, 2**31 - 1), "combo": min(header.combo, 65535),
                "max_combo": min(header.max_combo, 65535), "hp": header.hp,
            },
        })
    except asyncio.QueueFull:
        logger.warning("bancho does not keep up with frames for spectators")


async def _md5(map_id: int) -> str:
    if map_id not in _md5s:
        answer = await bancho_data._v1("get_map_info", id=map_id) if map_id else None
        if len(_md5s) > 500:
            _md5s.clear()
        _md5s[map_id] = answer["map"]["md5"] if answer else ""
    return _md5s[map_id]


async def pass_on_frames() -> None:
    """Runs as long as the server does; one after another, so frames stay in order."""
    while True:
        play = await _outbox.get()
        try:
            play["map_md5"] = await _md5(play["map_id"])
            if not play["map_md5"]:
                play["unsupported"] = play["unsupported"] or "a map that is not online"
            await bancho_data._lazer("spectated_play", **play)
        except Exception as e:  # noqa: BLE001 (these frames are gone, the next ones may get through)
            logger.warning("frames for stable: %r", e)
