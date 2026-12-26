"""Duels in progress: who waits, whose move it is, and results of maps from ordinary scores.

A game asks for the state with the revision it knows and the answer waits until something
changes, so nothing has to be pushed. Moves of the program player and of a player who ran
out of time are made here; the program only plays its maps.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.services import bancho_data
from app.services import maps
from app.services.replays import MAIN_RESULTS
from app.services.tilt import robot
from app.services.tilt.rules import BASIC
from app.services.tilt.rules import BOSS
from app.services.tilt.rules import CARDS
from app.services.tilt.rules import CHALLENGER
from app.services.tilt.rules import STORY_LIMITS
from app.services.tilt.rules import WINS_FOR_LEVEL
from app.services.tilt.rules import NotAllowed
from app.services.tilt.rules import Table
from app.services.tilt.rules import cards_of
from app.services.tilt.rules import ghosts_to_choose
from app.services.tilt.rules import new_duel
from app.services.tilt.rules import stars_for

logger = logging.getLogger(__name__)

SECONDS = {"announce": 30, "accept": 30, "offer": 30, "pick": 60}
TO_START = 100  # to download the map and look at it, on top of its length
SLOW_MOVES = 3  # in a row, and the duel is lost
KEEP_FINISHED = 600.0
PROGRAM_COMES = 25.0  # when nobody else does
STOPPED_WAITING = 40.0  # without a request the player is not in the queue any more
PROGRAM_IS_THERE = 45.0
LONGEST_ANSWER = 25.0
EMOTES = ("poke", "laugh", "cry", "rage", "clap")


@dataclass
class Live:
    id: int
    duel: dict[str, Any]
    levels: list[float]
    story: dict[str, Any] | None  # of the challenger, against the program
    started: float = field(default_factory=time.time)
    deadline: float = 0.0
    move_at: float | None = None  # when the program makes its move
    slow: list[int] = field(default_factory=lambda: [0, 0])
    sets: list[int] = field(default_factory=list)
    maps: list[dict[str, Any]] = field(default_factory=list)
    emotes: list[dict[str, Any] | None] = field(default_factory=lambda: [None, None])
    saved_id: int | None = None
    ended: float | None = None
    grade: float | None = None  # of the map the program is playing
    revision: int = 1
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def table(self) -> Table:
        return Table(self.duel, _rng)

    def seat_of(self, user_id: int) -> int | None:
        return next((i for i, p in enumerate(self.duel["players"]) if p["id"] == user_id), None)

    def touch(self) -> None:
        self.revision = _next_revision()
        self.changed.set()
        self.changed = asyncio.Event()


_rng = random.SystemRandom()
_duels: dict[int, Live] = {}
_of_user: dict[int, int] = {}
_waiting: dict[int, dict[str, Any]] = {}
_waiting_changed = asyncio.Event()
_program_seen = 0.0
_program: dict[str, Any] = {"levels": [1.0], "maps": []}
_numbers = {"duel": int(time.time()), "revision": int(time.time() * 1000)}


def _next_revision() -> int:
    _numbers["revision"] += 1
    return _numbers["revision"]


def _wake_waiting() -> None:
    global _waiting_changed
    _waiting_changed.set()
    _waiting_changed = asyncio.Event()


def duel_of(user_id: int) -> Live | None:
    return _duels.get(_of_user.get(user_id, 0))


def _busy(user_id: int) -> bool:
    live = duel_of(user_id)
    return live is not None and live.duel["phase"] != "over"


# --- the program ------------------------------------------------------------


def program_id() -> int:
    return get_settings().duel_program_id


def program_is_here(level: float, maps: list[int], levels: Sequence[float] = ()) -> None:
    """The program says from time to time that it can play, and what it can play."""
    global _program_seen
    _program_seen = time.monotonic()
    _program.update(levels=list(levels) or [level], maps=maps)


def _program_level(player: float) -> float:
    """The closest to the player it can be, so that nobody sits down with a much better or a much worse one."""
    return min(_program["levels"], key=lambda level: abs(level - player))


def program_grade(missed: float) -> None:
    """How the program did for itself, as the part of notes a person would have missed.

    It misses more on hard maps than people do, so plain numbers would make every duel the same.
    """
    live = duel_of(program_id())
    if live is not None and live.duel["phase"] == "play" and live.duel["turn"] == BOSS:
        live.grade = missed


def program_state() -> str:
    if not program_id() or time.monotonic() - _program_seen > PROGRAM_IS_THERE:
        return "away"
    return "busy" if _busy(program_id()) else "free"


# --- starting -----------------------------------------------------------------


def _story_level(story: dict[str, Any]) -> int:
    return min(len(STORY_LIMITS) - 1, story["wins"] // WINS_FOR_LEVEL)


async def join(user_id: int, name: str, *, program: bool) -> None:
    """Waits for another player, or starts with the program at once."""
    if _busy(user_id):
        return
    if program:
        if program_state() != "free":
            raise NotAllowed("program_busy" if program_state() == "busy" else "program_away")
        _waiting.pop(user_id, None)
        await _start_story(user_id, name)
        return
    _waiting[user_id] = {"name": name, "since": time.monotonic(), "seen": time.monotonic()}
    others = [other for other in _waiting if other != user_id]
    if others:
        other = min(others, key=lambda i: _waiting[i]["since"])
        pair = [(user_id, name), (other, _waiting[other]["name"])]
        _waiting.pop(user_id)
        _waiting.pop(other)
        _rng.shuffle(pair)
        await _start_pair(pair)
    _wake_waiting()


async def _start_story(user_id: int, name: str) -> None:
    # taken before the first wait, so two players cannot both get the program
    live = _new(
        [{"id": user_id, "name": name}, {"id": program_id(), "name": "tsgsama", "program": True}], [0.0, 0.0], None,
    )
    try:
        player = await bancho_data.write("duel_player", user_id=user_id)
    except BaseException:
        _forget(live)
        raise
    story = player["story"]
    level = _story_level(story)
    live.levels = [player["level"], _program_level(player["level"])]
    live.story = {**story, "level": level}
    challenger, boss = live.duel["players"]
    challenger["known"] = cards_of(story["ghosts"])
    challenger["limit"] += 2 * story["ghosts"].get("sleep", 0)
    boss["limit"] = STORY_LIMITS[level]
    if level == 0:
        boss["known"] = dict.fromkeys(BASIC, 1)
    _begin(live)


async def _start_pair(pair: list[tuple[int, str]]) -> None:
    live = _new([{"id": user_id, "name": name} for user_id, name in pair], [0.0, 0.0], None)
    try:
        players = await asyncio.gather(*(bancho_data.write("duel_player", user_id=user_id) for user_id, _ in pair))
    except BaseException:
        _forget(live)
        raise
    live.levels = [player["level"] for player in players]
    _begin(live)


def _new(players: list[dict[str, Any]], levels: list[float], story: dict[str, Any] | None) -> Live:
    _numbers["duel"] += 1
    live = Live(_numbers["duel"], new_duel(players), levels, story)
    _duels[live.id] = live
    for player in players:
        _of_user[player["id"]] = live.id
    return live


def _forget(live: Live) -> None:
    _duels.pop(live.id, None)
    for player in live.duel["players"]:
        if _of_user.get(player["id"]) == live.id:
            del _of_user[player["id"]]


def _begin(live: Live) -> None:
    live.table.next_round()
    _set_clock(live, extra=8)  # the introduction
    live.touch()


# --- the clock ------------------------------------------------------------------


def _set_clock(live: Live, *, extra: float = 0.0) -> None:
    duel, now = live.duel, time.time()
    live.move_at = None
    if duel["phase"] in SECONDS:
        live.deadline = now + SECONDS[duel["phase"]] + extra
        if duel["players"][duel["turn"]].get("program"):
            live.move_at = now + extra + _rng.uniform(2.5, 6.0)
    elif duel["phase"] == "play":
        beatmap = (duel["playing"] or {}).get("beatmap")
        live.deadline = now + TO_START + (beatmap["total_length"] if beatmap else 75) + extra


async def _after_move(live: Live, *, extra: float = 0.0) -> None:
    """Everything which has to follow a move, with the lock of the duel taken."""
    duel = live.duel
    while duel["phase"] == "play" and "beatmap" not in duel["playing"]:
        playing = duel["playing"]
        row = None
        try:
            stars = stars_for(playing["power"], live.levels[playing["seat"]])
            by_program = duel["players"][playing["seat"]].get("program")
            only = {"only_maps": _program["maps"]} if by_program else {}
            for _ in range(3):
                row = (await bancho_data.write("duel_map", stars=stars, without_sets=live.sets[-200:], **only))["map"]
                if row is None or await maps.can_be_downloaded(row["set_id"]):
                    break
                live.sets.append(row["set_id"])  # taken down, so nobody could play it
        except bancho_data.BanchoUnavailable:
            logger.error("no map for duel %s, bancho is not there", live.id)
        if row is None:
            # it is nobody's fault, so the map counts as a decent play
            live.table.played(playing["seat"], misses=1, missed=0.02, passed=True)
            continue
        live.sets.append(row["set_id"])
        playing["beatmap"] = row
    _set_clock(live, extra=extra)
    if duel["phase"] == "over" and live.ended is None:
        live.ended = time.time()
        await _save(live)
    live.touch()


async def _save(live: Live) -> None:
    duel, players = live.duel, live.duel["players"]
    offered: list[str] = []
    if live.story is not None and duel["winner"] == CHALLENGER:
        offered = ghosts_to_choose(live.story["ghosts"], _rng)
        live.story["offered"] = offered
    try:
        saved = await bancho_data.write(
            "duel_save",
            challenger_id=players[CHALLENGER]["id"], boss_id=players[BOSS]["id"],
            winner_id=players[duel["winner"]]["id"], reason=duel["reason"], total=duel["total"],
            rounds=duel["round"], story_level=live.story["level"] if live.story is not None else None,
            offered=offered, started_at=datetime.fromtimestamp(live.started, UTC).isoformat(),
            ended_at=datetime.now(UTC).isoformat(), log=duel["log"], maps=live.maps,
        )
        live.saved_id = saved["id"]
    except bancho_data.BanchoUnavailable:
        logger.error("duel %s is not saved, bancho is not there", live.id)


# --- moves of players -------------------------------------------------------------


async def move(user_id: int, action: str, *, index: int = 0, target: int | None = None, name: str = "") -> None:
    live = duel_of(user_id)
    if live is None:
        raise NotAllowed("no_duel")
    seat = live.seat_of(user_id)
    async with live.lock:
        if live.duel["phase"] == "over":
            raise NotAllowed("not_now")
        table = live.table
        if action == "give_up":
            # nothing was hit, so the game sent no score
            playing = live.duel["playing"]
            if live.duel["phase"] != "play" or playing["seat"] != seat:
                raise NotAllowed("not_now")
            live.slow[seat] = 0
            await _finish_map(live, misses=0, missed=1.0, passed=False, score_id=None)
            return
        if action == "announce":
            table.announce(seat, name)
        elif action in ("accept", "change_rule"):
            table.accept(seat, change=action == "change_rule")
        elif action == "change_maps":
            table.change_maps(seat)
        elif action == "lock_in":
            table.lock_in(seat)
        elif action == "card":
            table.use_card(seat, index, target)
        elif action == "pick":
            table.pick(seat, index)
        elif action == "leave":
            table.finish(1 - seat, "left")
        else:
            raise NotAllowed("not_now")
        live.slow[seat] = 0
        await _after_move(live)


def leave_queue(user_id: int) -> None:
    if _waiting.pop(user_id, None):
        _wake_waiting()


def close(user_id: int) -> None:
    """The player has seen the end and goes back."""
    live = duel_of(user_id)
    if live is not None and live.duel["phase"] == "over":
        del _of_user[user_id]


def emote(user_id: int, name: str) -> None:
    live = duel_of(user_id)
    if live is None or name not in EMOTES:
        raise NotAllowed("not_now")
    live.emotes[live.seat_of(user_id)] = {"name": name, "number": _next_revision()}
    live.touch()


async def score_saved(
    user_id: int, beatmap_id: int, mods: list[str], statistics: dict[str, int], maximum: dict[str, int],
    passed: bool, score_id: int | None, *, accuracy: float | None = None, max_combo: int | None = None,
) -> None:
    """A play from the game; when it is the map of the duel, the duel goes on."""
    live = duel_of(user_id)
    if live is None:
        return
    seat = live.seat_of(user_id)
    async with live.lock:
        playing = live.duel["playing"]
        if (
            live.duel["phase"] != "play" or playing["seat"] != seat or "beatmap" not in playing
            or playing["beatmap"]["id"] != beatmap_id or set(mods) - {"CL", "TD"} != set(playing["mods"])
        ):
            return
        judged = sum(statistics.get(result) or 0 for result in MAIN_RESULTS)
        notes = max(1, judged, sum(maximum.get(result) or 0 for result in MAIN_RESULTS))
        misses = (statistics.get("miss") or 0) + notes - judged
        await _finish_map(
            live, misses=misses, missed=misses / notes, passed=passed, score_id=score_id, accuracy=accuracy,
            max_combo=max_combo,
        )
        live.slow[seat] = 0


async def _finish_map(
    live: Live, *, misses: int, missed: float, passed: bool, score_id: int | None, accuracy: float | None = None,
    max_combo: int | None = None,
) -> None:
    playing, players = live.duel["playing"], live.duel["players"]
    seat, hit = playing["seat"], playing["seat"]
    round_ = live.duel["round"]
    grade, live.grade = live.grade, None
    counted = missed if grade is None else min(missed, grade)
    gained = live.table.played(seat, misses=misses, missed=counted, passed=passed)
    hit = next(e for e in reversed(live.duel["log"]) if e["event"] == "played")["hit"]
    live.maps.append({
        "user_id": players[seat]["id"], "hit_user_id": players[hit]["id"], "map_id": playing["beatmap"]["id"],
        "score_id": score_id, "round": round_, "power": playing["power"], "mods": "".join(playing["mods"]),
        "misses": misses, "missed": round(missed, 4), "passed": passed, "gained": gained,
        "accuracy": accuracy, "max_combo": max_combo,
    })
    # the result is shown before the next move
    await _after_move(live, extra=6)


# --- what a player sees --------------------------------------------------------------


def _slot(slot: dict[str, Any], seat: int) -> dict[str, Any]:
    open_ = slot["state"] in ("open", "revealed", "gone") or seat in slot["seen"]
    return {
        "state": slot["state"], "by": slot["by"], "power": slot["power"] if open_ else None,
        "hyped": slot["hyped"], "peeked": seat in slot["seen"],
    }


def _player(live: Live, seat: int, viewer: int) -> dict[str, Any]:
    player, table = live.duel["players"][seat], live.table
    seen = {
        name: player[name] for name in ("id", "name", "tilt", "limit", "tokens", "shaky", "mods", "pass_on")
    } | {
        "program": player.get("program", False), "level": live.levels[seat], "calm": sum(player["calm"]),
        "cards_count": len(player["cards"]), "emote": live.emotes[seat],
    }
    if seat == viewer:
        seen["cards"] = [
            {
                "card": card, "level": table.card_level(seat, card), "playable": table.playable(seat, card),
                "needs_map": CARDS[card]["needs"] == "map",
            }
            for card in player["cards"]
        ]
    return seen


def view(live: Live, user_id: int) -> dict[str, Any]:
    duel, seat = live.duel, live.seat_of(user_id)
    playing = duel["playing"]
    if playing is not None and "beatmap" in playing:
        playing = {**playing, "added": live.table.power_of(playing["map"])}
    return {
        "id": live.id,
        "seat": seat,
        "round": duel["round"],
        "phase": duel["phase"],
        "level": live.levels[seat],
        "turn": duel["turn"],
        "seconds": max(0, round(live.deadline - time.time(), 1)) if duel["phase"] != "over" else 0,
        "players": [_player(live, i, seat) for i in (CHALLENGER, BOSS)],
        "table": [_slot(slot, seat) for slot in duel["table"]],
        "on_table": duel.get("on_table", []) if duel["phase"] not in ("announce", "accept", "offer") else [],
        "rules": duel["rules"],
        "offered": duel["offered"] if seat == BOSS else [],
        "change_maps_cost": live.table.change_cost(),
        "change_rule_cost": live.table.change_rule_cost(),
        "extra": duel.get("extra") if duel["turn"] == seat else None,
        "playing": playing if playing is not None and "beatmap" in playing else None,
        "log": duel["log"][-40:],
        "log_count": len(duel["log"]),
        "winner": duel["winner"],
        "reason": duel.get("reason"),
        "total": duel["total"],
        "story": live.story if seat == CHALLENGER else None,
        "saved_id": live.saved_id,
    }


def _state(user_id: int) -> dict[str, Any]:
    live = duel_of(user_id)
    answer: dict[str, Any] = {
        "status": "none", "revision": 0, "program": program_state(), "waiting": len(_waiting), "duel": None,
    }
    if live is not None and live.duel["phase"] != "start":
        answer |= {"status": "duel", "revision": live.revision, "duel": view(live, user_id)}
    elif user_id in _waiting or live is not None:
        answer["status"] = "waiting"
    return answer


async def state(user_id: int, known: int = 0) -> dict[str, Any]:
    """The state for this player; with `known` waits until it is newer than that revision."""
    until = time.monotonic() + LONGEST_ANSWER
    while True:
        if user_id in _waiting:
            _waiting[user_id]["seen"] = time.monotonic()
        answer = _state(user_id)
        left = until - time.monotonic()
        if not known or left <= 0 or answer["status"] == "none" or answer["revision"] > known:
            return answer
        live = duel_of(user_id)
        changed = live.changed if live is not None else _waiting_changed
        try:
            await asyncio.wait_for(changed.wait(), left)
        except TimeoutError:
            pass


# --- all the time -----------------------------------------------------------------------


async def _tick(live: Live) -> None:
    now, duel = time.time(), live.duel
    if duel["phase"] == "over":
        if live.ended is not None and now - live.ended > KEEP_FINISHED:
            _forget(live)
        return
    if duel["phase"] == "start":
        return
    async with live.lock:
        seat = duel["turn"]
        if live.move_at is not None and now >= live.move_at:
            robot.move(live.table, seat)
            await _after_move(live)
        elif now >= live.deadline and duel["phase"] != "over":
            live.slow[seat] += 1
            if live.slow[seat] >= SLOW_MOVES or live.slow[seat] >= 2 and duel["phase"] == "play":
                live.table.finish(1 - seat, "left")
                await _after_move(live)
            elif duel["phase"] == "play":
                await _finish_map(live, misses=0, missed=1.0, passed=False, score_id=None)
            else:
                robot.move(live.table, seat, slow=True)
                await _after_move(live)


async def _send_program() -> None:
    """The one who has waited for too long plays with the program."""
    late = [i for i, w in _waiting.items() if time.monotonic() - w["since"] > PROGRAM_COMES]
    if not late or program_state() != "free":
        return
    try:
        await join(late[0], _waiting[late[0]]["name"], program=True)
    except (NotAllowed, bancho_data.BanchoUnavailable) as e:
        logger.warning("the program did not come: %r", e)
    _wake_waiting()


async def run() -> None:
    while True:
        await asyncio.sleep(0.5)
        gone = [i for i, w in _waiting.items() if time.monotonic() - w["seen"] > STOPPED_WAITING]
        for user_id in gone:
            leave_queue(user_id)
        await _send_program()
        for live in list(_duels.values()):
            try:
                await _tick(live)
            except Exception:
                logger.exception("duel %s", live.id)
                await asyncio.sleep(1)


# --- a restart of the server ---------------------------------------------------------------

_KEPT = ("id", "duel", "levels", "story", "started", "slow", "sets", "maps", "saved_id", "ended")


def _kept_file() -> Path:
    return Path(get_settings().replays_path) / "duels.json"


def save_for_restart() -> int:
    path = _kept_file()
    path.unlink(missing_ok=True)
    kept = [{name: getattr(live, name) for name in _KEPT} for live in _duels.values() if live.duel["phase"] != "start"]
    if kept:
        path.parent.mkdir(parents=True, exist_ok=True)
        unfinished = path.with_suffix(".tmp")
        unfinished.write_text(json.dumps(kept))
        os.replace(unfinished, path)
    return len(kept)


def load_after_restart() -> int:
    path = _kept_file()
    try:
        kept = [Live(**row) for row in json.loads(path.read_text())]
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, TypeError) as e:
        logger.error("duels from before the restart not readable: %r", e)
        return 0
    finally:
        path.unlink(missing_ok=True)
    for live in kept:
        live.revision = _next_revision()
        _set_clock(live, extra=15)
        _duels[live.id] = live
        for player in live.duel["players"]:
            _of_user[player["id"]] = live.id
    return len(kept)
