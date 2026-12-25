"""Multiplayer rooms: who is in them, what is played and when everybody starts.

Rooms live only in memory. These are for lazer alone, rooms of stable are in `shared_rooms`.
Every change of a room happens under its lock and is sent to everybody inside right away, in
the same order for all of them.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any
from typing import ClassVar

from app.protocol.enums import DownloadState
from app.protocol.enums import MatchType
from app.protocol.enums import MultiplayerRoomState as RoomState
from app.protocol.enums import MultiplayerUserState as State
from app.protocol.enums import QueueMode
from app.protocol.models import APIMod
from app.protocol.models import BeatmapAvailability
from app.protocol.models import MultiplayerPlaylistItem as Item
from app.protocol.models import MultiplayerRoom
from app.protocol.models import MultiplayerRoomSettings as Settings
from app.protocol.models import MultiplayerRoomUser as RoomUser
from app.services.match_history import History
from app.usecases.performance import mods_to_bitmask

logger = logging.getLogger(__name__)

# numbers of chat channels of rooms, next to the ones bancho uses for the rest
CHANNELS = 500_000_000
MAX_PLAYERS = 64
ITEMS_PER_PLAYER = 3
ITEMS_PER_HOST = 50
LOAD_TIMEOUT = 30.0  # then those who are ready start without the others
KEEP_ENDED = 50  # rooms to look back at
TEAMS = ((0, "Team Red"), (1, "Team Blue"))

IN_GAMEPLAY = {State.WAITING_FOR_LOAD, State.LOADED, State.READY_FOR_GAMEPLAY, State.PLAYING, State.FINISHED_PLAY}
_LOADING = {State.WAITING_FOR_LOAD, State.LOADED, State.READY_FOR_GAMEPLAY}
# what the game may ask for, and from which states
_ALLOWED = {
    State.READY: {State.IDLE},
    State.LOADED: {State.WAITING_FOR_LOAD},
    State.READY_FOR_GAMEPLAY: {State.LOADED},
    State.FINISHED_PLAY: {State.PLAYING},
    State.SPECTATING: {State.IDLE, State.READY},
}
LOAD_TOOK_TOO_LONG, ABORTED_BY_HOST = 0, 1


class RoomError(Exception):
    """Shown to the player as it is."""


Send = Callable[[int, str, list], Awaitable[None]]


@dataclass
class Countdown:
    id: int
    kind: int  # 0: the match starts, 1: whoever is ready starts
    ends: float
    task: asyncio.Task | None = None

    def to_msgpack(self) -> list:
        left = max(0.0, self.ends - time.monotonic())
        return [self.kind, [self.id, int(left * 10_000_000)]]


@dataclass
class Room:
    data: MultiplayerRoom
    send: Send
    # run by bancho, with players of stable, see `shared_rooms`
    shared: ClassVar[bool] = False
    created: datetime = field(default_factory=lambda: datetime.now(UTC))
    ended: datetime | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    countdowns: dict[int, Countdown] = field(default_factory=dict)
    locked: bool = False
    slots: list[int | None] | None = None  # only with a limit of players
    votes: set[int] = field(default_factory=set)
    # item -> player -> their score, for the results
    scores: dict[int, dict[int, dict]] = field(default_factory=dict)
    seen: list[int] = field(default_factory=list)  # everybody who was here
    messages: list[dict] = field(default_factory=list)
    history: History | None = None
    # who plays now and in which team, as in stable: 0 none, 1 blue, 2 red
    playing: dict[int, int] = field(default_factory=dict)

    # --- small helpers ---

    @property
    def id(self) -> int:
        return self.data.room_id

    @property
    def settings(self) -> Settings:
        return self.data.settings

    @property
    def users(self) -> list[RoomUser]:
        return self.data.users

    @property
    def current(self) -> Item:
        return next(i for i in self.data.playlist if i.id == self.settings.playlist_item_id)

    def user(self, user_id: int) -> RoomUser:
        found = next((u for u in self.users if u.user_id == user_id), None)
        if found is None:
            raise RoomError("You are not in this room.")
        return found

    def is_host(self, user_id: int) -> bool:
        return self.data.host is not None and self.data.host.user_id == user_id

    def snapshot(self) -> list:
        """The whole room as it is now, for somebody who has just come in."""
        self.data.match_state = self.match_state()
        self.data.active_countdowns = [c.to_msgpack() for c in self.countdowns.values()]
        return self.data.to_msgpack()

    def only_host(self, user_id: int) -> None:
        self.user(user_id)
        if not self.is_host(user_id):
            raise RoomError("Only the host of the room can do that.")

    async def tell(self, target: str, *arguments: Any, only: list[int] | None = None) -> None:
        for user_id in [u.user_id for u in self.users] if only is None else only:
            await self.send(user_id, target, list(arguments))

    def note(self, kind: str, **payload: Any) -> None:
        if self.history is not None:
            self.history.put(kind, **payload)

    # --- players ---

    async def add(self, user_id: int) -> None:
        user = RoomUser(user_id=user_id)
        user.match_state = self._new_match_state()
        await self.tell("UserJoined", user)
        self.users.append(user)
        self.note("event", type="join", user_id=user_id)
        if user_id not in self.seen:
            self.seen.append(user_id)
        if self.data.host is None:
            self.data.host = user
        await self._place(user_id)

    async def remove(self, user_id: int, *, kicked: bool = False) -> None:
        user = self.user(user_id)
        await self.tell("UserKicked" if kicked else "UserLeft", user, only=(
            [u.user_id for u in self.users] if kicked
            else [u.user_id for u in self.users if u.user_id != user_id]
        ))
        self.users.remove(user)
        self.note("event", type="leave", user_id=user_id)
        self.votes.discard(user_id)
        if self.slots and user_id in self.slots:
            self.slots[self.slots.index(user_id)] = None
            await self.tell("MatchRoomStateChanged", self.match_state())
        if not self.users:
            self.data.host = None
            self._note_end()
            self.close()
            return
        if self.is_host(user_id):
            self.data.host = self.users[0]
            self.note("event", type="host_change", user_id=self.data.host.user_id)
            await self.tell("HostChanged", self.data.host.user_id)
        await self._advance()

    def close(self) -> None:
        self.data.state = RoomState.CLOSED
        self.ended = datetime.now(UTC)
        for countdown in self.countdowns.values():
            if countdown.task is not None:
                countdown.task.cancel()
        self.countdowns.clear()
        self.note("close")

    async def let_go(self, user_id: int) -> None:
        await self.remove(user_id)

    async def kick_out(self, user_id: int, other_id: int) -> None:
        self.only_host(user_id)
        if other_id == user_id:
            raise RoomError("You can't kick yourself.")
        await self.remove(other_id, kicked=True)
        _where.pop(other_id, None)

    async def _place(self, user_id: int) -> None:
        if self.slots is not None and user_id not in self.slots and None in self.slots:
            self.slots[self.slots.index(None)] = user_id
            await self.tell("MatchRoomStateChanged", self.match_state())

    def _new_slots(self) -> None:
        size = self.settings.max_participants
        if size is None:
            self.slots = None
            return
        kept = [u for u in self.slots or [] if u is not None]
        kept += [u.user_id for u in self.users if u.user_id not in kept]
        before = self.slots or []
        if all(before.index(u) < size if u in before else False for u in kept):
            self.slots = (before + [None] * size)[:size]
        else:
            self.slots = (kept + [None] * size)[:size]

    async def give_host(self, user_id: int, to: int) -> None:
        self.only_host(user_id)
        self.data.host = self.user(to)
        self.note("event", type="host_change", user_id=to)
        await self.tell("HostChanged", to)

    # --- settings and teams ---

    def match_state(self) -> list:
        if self.settings.match_type == MatchType.TEAM_VERSUS:
            return [0, [[list(team) for team in TEAMS], self.locked, self.slots]]
        return [3, [None, self.locked, self.slots]]

    def _new_match_state(self) -> list | None:
        if self.settings.match_type != MatchType.TEAM_VERSUS:
            return None
        sizes = [
            sum(u.match_state is not None and u.match_state[1][0] == team for u in self.users)
            for team, _ in TEAMS
        ]
        return [0, [sizes.index(min(sizes))]]

    async def change_settings(self, user_id: int, wanted: Settings) -> None:
        self.only_host(user_id)
        if self.data.state != RoomState.OPEN:
            raise RoomError("Settings can't be changed during a match.")
        check_settings(wanted)
        if wanted.max_participants and len(self.users) > wanted.max_participants:
            raise RoomError("There are more players in the room than that.")
        before = self.settings
        wanted.playlist_item_id, wanted.shared = before.playlist_item_id, False
        self.data.settings = wanted
        if wanted.name != before.name:
            self.note("name", name=wanted.name)
        if wanted.max_participants != before.max_participants:
            self._new_slots()
            if wanted.match_type == before.match_type:
                await self.tell("MatchRoomStateChanged", self.match_state())
        if wanted.match_type != before.match_type:
            self.locked = False
            await self.tell("MatchRoomStateChanged", self.match_state())
            for user in self.users:
                user.match_state = None
            for user in self.users:
                user.match_state = self._new_match_state()
                await self.tell("MatchUserStateChanged", user.user_id, user.match_state)
        await self.tell("SettingsChanged", wanted)
        if wanted.queue_mode != before.queue_mode:
            await self._sort_queue()
            await self._ensure_item()
            await self._pick_current()
        await self._unready()
        await self._auto_start()

    async def _unready(self) -> None:
        for user in self.users:
            if user.state == State.READY:
                await self._set_state(user, State.IDLE)

    async def request(self, user_id: int, kind: int, values: list) -> None:
        """A MatchUserRequest: teams, countdowns, locking the room, rolls."""
        user = self.user(user_id)
        if kind == 0:
            if self.settings.match_type != MatchType.TEAM_VERSUS or values[0] not in dict(TEAMS):
                raise RoomError("There is no such team.")
            if self.locked and not self.is_host(user_id):
                raise RoomError("The host locked the teams.")
            if user.state in IN_GAMEPLAY:
                raise RoomError("You can't change the team during a match.")
            user.match_state = [0, [values[0]]]
            await self.tell("MatchUserStateChanged", user_id, user.match_state)
        elif kind == 1:
            self.only_host(user_id)
            if self.data.state != RoomState.OPEN:
                raise RoomError("The match has already started.")
            await self._stop_countdowns(0)
            await self._start_countdown(0, min(max(values[0] / 10_000_000, 1), 300))
        elif kind == 2:
            self.only_host(user_id)
            countdown = self.countdowns.get(values[0])
            if countdown is not None and countdown.kind == 0 and self.settings.auto_start_duration:
                raise RoomError("The countdown is automatic in this room.")
            if countdown is not None and countdown.kind == 0:
                await self._stop_countdowns(0)
        elif kind == 5:
            self.only_host(user_id)
            self.locked = bool(values[0])
            await self.tell("MatchRoomStateChanged", self.match_state())
        elif kind == 6:
            highest = min(max(values[0] or 100, 2), 100)
            await self.tell("MatchEvent", [4, [user_id, highest, random.randint(1, highest)]])
        elif kind == 7:
            slot = values[0]
            if self.slots is None or not 0 <= slot < len(self.slots) or self.slots[slot] is not None:
                raise RoomError("This place is taken.")
            if self.locked and not self.is_host(user_id):
                raise RoomError("The host locked the places.")
            self.slots[self.slots.index(user_id)] = None
            self.slots[slot] = user_id
            await self.tell("MatchRoomStateChanged", self.match_state())
        else:
            raise RoomError("TSG does not have that.")

    # --- countdowns ---

    async def _start_countdown(self, kind: int, seconds: float) -> None:
        number = max(self.countdowns, default=0) + 1 + int(time.monotonic() * 10) % 1_000_000_000
        countdown = Countdown(number, kind, time.monotonic() + seconds)
        self.countdowns[number] = countdown
        await self.tell("MatchEvent", [0, [countdown.to_msgpack()]])
        countdown.task = asyncio.create_task(self._count(countdown, seconds))

    async def _stop_countdowns(self, kind: int) -> None:
        for countdown in [c for c in self.countdowns.values() if c.kind == kind]:
            del self.countdowns[countdown.id]
            if countdown.task is not None and countdown.task is not asyncio.current_task():
                countdown.task.cancel()
            await self.tell("MatchEvent", [1, [countdown.id]])

    async def _count(self, countdown: Countdown, seconds: float) -> None:
        await asyncio.sleep(seconds)
        try:
            async with self.lock:
                if countdown.id not in self.countdowns:
                    return
                await self._stop_countdowns(countdown.kind)
                if countdown.kind == 1:
                    await self._start_gameplay()
                elif self.data.state == RoomState.OPEN and any(u.state == State.READY for u in self.users):
                    await self._load()
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Countdown of room {self.id}: {e}")

    async def _auto_start(self) -> None:
        seconds = self.settings.auto_start_duration.total_seconds()
        ready = any(u.state == State.READY for u in self.users)
        going = any(c.kind == 0 for c in self.countdowns.values())
        if self.data.state != RoomState.OPEN or not seconds:
            return
        if ready and not going:
            await self._start_countdown(0, seconds)
        elif going and not ready:
            await self._stop_countdowns(0)

    # --- the match ---

    async def _set_state(self, user: RoomUser, state: State) -> None:
        user.state = state
        await self.tell("UserStateChanged", user.user_id, int(state))

    async def _set_room_state(self, state: RoomState) -> None:
        if self.data.state != state:
            self.data.state = state
            await self.tell("RoomStateChanged", int(state))

    async def change_state(self, user_id: int, state: State) -> None:
        user = self.user(user_id)
        if user.state == state:
            return
        if state == State.IDLE:
            if user.state in IN_GAMEPLAY:
                raise RoomError("The match has to be left first.")
        elif user.state not in _ALLOWED.get(state, ()):
            # the answer of a game which did not know yet that the match was over
            if user.state == State.IDLE and state in IN_GAMEPLAY:
                return
            raise RoomError(f"Can't go from {user.state.name} to {state.name}.")
        if state == State.READY and self.current.expired:
            raise RoomError("Everything on the playlist has been played.")
        await self._set_state(user, state)
        if state == State.SPECTATING and self.data.state != RoomState.OPEN:
            await self.tell("LoadRequested", only=[user_id])
        await self._advance()
        await self._auto_start()

    async def start(self, user_id: int) -> None:
        self.only_host(user_id)
        if self.data.state != RoomState.OPEN:
            raise RoomError("The match has already started.")
        if self.current.expired:
            raise RoomError("Everything on the playlist has been played.")
        host = self.user(user_id)
        if host.state not in (State.READY, State.SPECTATING):
            raise RoomError("The host has to be ready first.")
        if not any(u.state == State.READY for u in self.users):
            raise RoomError("Nobody is ready.")
        await self._load()

    async def _load(self) -> None:
        await self._stop_countdowns(0)
        self.votes.clear()
        for user in self.users:
            user.voted_to_skip_intro = False
            if user.state == State.READY:
                await self._set_state(user, State.WAITING_FOR_LOAD)
        await self._set_room_state(RoomState.WAITING_FOR_LOAD)
        await self.tell("LoadRequested", only=[
            u.user_id for u in self.users if u.state in (State.WAITING_FOR_LOAD, State.SPECTATING)
        ])
        await self._start_countdown(1, LOAD_TIMEOUT)

    async def _start_gameplay(self) -> None:
        """Everybody who loaded the map begins at the same time."""
        await self._stop_countdowns(1)
        started = []
        for user in self.users:
            if user.state in (State.LOADED, State.READY_FOR_GAMEPLAY):
                await self._set_state(user, State.PLAYING)
                started.append(user.user_id)
            elif user.state == State.WAITING_FOR_LOAD:
                await self._set_state(user, State.IDLE)
                await self.tell("GameplayAborted", LOAD_TOOK_TOO_LONG, only=[user.user_id])
        if not started:
            await self._set_room_state(RoomState.OPEN)
            return
        self._note_start(started)
        await self._set_room_state(RoomState.PLAYING)
        await self.tell("GameplayStarted", only=started)

    def _note_start(self, started: list[int]) -> None:
        teams = self.settings.match_type == MatchType.TEAM_VERSUS
        self.playing = {
            user_id: 2 - self.user(user_id).match_state[1][0] if teams else 0 for user_id in started
        }
        item = self.current
        self.note(
            "game", map_id=item.beatmap_id, md5=item.beatmap_checksum, mode=item.ruleset_id,
            mods=mods_to_bitmask([{"acronym": m.acronym} for m in item.required_mods]),
            team_type=2 if teams else 0,
        )

    def _note_end(self) -> None:
        """Those who left before the end have no score, as in stable."""
        if self.data.state != RoomState.PLAYING:
            return
        scores = self.scores.get(self.current.id, {})
        self.note("game_end", scores=[
            {"user_id": user_id, "score_id": scores[user_id]["id"], "team": team}
            for user_id, team in self.playing.items() if user_id in scores
        ])

    async def _advance(self) -> None:
        """After a player changed: whether everybody has loaded or finished."""
        states = [u.state for u in self.users]
        if self.data.state == RoomState.WAITING_FOR_LOAD:
            loading = [s for s in states if s in _LOADING]
            if not loading:
                await self._stop_countdowns(1)
                await self._set_room_state(RoomState.OPEN)
            elif all(s == State.READY_FOR_GAMEPLAY for s in loading):
                await self._start_gameplay()
        elif self.data.state == RoomState.PLAYING:
            if State.PLAYING in states:
                await self._check_votes()
                return
            self._note_end()
            finished = [u for u in self.users if u.state == State.FINISHED_PLAY]
            for user in finished:
                await self._set_state(user, State.RESULTS)
            await self._set_room_state(RoomState.OPEN)
            await self.tell("ResultsReady")
            if finished or self.scores.get(self.current.id):
                await self._finish_item()

    async def abort_match(self, user_id: int) -> None:
        self.only_host(user_id)
        if self.data.state == RoomState.OPEN:
            raise RoomError("There is no match to stop.")
        await self._stop_countdowns(1)
        for user in self.users:
            if user.state in IN_GAMEPLAY:
                await self._set_state(user, State.IDLE)
        await self.tell("GameplayAborted", ABORTED_BY_HOST)
        self._note_end()
        await self._set_room_state(RoomState.OPEN)

    async def abort_gameplay(self, user_id: int) -> None:
        user = self.user(user_id)
        if user.state in IN_GAMEPLAY:
            await self._set_state(user, State.IDLE)
            await self._advance()

    def _same_mods(self, item: Item, user_id: int, mods: list[APIMod]) -> bool:
        """Whether a play had the mods of the room and nothing but the allowed ones."""
        left = {m.acronym: m.settings or {} for m in mods if m.acronym != "TD"}
        for mod in item.required_mods:
            if left.pop(mod.acronym, None) != (mod.settings or {}):
                return False
        return item.freestyle or left.keys() <= {m.acronym for m in item.allowed_mods}

    def add_score(self, item_id: int, user_id: int, score: dict, mods: list[APIMod]) -> None:
        item = next((i for i in self.data.playlist if i.id == item_id), None)
        if item is None or not self._same_mods(item, user_id, mods):
            logger.info("score %s does not fit the rules of room %s", score["id"], self.id)
            return
        self.scores.setdefault(item_id, {})[user_id] = score

    async def vote_to_skip(self, user_id: int) -> None:
        user = self.user(user_id)
        if user.state != State.PLAYING or user_id in self.votes:
            return
        self.votes.add(user_id)
        user.voted_to_skip_intro = True
        await self.tell("UserVotedToSkipIntro", user_id, True)
        await self._check_votes()

    async def _check_votes(self) -> None:
        playing = {u.user_id for u in self.users if u.state == State.PLAYING}
        if self.votes and len(self.votes & playing) * 2 > len(playing):
            self.votes = set()
            await self.tell("VoteToSkipIntroPassed")

    # --- mods, maps on the disk ---

    async def availability(self, user_id: int, value: BeatmapAvailability) -> None:
        user = self.user(user_id)
        user.beatmap_availability = value
        await self.tell("UserBeatmapAvailabilityChanged", user_id, value)
        if value.state != DownloadState.LOCALLY_AVAILABLE and user.state == State.READY:
            await self._set_state(user, State.IDLE)

    async def change_mods(self, user_id: int, mods: list[APIMod]) -> None:
        user = self.user(user_id)
        allowed = {m.acronym for m in self.current.allowed_mods}
        if not self.current.freestyle:
            mods = [m for m in mods if m.acronym in allowed]
        user.mods = mods
        await self.tell("UserModsChanged", user_id, mods)

    async def change_style(self, user_id: int, beatmap_id: int | None, ruleset_id: int | None) -> None:
        user = self.user(user_id)
        if not self.current.freestyle and (beatmap_id is not None or ruleset_id is not None):
            raise RoomError("Everybody plays the same difficulty here.")
        user.beatmap_id, user.ruleset_id = beatmap_id, ruleset_id
        await self.tell("UserStyleChanged", user_id, beatmap_id, ruleset_id)

    # --- playlist ---

    def _may_add(self, user_id: int) -> None:
        if self.settings.queue_mode == QueueMode.HOST_ONLY:
            self.only_host(user_id)
        waiting = sum(i.owner_id == user_id and not i.expired for i in self.data.playlist)
        limit = ITEMS_PER_HOST if self.is_host(user_id) else ITEMS_PER_PLAYER
        if waiting >= limit:
            raise RoomError(f"You can have up to {limit} maps waiting.")

    async def add_item(self, user_id: int, item: Item) -> None:
        self.user(user_id)
        self._may_add(user_id)
        item.id, item.owner_id, item.expired, item.played_at = next_id(), user_id, False, None
        item.playlist_order = max((i.playlist_order for i in self.data.playlist), default=-1) + 1
        self.data.playlist.append(item)
        await self.tell("PlaylistItemAdded", item)
        await self._sort_queue()
        await self._pick_current()

    async def edit_item(self, user_id: int, item: Item) -> None:
        self.user(user_id)
        place = next((n for n, i in enumerate(self.data.playlist) if i.id == item.id), None)
        if place is None:
            raise RoomError("This map is not on the playlist any more.")
        old = self.data.playlist[place]
        if old.owner_id != user_id and not self.is_host(user_id):
            raise RoomError("This map was added by somebody else.")
        if old.expired:
            raise RoomError("This map has already been played.")
        if self.data.state != RoomState.OPEN and old.id == self.settings.playlist_item_id:
            raise RoomError("This map is being played.")
        item.owner_id, item.playlist_order = old.owner_id, old.playlist_order
        item.expired, item.played_at = False, None
        self.data.playlist[place] = item
        await self.tell("PlaylistItemChanged", item)
        if item.id == self.settings.playlist_item_id:
            await self._current_changed()

    async def remove_item(self, user_id: int, item_id: int) -> None:
        self.user(user_id)
        item = next((i for i in self.data.playlist if i.id == item_id), None)
        if item is None:
            raise RoomError("This map is not on the playlist any more.")
        if item.owner_id != user_id and not self.is_host(user_id):
            raise RoomError("This map was added by somebody else.")
        if item.id == self.settings.playlist_item_id:
            raise RoomError("The current map can't be removed.")
        if item.expired:
            raise RoomError("This map has already been played.")
        self.data.playlist.remove(item)
        await self.tell("PlaylistItemRemoved", item_id)
        await self._sort_queue()

    def _waiting(self) -> list[Item]:
        return sorted((i for i in self.data.playlist if not i.expired), key=lambda i: (i.playlist_order, i.id))

    async def _sort_queue(self) -> None:
        waiting = [i for i in self.data.playlist if not i.expired]
        if self.settings.queue_mode == QueueMode.ALL_PLAYERS_ROUND_ROBIN:
            # those who had fewer maps played or ahead of them go first
            turns = {}
            for item in self.data.playlist:
                if item.expired:
                    turns[item.owner_id] = turns.get(item.owner_id, 0) + 1
            order = {}
            for item in sorted(waiting, key=lambda i: i.id):
                order[item.id] = (turns.get(item.owner_id, 0), item.id)
                turns[item.owner_id] = turns.get(item.owner_id, 0) + 1
            waiting.sort(key=lambda i: order[i.id])
        else:
            waiting.sort(key=lambda i: i.id)
        for place, item in enumerate(waiting):
            if item.playlist_order != place:
                item.playlist_order = place
                await self.tell("PlaylistItemChanged", item)

    async def _pick_current(self) -> None:
        waiting = self._waiting()
        chosen = waiting[0] if waiting else self.current
        if chosen.id != self.settings.playlist_item_id:
            self.settings.playlist_item_id = chosen.id
            await self.tell("SettingsChanged", self.settings)
            await self._current_changed()

    async def _current_changed(self) -> None:
        """Mods and styles which do not fit the new map go away."""
        await self._unready()
        item = self.current
        allowed = {m.acronym for m in item.allowed_mods}
        for user in self.users:
            kept = user.mods if item.freestyle else [m for m in user.mods if m.acronym in allowed]
            if len(kept) != len(user.mods):
                user.mods = kept
                await self.tell("UserModsChanged", user.user_id, kept)
            if not item.freestyle and (user.beatmap_id is not None or user.ruleset_id is not None):
                user.beatmap_id = user.ruleset_id = None
                await self.tell("UserStyleChanged", user.user_id, None, None)

    async def _finish_item(self) -> None:
        item = self.current
        item.expired, item.played_at = True, datetime.now(UTC)
        await self.tell("PlaylistItemChanged", item)
        await self._ensure_item()
        await self._sort_queue()
        await self._pick_current()

    async def _ensure_item(self) -> None:
        """When only the host picks maps there is always one to play, at first the same again."""
        if self.settings.queue_mode != QueueMode.HOST_ONLY or self._waiting():
            return
        old = self.current
        again = Item(
            id=next_id(), owner_id=self.data.host.user_id if self.data.host else old.owner_id,
            beatmap_id=old.beatmap_id, beatmap_checksum=old.beatmap_checksum, ruleset_id=old.ruleset_id,
            required_mods=old.required_mods, allowed_mods=old.allowed_mods, star_rating=old.star_rating,
            freestyle=old.freestyle,
        )
        self.data.playlist.append(again)
        await self.tell("PlaylistItemAdded", again)


# --- all rooms ------------------------------------------------------------

_rooms: dict[int, Room] = {}
_ended: list[Room] = []
_where: dict[int, Room] = {}  # player -> their room
_last_id = 0
_maps: dict[int, dict] = {}  # descriptions of maps from playlists, for the list of rooms


def remember_map(described: dict) -> None:
    _maps.pop(described["id"], None)
    _maps[described["id"]] = described
    while len(_maps) > 1000:
        del _maps[next(iter(_maps))]


def map_description(beatmap_id: int) -> dict | None:
    return _maps.get(beatmap_id)


def next_id() -> int:
    """Rooms and maps on playlists: never the same twice, also after a restart."""
    global _last_id
    _last_id = max(_last_id + 1, int(time.time()) - 1_798_000_000)
    return _last_id


def check_settings(settings: Settings) -> None:
    settings.name = " ".join(settings.name.split())[:100]
    if not settings.name:
        raise RoomError("The room needs a name.")
    if settings.match_type not in (MatchType.HEAD_TO_HEAD, MatchType.TEAM_VERSUS):
        raise RoomError("TSG does not have this type of match.")
    if len(settings.password) > 100:
        raise RoomError("The password is too long.")
    if settings.max_participants is not None and not 2 <= settings.max_participants <= MAX_PLAYERS:
        raise RoomError(f"A room can have from 2 to {MAX_PLAYERS} players.")
    settings.auto_start_duration = min(max(settings.auto_start_duration, timedelta(0)), timedelta(minutes=5))


def room_of(user_id: int) -> Room | None:
    return _where.get(user_id)


def must_be_in(user_id: int) -> Room:
    room = _where.get(user_id)
    if room is None:
        raise RoomError("You are not in a room.")
    return room


def find(room_id: int) -> Room | None:
    return _rooms.get(room_id) or next((r for r in _ended if r.id == room_id), None)


def open_rooms() -> list[Room]:
    # a shared room without a map has nothing to show yet
    return sorted((r for r in _rooms.values() if r.data.playlist), key=lambda r: r.id, reverse=True)


def ended_rooms() -> list[Room]:
    return list(reversed(_ended))


async def create(
    user_id: int, wanted: MultiplayerRoom, send: Send, *, keep_history: bool = False,
) -> list:
    if user_id in _where:
        raise RoomError("You are already in a room.")
    check_settings(wanted.settings)
    if not wanted.playlist:
        raise RoomError("The room needs a map.")
    number = next_id()
    room = Room(MultiplayerRoom(
        room_id=number, settings=wanted.settings, channel_id=CHANNELS + number % CHANNELS,
    ), send)
    for order, item in enumerate(wanted.playlist[:ITEMS_PER_HOST]):
        item.id, item.owner_id, item.playlist_order = next_id(), user_id, order
        item.expired, item.played_at = False, None
        room.data.playlist.append(item)
    room.settings.playlist_item_id = room.data.playlist[0].id
    if keep_history:
        room.history = History(user_id, room.settings.name)
    room._new_slots()
    _rooms[number] = room
    _where[user_id] = room
    async with room.lock:
        await room.add(user_id)
        return room.snapshot()


async def join(user_id: int, room_id: int, password: str) -> list:
    if user_id in _where:
        raise RoomError("You are already in a room.")
    room = _rooms.get(room_id)
    if room is None:
        raise RoomError("This room does not exist any more.")
    async with room.lock:
        if room.ended is not None:
            raise RoomError("This room does not exist any more.")
        if room.settings.password and room.settings.password != password:
            raise RoomError("Invalid password")  # the client knows this text
        if len(room.users) >= (room.settings.max_participants or MAX_PLAYERS):
            raise RoomError("The room is full.")
        await room.add(user_id)
        _where[user_id] = room
        return room.snapshot()


async def leave(user_id: int) -> None:
    room = _where.pop(user_id, None)
    if room is not None:
        async with room.lock:
            await room.let_go(user_id)
        _forget_if_empty(room)


async def kick(user_id: int, other_id: int) -> None:
    room = must_be_in(user_id)
    async with room.lock:
        await room.kick_out(user_id, other_id)


def _forget_if_empty(room: Room) -> None:
    if room.shared and room.ended is None:
        return  # bancho says when it is over
    if room.users or _rooms.pop(room.id, None) is None:
        return
    if room.scores:
        _ended.append(room)
        del _ended[:-KEEP_ENDED]


def is_channel(channel_id: int) -> bool:
    return CHANNELS <= channel_id < 2 * CHANNELS
