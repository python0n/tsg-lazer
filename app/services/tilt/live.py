"""Duels in progress: who waits, whose move it is, and results of maps from ordinary scores.

A game asks for the state with the revision it knows and the answer waits until something
changes, so nothing has to be pushed. Moves of the program player and of a player who ran
out of time are made here; the program only plays its maps, and how it did comes out when the
other player is done or when the map would have ended, so nobody waits for it.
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
from app.services.tilt.rules import BOSS
from app.services.tilt.rules import CARDS
from app.services.tilt.rules import CHALLENGER
from app.services.tilt.rules import FAST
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
TOGETHER = 45.0  # so long the one who has the map waits for the other one
SLOW_MOVES = 3  # in a row, and the duel is lost
KEEP_FINISHED = 600.0
PROGRAM_COMES = 25.0  # when nobody else does
STOPPED_WAITING = 40.0  # without a request the player is not in the queue any more
PROGRAM_IS_THERE = 45.0
LONGEST_ANSWER = 25.0
TO_READ = 5  # how both did
TO_REVEAL = 4  # to see what everybody took
REVEALED = ("id", "set_id", "artist", "title", "version", "diff", "total_length")
# when there is nothing that long the program can play, or nothing at all
OTHER_LENGTHS = ((121, 300), (30, 300))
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
    clocks: list[float] = field(default_factory=lambda: [0.0, 0.0])  # deadlines of the maps being played
    ready: list[bool] = field(default_factory=lambda: [False, False])
    together_until: float = 0.0  # and then whoever is ready starts
    went: float | None = None  # when the players started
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
_program: dict[str, Any] = {"levels": [1.0], "maps": [], "rates": False}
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


def program_is_here(level: float, maps: list[int], levels: Sequence[float] = (), *, rates: bool = False) -> None:
    """The program says from time to time that it can play, and what it can play."""
    global _program_seen
    _program_seen = time.monotonic()
    _program.update(levels=list(levels) or [level], maps=maps, rates=rates)


def _program_level(player: float) -> float:
    """The closest to the player it can be, so that nobody sits down with a much better or a much worse one."""
    return min(_program["levels"], key=lambda level: abs(level - player))


async def program_result(beatmap_id: int, result: dict[str, Any], grade: float) -> None:
    """How the program did on a map of the duel, known long before the map would have ended.

    `grade`: the part of notes a person would have missed. It misses more on hard maps than people do,
    so plain numbers would make every duel the same.
    """
    live = duel_of(program_id())
    if live is None:
        raise NotAllowed("no_duel")
    async with live.lock:
        play = _to_compute(live)
        if play is None or play["beatmap"]["id"] != beatmap_id:
            raise NotAllowed("not_now")
        play["held"] = result | {"grade": grade}
        live.touch()


def _to_compute(live: Live) -> dict[str, Any] | None:
    """The first map of the program without a result."""
    if live.duel["phase"] != "play":
        return None
    seat = live.seat_of(program_id())
    return next(
        (p for p in live.duel["plays"] if p["seat"] == seat and p["result"] is None and "held" not in p and "beatmap" in p),
        None,
    )


def program_state() -> str:
    if not program_id() or time.monotonic() - _program_seen > PROGRAM_IS_THERE:
        return "away"
    return "busy" if _busy(program_id()) else "free"


# --- starting -----------------------------------------------------------------


def _story_level(story: dict[str, Any]) -> int:
    return min(len(STORY_LIMITS) - 1, story["wins"] // WINS_FOR_LEVEL)


async def join(user_id: int, name: str, *, program: bool, rates: bool = False) -> None:
    """Waits for another player, or starts with the program at once. `rates`: the game knows mods with a speed."""
    if _busy(user_id):
        return
    close(user_id)
    if program:
        if program_state() != "free":
            raise NotAllowed("program_busy" if program_state() == "busy" else "program_away")
        _waiting.pop(user_id, None)
        await _start_story({"id": user_id, "name": name, "rates": rates})
        return
    _waiting[user_id] = {"name": name, "rates": rates, "since": time.monotonic(), "seen": time.monotonic()}
    others = [other for other in _waiting if other != user_id]
    if others:
        other = min(others, key=lambda i: _waiting[i]["since"])
        pair = [{"id": i, "name": _waiting[i]["name"], "rates": _waiting[i]["rates"]} for i in (user_id, other)]
        _waiting.pop(user_id)
        _waiting.pop(other)
        _rng.shuffle(pair)
        await _start_pair(pair)
    _wake_waiting()


async def _start_story(challenger: dict[str, Any]) -> None:
    # taken before the first wait, so two players cannot both get the program
    live = _new(
        [challenger, {"id": program_id(), "name": "tsgsama", "program": True, "rates": _program["rates"]}],
        [0.0, 0.0], None,
    )
    try:
        player = await bancho_data.write("duel_player", user_id=challenger["id"])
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
    boss["known"] = {}  # she has her rules, the cards are for the player
    await _begin(live)


async def _start_pair(pair: list[dict[str, Any]]) -> None:
    live = _new(pair, [0.0, 0.0], None)
    try:
        players = await asyncio.gather(*(bancho_data.write("duel_player", user_id=player["id"]) for player in pair))
    except BaseException:
        _forget(live)
        raise
    live.levels = [player["level"] for player in players]
    await _begin(live)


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


async def _begin(live: Live) -> None:
    live.table.next_round()
    await _find_maps(live)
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
        live.went = None
        live.together_until = now + extra + TOGETHER
        for seat in (CHALLENGER, BOSS):
            live.ready[seat] = live.table.current(seat) is None or bool(duel["players"][seat].get("program"))
            _start_clock(live, seat, extra=extra)


def _start_clock(live: Live, seat: int, *, extra: float = 0.0) -> None:
    play = live.table.current(seat)
    if play is not None:
        live.clocks[seat] = time.time() + TO_START + play["beatmap"]["total_length"] + extra


def _go(live: Live) -> None:
    """Everybody who has something to play has the map, or somebody waited long enough."""
    if live.duel["phase"] == "play" and live.went is None and (all(live.ready) or time.time() >= live.together_until):
        live.went = time.time()
        live.touch()


def _map_of(slot: dict[str, Any], seat: int) -> dict[str, Any] | None:
    """What this player would play on this place, when it is found already and the power is still the same."""
    found = slot["maps"][seat]
    return found["map"] if found is not None and found["power"] == slot["power"] else None


async def _find_maps(live: Live) -> None:
    """Maps for every place of the table, for the level of each player, before anybody takes them.

    The challenger sees what they are like before agreeing to them, the boss only after that.
    """
    duel = live.duel
    if duel["phase"] not in ("offer", "pick", "play"):
        return
    seats = (CHALLENGER,) if duel["phase"] == "offer" else (CHALLENGER, BOSS)
    for _ in range(3):
        missing = [
            (slot, seat) for slot in duel["table"] for seat in seats
            if slot["state"] != "gone" and slot["by"] in (None, seat) and _map_of(slot, seat) is None
        ]
        if not missing:
            return
        found = []
        try:
            for slot, seat in missing:
                used = [m["map"]["set_id"] for s in duel["table"] for m in s["maps"] if m is not None]
                only = {"only_maps": _program["maps"]} if duel["players"][seat].get("program") else {}
                row = None
                for length in (duel["length"] or OTHER_LENGTHS[-1], *OTHER_LENGTHS):
                    row = (
                        await bancho_data.write(
                            "duel_map", stars=stars_for(slot["power"], live.levels[seat]), length=length,
                            without_sets=[*live.sets, *used][-200:], **only,
                        )
                    )["map"]
                    if row is not None:
                        break
                if row is not None:
                    slot["maps"][seat] = {"power": slot["power"], "map": row}
                    found.append((slot, seat, row["set_id"]))
        except bancho_data.BanchoUnavailable:
            logger.error("no map for duel %s, bancho is not there", live.id)
            return
        there = await asyncio.gather(*(maps.can_be_downloaded(set_id) for _, _, set_id in found))
        for (slot, seat, set_id), available in zip(found, there, strict=True):
            if not available:
                live.sets.append(set_id)  # taken down, so nobody could play it
                slot["maps"][seat] = None
        if len(found) < len(missing):
            return


async def _after_move(live: Live, *, extra: float = 0.0) -> None:
    """Everything which has to follow a move, with the lock of the duel taken."""
    duel = live.duel
    await _find_maps(live)
    if duel["phase"] == "play":
        for play in duel["plays"]:
            play["beatmap"] = _map_of(duel["table"][play["map"]], play["seat"])
        if any(play["beatmap"] is None for play in duel["plays"]):
            logger.error("duel %s has no map for somebody", live.id)
            live.table.pour_again()
            await _find_maps(live)
        else:
            live.sets += [play["beatmap"]["set_id"] for play in duel["plays"]]
            live.table.note("reveal", plays=[
                {
                    "seat": play["seat"], "map": play["map"], "power": play["power"],
                    "beatmap": _revealed(play),
                }
                for play in duel["plays"]
            ])
            extra += TO_REVEAL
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
            if table.current(seat) is None:
                raise NotAllowed("not_now")
            live.slow[seat] = 0
            await _finish_map(live, seat, misses=0, missed=1.0, passed=False)
            return
        if action == "ready":
            if table.current(seat) is not None:
                live.ready[seat] = True
                _go(live)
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
    rate: float | None = 1.0,
) -> None:
    """A play from the game; when it is the map of the duel, the duel goes on."""
    live = duel_of(user_id)
    if live is None:
        return
    seat = live.seat_of(user_id)
    async with live.lock:
        play = live.table.current(seat)
        if (
            play is None or "beatmap" not in play or play["beatmap"]["id"] != beatmap_id
            or set(mods) - {"CL", "TD"} != set(play["mods"]) or abs((rate or 0) - play.get("rate", 1)) > 0.005
        ):
            return
        judged = sum(statistics.get(result) or 0 for result in MAIN_RESULTS)
        notes = max(1, judged, sum(maximum.get(result) or 0 for result in MAIN_RESULTS))
        misses = (statistics.get("miss") or 0) + notes - judged
        await _finish_map(
            live, seat, misses=misses, missed=misses / notes, passed=passed, score_id=score_id, accuracy=accuracy,
            max_combo=max_combo,
        )
        live.slow[seat] = 0


def _revealed(play: dict[str, Any]) -> dict[str, Any]:
    return {name: play["beatmap"].get(name) for name in REVEALED}


def _tell_results(live: Live, settled: list[dict[str, Any]], round_: int) -> None:
    """How both did, before what it means for their tilt."""
    log = live.duel["log"]
    first = next(i for i, e in enumerate(log) if e["event"] == "played" and e["round"] == round_)
    log.insert(first, {
        "round": round_, "event": "results", "seat": None,
        "plays": [
            {
                "seat": play["seat"], "map": play["map"], "power": play["power"], "gained": play["gained"],
                "hit": play["hit"], "misses": play["result"]["misses"], "passed": play["result"]["passed"],
                "accuracy": play["sent"]["accuracy"], "max_combo": play["sent"]["max_combo"],
                "mods": play["mods"], "beatmap": _revealed(play),
            }
            for play in settled
        ],
    })


async def _finish_map(
    live: Live, seat: int, *, misses: int, missed: float, passed: bool, score_id: int | None = None,
    accuracy: float | None = None, max_combo: int | None = None, grade: float | None = None,
) -> None:
    play, players, round_ = live.table.current(seat), live.duel["players"], live.duel["round"]
    if play is None:
        return
    play["sent"] = {
        "score_id": score_id, "accuracy": accuracy, "max_combo": max_combo, "missed": round(missed, 4),
    }
    counted = missed if grade is None else min(missed, grade)
    settled = live.table.played(seat, misses=misses, missed=counted, passed=passed)
    if not settled:
        _start_clock(live, seat)
        live.touch()
        return
    _tell_results(live, settled, round_)
    live.maps += [
        {
            "user_id": players[done["seat"]]["id"], "hit_user_id": players[done["hit"]]["id"],
            "map_id": done["beatmap"]["id"], "round": round_, "power": done["power"], "mods": "".join(done["mods"]),
            "misses": done["result"]["misses"], "passed": done["result"]["passed"], "gained": done["gained"],
            **done["sent"],
        }
        for done in settled
    ]
    # the results are shown before the next move
    await _after_move(live, extra=TO_READ + 4 + 2 * len(settled))


# --- what a player sees --------------------------------------------------------------


def _feels_like(beatmap: dict[str, Any], rate: float) -> dict[str, float]:
    """CS, AR and OD at this speed."""
    ar, od = beatmap["ar"], beatmap["od"]
    if rate != 1:
        seen = (1800 - 120 * ar if ar < 5 else 1950 - 150 * ar) / rate
        ar = round((1800 - seen) / 120 if seen > 1200 else (1950 - seen) / 150, 1)
        od = round((80 - (80 - 6 * od) / rate) / 6, 1)
    return {"cs": beatmap["cs"], "ar": ar, "od": od}


def _slot(live: Live, slot: dict[str, Any], seat: int) -> dict[str, Any]:
    open_ = slot["state"] in ("open", "revealed", "gone") or seat in slot["seen"]
    found = _map_of(slot, seat) if open_ and slot["state"] in ("open", "covered") else None
    return {
        "state": slot["state"], "by": slot["by"], "power": slot["power"] if open_ else None,
        "hyped": slot["hyped"], "peeked": seat in slot["seen"],
        # what this player would play, but not which map it is
        "map": _feels_like(found, FAST if live.table.rule("fast") else 1) if found is not None else None,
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


def _playing(live: Live, seat: int) -> dict[str, Any] | None:
    """The map of this player, or of the other one when this one is done."""
    if live.duel["phase"] != "play":
        return None
    if live.duel["players"][seat].get("program"):
        play = _to_compute(live)
    else:
        play = live.table.current(seat) or live.table.current(1 - seat)
    if play is None or "beatmap" not in play:
        return None
    return {
        **{name: play[name] for name in ("map", "seat", "power", "mods", "beatmap")}, "rate": play.get("rate", 1),
        "added": live.table.power_of(play["map"]), "go": live.went is not None,
    }


def _seconds(live: Live, seat: int) -> float:
    if live.duel["phase"] == "over":
        return 0
    until = live.deadline
    if live.duel["phase"] == "play":
        until = live.clocks[seat if live.table.current(seat) is not None else 1 - seat]
    return max(0, round(until - time.time(), 1))


def view(live: Live, user_id: int) -> dict[str, Any]:
    duel, seat = live.duel, live.seat_of(user_id)
    playing, turn = _playing(live, seat), duel["turn"]
    if duel["phase"] == "play":
        turn = playing["seat"] if playing is not None else 1 - seat
    return {
        "id": live.id,
        "seat": seat,
        "round": duel["round"],
        "phase": duel["phase"],
        "level": live.levels[seat],
        "turn": turn,
        "seconds": _seconds(live, seat),
        "length": duel["length"],
        "players": [_player(live, i, seat) for i in (CHALLENGER, BOSS)],
        "table": [_slot(live, slot, seat) for slot in duel["table"]],
        "on_table": duel.get("on_table", []) if duel["phase"] not in ("announce", "accept", "offer") else [],
        "rules": duel["rules"],
        "offered": duel["offered"] if seat == BOSS else [],
        "change_maps_cost": live.table.change_cost(),
        "change_rule_cost": live.table.change_rule_cost(),
        "extra": duel.get("extra") if duel["turn"] == seat else None,
        "playing": playing,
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


async def _tick_plays(live: Live, now: float) -> None:
    _go(live)
    table = live.table
    for seat in (CHALLENGER, BOSS):
        play = table.current(seat)
        if play is None:
            continue
        held = play.get("held")
        if held is not None:
            alone = table.current(1 - seat) is None
            ended = live.went is not None and now >= live.went + play["beatmap"]["total_length"]
            if alone or ended:
                await _finish_map(live, seat, **held)
                return
        elif now >= live.clocks[seat]:
            live.slow[seat] += 1
            if live.slow[seat] >= 2:
                table.finish(1 - seat, "left")
                await _after_move(live)
            else:
                await _finish_map(live, seat, misses=0, missed=1.0, passed=False)
            return


async def _tick(live: Live) -> None:
    now, duel = time.time(), live.duel
    if duel["phase"] == "over":
        if live.ended is not None and now - live.ended > KEEP_FINISHED:
            _forget(live)
        return
    if duel["phase"] == "start":
        return
    async with live.lock:
        if duel["phase"] == "play":
            await _tick_plays(live, now)
            return
        seat = duel["turn"]
        if live.move_at is not None and now >= live.move_at:
            robot.move(live.table, seat)
            await _after_move(live)
        elif now >= live.deadline and duel["phase"] != "over":
            live.slow[seat] += 1
            if live.slow[seat] >= SLOW_MOVES:
                live.table.finish(1 - seat, "left")
                await _after_move(live)
            else:
                robot.move(live.table, seat, slow=True)
                await _after_move(live)


async def _send_program() -> None:
    """The one who has waited for too long plays with the program."""
    late = [i for i, w in _waiting.items() if time.monotonic() - w["since"] > PROGRAM_COMES]
    if not late or program_state() != "free":
        return
    try:
        await join(late[0], _waiting[late[0]]["name"], program=True, rates=_waiting[late[0]]["rates"])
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
        # duels under older rules cannot be finished
        kept = [Live(**row) for row in json.loads(path.read_text()) if all("maps" in slot for slot in row["duel"].get("table", [{}]))]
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
