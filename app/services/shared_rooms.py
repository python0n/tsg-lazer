"""Rooms of stable, open also for players of lazer.

bancho runs these rooms and says how each of them looks after every change (`apply`). Here
that picture becomes a room of lazer: only what is different is sent to the games inside.
What a player of lazer does goes to bancho, which checks the rules and answers with the
new picture. So nothing about a shared room is decided here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

from app.protocol.enums import DownloadState
from app.protocol.enums import MatchType
from app.protocol.enums import MultiplayerRoomState as RoomState
from app.protocol.enums import MultiplayerUserState as State
from app.protocol.enums import QueueMode
from app.protocol.enums import ReplayButtonState
from app.protocol.enums import SpectatedUserState
from app.protocol.models import APIMod
from app.protocol.models import BeatmapAvailability
from app.protocol.models import FrameDataBundle
from app.protocol.models import FrameHeader
from app.protocol.models import LegacyReplayFrame
from app.protocol.models import MultiplayerPlaylistItem as Item
from app.protocol.models import MultiplayerRoom
from app.protocol.models import MultiplayerRoomSettings as Settings
from app.protocol.models import MultiplayerRoomUser as RoomUser
from app.protocol.models import SpectatorState
from app.services import bancho_data
from app.services import maps
from app.services import rooms
from app.services.bancho import BanchoUnavailable
from app.services.rooms import IN_GAMEPLAY
from app.services.rooms import Room
from app.services.rooms import RoomError
from app.services.rooms import Send
from app.usecases.performance import mods_to_bitmask
from app.usecases.performance import statistics_to_counts

logger = logging.getLogger(__name__)

SHARED = 1_000_000_000  # + number of the match from the website
CHANNEL = 400_000_000  # after the channels of rooms which are only for lazer
SLOTS = 16
SPEED = {"DT", "NC", "HT"}
FRAMES_EVERY = 0.4

# slots of stable
LOCKED, NO_MAP, READY, PLAYING, COMPLETE = 2, 16, 8, 32, 64

COMMON = ["NF", "EZ", "HD", "HR", "SD", "PF", "FL"]
FREE_MODS = {
    0: [*COMMON, "SO", "RX", "AP"], 1: [*COMMON, "RX"], 2: [*COMMON, "RX"],
    3: [*COMMON, "FI", "MR", "4K", "5K", "6K", "7K", "8K", "9K"],
}
STABLE_MODS = {mod for mods in FREE_MODS.values() for mod in mods} | SPEED


def _mods(bits: int) -> list[APIMod]:
    return [APIMod(m["acronym"], {}) for m in bancho_data.mods(bits) if m["acronym"] != "CL"]


def _bits(mods: list[APIMod]) -> int:
    return mods_to_bitmask([{"acronym": m.acronym} for m in mods])


async def _ask(path: str, **payload: Any) -> dict | None:
    """Something for bancho to do, returns how the room looks after it."""
    answer = await bancho_data.write(path, **payload)
    if "refused" in answer:
        raise RoomError(answer["refused"])
    return answer["room"]


def _chosen(item: Item) -> dict:
    """A map and mods chosen in lazer in the words of stable."""
    required = {m.acronym for m in item.required_mods}
    allowed = {m.acronym for m in item.allowed_mods} - {"CL"}
    if item.freestyle:
        raise RoomError("Freestyle can't be used in a room shared with stable.")
    for mod in item.required_mods:
        if mod.acronym not in STABLE_MODS | {"CL"} or mod.settings:
            raise RoomError(f"Stable does not have {mod.acronym} like this, so a shared room can't use it.")
    if allowed and required - SPEED - {"CL"}:
        raise RoomError("With free mods a shared room can require only DT, NC or HT.")
    return {
        "map_id": item.beatmap_id, "md5": item.beatmap_checksum, "mode": item.ruleset_id,
        "mods": _bits(item.required_mods), "freemods": bool(allowed),
    }


class SharedRoom(Room):
    shared = True
    skipped = False  # the intro of the game going on

    def __init__(self, state: dict, send: Send) -> None:
        number = state["number"]
        super().__init__(MultiplayerRoom(
            room_id=SHARED + number, channel_id=rooms.CHANNELS + CHANNEL + number % 90_000_000,
            settings=Settings(name=state["name"], max_participants=SLOTS, shared=True),
        ), send)
        self.number = number
        self.revision = 0
        self.state: dict = state
        self.places: list[int] = []  # slots which are not locked, as lazer shows them
        self.creator = state["creator"]
        self.finished = state["finished"]
        self._loading: asyncio.Task | None = None
        self._frames: dict[int, tuple[float, dict | None]] = {}
        self._failed: set[int] = set()

    # --- the picture from bancho ---

    def _here(self, user_id: int) -> bool:
        """Whether the game of this player is in the room; the others are in stable."""
        return rooms.room_of(user_id) is self

    async def tell(self, target: str, *arguments: Any, only: list[int] | None = None) -> None:
        chosen = [u.user_id for u in self.users] if only is None else only
        await super().tell(target, *arguments, only=[u for u in chosen if self._here(u)])

    @property
    def current(self) -> Item:
        if not self.data.playlist:
            raise RoomError("This room plays a map which is not on TSG.")
        return super().current

    def match_state(self) -> list:
        self.locked = self.state["locked"]
        return super().match_state()

    async def apply(self, state: dict) -> None:
        """Called under the lock with every picture; older ones may come late."""
        if state["revision"] <= self.revision or self.ended is not None:
            return
        self.revision, before, self.state = state["revision"], self.state, state
        taken = {slot["user_id"]: slot for slot in state["slots"] if slot["user_id"]}

        for user in [u for u in self.users if u.user_id not in taken]:
            await self._gone(user, kicked=self._here(user.user_id))
        await self._apply_settings(state)
        await self._apply_map(state)
        for slot in taken.values():
            if all(u.user_id != slot["user_id"] for u in self.users):
                await self._came(slot)
        host = next((u for u in self.users if u.user_id == state["host"]), None)
        if host is not None and (self.data.host is None or self.data.host.user_id != host.user_id):
            self.data.host = host
            await self.tell("HostChanged", host.user_id)
        elif host is None:
            self.data.host = None

        shown = [slot["user_id"] or None for slot in state["slots"] if slot["status"] != LOCKED]
        if shown != self.slots or state["locked"] != before["locked"]:
            self.slots = shown
            await self.tell("MatchRoomStateChanged", self.match_state())
        for user in self.users:
            await self._apply_user(user, taken[user.user_id])
        await self._apply_game(state, taken)

    async def _gone(self, user: RoomUser, *, kicked: bool) -> None:
        await self.tell("UserKicked" if kicked else "UserLeft", user)
        self.users.remove(user)
        if kicked:
            rooms._where.pop(user.user_id, None)

    async def _came(self, slot: dict) -> None:
        user = RoomUser(user_id=slot["user_id"], match_state=self._team(slot))
        user.mods = _mods(slot["mods"])
        user.state = self._state_of(slot, user)
        if not slot["lazer"]:
            user.beatmap_availability = self._availability(slot)
        await self.tell("UserJoined", user)
        self.users.append(user)
        if user.user_id not in self.seen:
            self.seen.append(user.user_id)

    async def _apply_settings(self, state: dict) -> None:
        self.places = [n for n, slot in enumerate(state["slots"]) if slot["status"] != LOCKED]
        settings = Settings(
            name=state["name"], password=state["password"], queue_mode=QueueMode.HOST_ONLY,
            match_type=MatchType.TEAM_VERSUS if state["teams"] == 2 else MatchType.HEAD_TO_HEAD,
            playlist_item_id=self.settings.playlist_item_id, max_participants=len(self.places),
            shared=True,
        )
        if settings == self.settings:
            return
        teams_changed = settings.match_type != self.settings.match_type
        self.data.settings = settings
        if teams_changed:
            await self.tell("MatchRoomStateChanged", self.match_state())
        await self.tell("SettingsChanged", settings)

    async def _apply_map(self, state: dict) -> None:
        found = rooms.map_description(state["map_id"])
        if found is None and state["map_id"] > 0:
            try:
                found = await maps.lookup(map_id=state["map_id"])
            except BanchoUnavailable:
                found = None
            if found is not None:
                rooms.remember_map(found)
        if found is None:
            return  # only the host has this map; the last one stays on the screen
        mode = state["mode"]
        item = Item(
            owner_id=state["host"] or state["creator"], beatmap_id=found["id"],
            beatmap_checksum=found["checksum"], ruleset_id=mode, required_mods=_mods(state["mods"]),
            # Classic changes nothing for the others, so everybody may have it
            allowed_mods=[APIMod(m, {}) for m in ([*FREE_MODS[mode], "CL"] if state["freemods"] else ["CL"])],
            star_rating=found["difficulty_rating"],
        )
        waiting = self._waiting()
        if not waiting:
            await self._next_item(item)
            return
        old = waiting[0]
        item.id, item.playlist_order = old.id, old.playlist_order
        if item != old:
            self.data.playlist[self.data.playlist.index(old)] = item
            await self.tell("PlaylistItemChanged", item)

    async def _next_item(self, item: Item) -> None:
        item.id, item.playlist_order = rooms.next_id(), 0
        self.data.playlist.append(item)
        await self.tell("PlaylistItemAdded", item)
        self.settings.playlist_item_id = item.id
        await self.tell("SettingsChanged", self.settings)

    def _team(self, slot: dict) -> list | None:
        # stable: 1 blue, 2 red; lazer: 0 red, 1 blue
        return [0, [0 if slot["team"] != 1 else 1]] if self.state["teams"] == 2 else None

    @staticmethod
    def _availability(slot: dict) -> BeatmapAvailability:
        missing = slot["status"] == NO_MAP
        return BeatmapAvailability(DownloadState.NOT_DOWNLOADED if missing else DownloadState.LOCALLY_AVAILABLE)

    def _state_of(self, slot: dict, user: RoomUser) -> State:
        status = slot["status"]
        if status == READY:
            return State.READY
        if status == COMPLETE:
            return State.FINISHED_PLAY
        if status == PLAYING:
            if self._here(user.user_id):  # its game says itself how far it is
                return user.state if user.state in IN_GAMEPLAY else State.WAITING_FOR_LOAD
            if self.data.state == RoomState.PLAYING:
                return State.PLAYING
            return State.READY_FOR_GAMEPLAY if slot["loaded"] else State.WAITING_FOR_LOAD
        # still looking at the results, or left the game a moment ago
        return State.RESULTS if user.state == State.RESULTS else State.IDLE

    async def _apply_user(self, user: RoomUser, slot: dict) -> None:
        if (team := self._team(slot)) != user.match_state:
            user.match_state = team
            await self.tell("MatchUserStateChanged", user.user_id, team)
        if not slot["lazer"] and user.beatmap_availability != (value := self._availability(slot)):
            user.beatmap_availability = value
            await self.tell("UserBeatmapAvailabilityChanged", user.user_id, value)
        mods = slot["mods"] if self.state["freemods"] else 0
        if _bits(user.mods) != mods:
            user.mods = _mods(mods)
            await self.tell("UserModsChanged", user.user_id, user.mods)
        # the end of a game is handled for everybody together
        if self.state["in_progress"] or user.state not in IN_GAMEPLAY:
            if (state := self._state_of(slot, user)) != user.state:
                await self._set_state(user, state)
        if slot["skipped"] and self.state["in_progress"] and not user.voted_to_skip_intro:
            user.voted_to_skip_intro = True
            await self.tell("UserVotedToSkipIntro", user.user_id, True)

    # --- the game ---

    async def _apply_game(self, state: dict, taken: dict[int, dict]) -> None:
        playing = [slot for slot in taken.values() if slot["status"] == PLAYING]
        if state["in_progress"]:
            if self.data.state == RoomState.OPEN:
                await self._load_game()
            if self.data.state == RoomState.WAITING_FOR_LOAD and all(s["loaded"] for s in playing):
                await self._go()
            if state["skip"] and not self.skipped:
                self.skipped = True
                await self.tell("VoteToSkipIntroPassed", only=self._in(State.PLAYING))
        elif self.data.state != RoomState.OPEN:
            await self._over(finished=state["finished"] > self.finished)
        self.finished = state["finished"]

    def _in(self, *states: State) -> list[int]:
        return [u.user_id for u in self.users if u.state in states]

    async def _load_game(self) -> None:
        self.skipped = False
        self._frames.clear()
        self._failed.clear()
        for user in self.users:
            user.voted_to_skip_intro = False
        await self._set_room_state(RoomState.WAITING_FOR_LOAD)
        loading = [u for u in self._in(State.WAITING_FOR_LOAD) if self._here(u)]
        await self.tell("LoadRequested", only=loading)
        if loading:
            self._loading = asyncio.create_task(self._wait_for_load())

    async def _wait_for_load(self) -> None:
        """A game that can't load the map must not hold everybody else."""
        await asyncio.sleep(rooms.LOAD_TIMEOUT)
        async with self.lock:
            if self.data.state != RoomState.WAITING_FOR_LOAD:
                return
            for user_id in self._in(State.WAITING_FOR_LOAD, State.LOADED):
                if self._here(user_id):
                    await self._set_state(self.user(user_id), State.IDLE)
                    await self.tell("GameplayAborted", rooms.LOAD_TOOK_TOO_LONG, only=[user_id])
                    try:
                        await self._do(user_id, "quit")
                    except (RoomError, BanchoUnavailable) as e:
                        logger.warning("room %s: %r", self.id, e)

    async def _go(self) -> None:
        for user in self.users:
            if user.state in IN_GAMEPLAY and user.state != State.FINISHED_PLAY:
                await self._set_state(user, State.PLAYING)
        await self._set_room_state(RoomState.PLAYING)
        await self.tell("GameplayStarted", only=self._in(State.PLAYING))
        for user in self.users:
            if user.state == State.PLAYING and not self._here(user.user_id):
                await self._spectate(user.user_id, "UserBeganPlaying", SpectatedUserState.PLAYING)

    async def _over(self, *, finished: bool) -> None:
        if self._loading is not None and self._loading is not asyncio.current_task():
            self._loading.cancel()
        item = self.current
        if finished:
            await self._remember_results(item)
        for user in self.users:
            if user.state in IN_GAMEPLAY:
                if not self._here(user.user_id):
                    await self._spectate(user.user_id, "UserFinishedPlaying", SpectatedUserState.PASSED)
                here = self._here(user.user_id)
                # somebody in stable is back in the room at once
                done = finished and here and user.state == State.FINISHED_PLAY
                stopped = here and not done
                await self._set_state(user, State.RESULTS if done else State.IDLE)
                if stopped:
                    await self.tell("GameplayAborted", rooms.ABORTED_BY_HOST, only=[user.user_id])
        await self._set_room_state(RoomState.OPEN)
        if not finished:
            return
        await self.tell("ResultsReady")
        item.expired, item.played_at = True, datetime.now(UTC)
        await self.tell("PlaylistItemChanged", item)
        await self._next_item(Item(
            owner_id=item.owner_id, beatmap_id=item.beatmap_id, beatmap_checksum=item.beatmap_checksum,
            ruleset_id=item.ruleset_id, required_mods=item.required_mods,
            allowed_mods=item.allowed_mods, star_rating=item.star_rating,
        ))

    async def _remember_results(self, item: Item) -> None:
        """Plays from stable, as the room saw them; those from lazer come by themselves."""
        kept = self.scores.setdefault(item.id, {})
        stable = {slot["user_id"] for slot in self.state["slots"] if not slot["lazer"]}
        rows = [r for r in self.state["results"] if r["user_id"] in stable and r["user_id"] not in kept]
        try:
            people = {u["id"]: u for u in await bancho_data.users([r["user_id"] for r in rows])} if rows else {}
        except BanchoUnavailable:
            return
        for row in rows:
            if row["user_id"] in people:
                kept[row["user_id"]] = bancho_data.score({
                    **row, "id": item.id * 100 + len(kept), "userid": row["user_id"],
                    "mode": item.ruleset_id, "status": int(row["passed"]), "pp": 0, "map_status": 0,
                    "play_time": int(time.time()),
                }, item.beatmap_id, user=people[row["user_id"]])

    async def _spectate(self, user_id: int, target: str, state: SpectatedUserState) -> None:
        """The leaderboard during a game is made of what spectators get."""
        from app.api.hubs.spectator import send_to_user

        item, user = self.current, self.user(user_id)
        message = SpectatorState(
            beatmap_id=item.beatmap_id, ruleset_id=item.ruleset_id,
            mods=[*item.required_mods, *user.mods, APIMod("CL", {})], state=state,
        ).to_msgpack()
        for other in self._in(*IN_GAMEPLAY):
            if self._here(other):
                await send_to_user(other, target, [user_id, message])

    async def stable_frame(self, event: dict) -> None:
        """How somebody in stable is doing."""
        from app.api.hubs.spectator import send_to_user

        frame, user_id = event["frame"], event["user_id"]
        if self.data.state != RoomState.PLAYING:
            return
        statistics, _ = bancho_data.hits(frame, event["mode"])
        bundle = FrameDataBundle(
            header=FrameHeader(
                total_score=frame["score"], accuracy=_accuracy(frame, event["mode"]),
                combo=frame["combo"], max_combo=frame["max_combo"], statistics=statistics,
                stable_score=frame["score"],
            ),
            frames=[LegacyReplayFrame(frame["time"], 256.0, -500.0, ReplayButtonState.NONE)],
        ).to_msgpack()
        for other in self._in(State.PLAYING):
            if self._here(other):
                await send_to_user(other, "UserSentFrames", [user_id, bundle])

    async def lazer_frame(self, user_id: int, bundle: FrameDataBundle) -> None:
        """How somebody in lazer is doing, a few times a second is enough for the leaderboard."""
        sent, _ = self._frames.get(user_id, (0.0, None))
        header = bundle.header
        frame = {
            "user_id": user_id, "time": round(bundle.frames[-1].time) if bundle.frames else 0,
            "score": {
                **{k: min(v, 65535) for k, v in statistics_to_counts(
                    self.current.ruleset_id, header.statistics,
                ).items()},
                "total": min(
                    header.total_score if header.stable_score is None else header.stable_score,
                    2**31 - 1,
                ),
                "combo": min(header.combo, 65535), "max_combo": min(header.max_combo, 65535),
                "hp": header.hp,
            },
        }
        if header.failed and user_id not in self._failed:
            # told at once, as stable does; the play goes on to the end
            self._frames[user_id] = (time.monotonic(), None)
            await bancho_data.write("room_frame", **frame)
            await self.failed(user_id)
            return
        now = time.monotonic()
        if now - sent < FRAMES_EVERY:
            self._frames[user_id] = (sent, frame)
            return
        self._frames[user_id] = (now, None)
        await bancho_data.write("room_frame", **frame)

    async def _last_frame(self, user_id: int) -> None:
        """bancho takes the result of the match from the last frame."""
        sent, frame = self._frames.pop(user_id, (0.0, None))
        if frame is not None:
            await bancho_data.write("room_frame", **frame)

    # --- what players of lazer do ---

    async def _do(self, user_id: int, action: str, value: int = 0) -> None:
        state = await _ask("room_do", user_id=user_id, action=action, value=value)
        if state is not None:
            await self.apply(state)

    async def let_go(self, user_id: int) -> None:
        """The player leaves; the room in bancho learns about it after this one."""
        user = next((u for u in self.users if u.user_id == user_id), None)
        if user is not None:
            await self._gone(user, kicked=False)
        try:
            await self._do(user_id, "leave")
        except (RoomError, BanchoUnavailable) as e:
            logger.warning("leaving room %s: %r", self.id, e)  # it notices a lost player by itself

    async def kick_out(self, user_id: int, other_id: int) -> None:
        self.only_host(user_id)
        await self._do(user_id, "kick", other_id)

    async def invite(self, user_id: int, other_id: int) -> None:
        await self._do(user_id, "invite", other_id)

    async def give_host(self, user_id: int, to: int) -> None:
        self.only_host(user_id)
        await self._do(user_id, "host", to)

    async def change_settings(self, user_id: int, wanted: Settings) -> None:
        self.only_host(user_id)
        if wanted.queue_mode != QueueMode.HOST_ONLY:
            raise RoomError("In a room shared with stable only the host picks maps.")
        if wanted.auto_start_duration > timedelta(0) or wanted.auto_skip:
            raise RoomError("Stable does not have auto start and auto skip.")
        if wanted.match_type not in (MatchType.HEAD_TO_HEAD, MatchType.TEAM_VERSUS):
            raise RoomError("TSG does not have this type of match.")
        await self.apply(await _ask(
            "room_change", user_id=user_id, name=_name(wanted.name), password=wanted.password[:64],
            teams=wanted.match_type == MatchType.TEAM_VERSUS, size=wanted.max_participants or SLOTS,
        ))

    async def change_state(self, user_id: int, state: State) -> None:
        user = self.user(user_id)
        if user.state == state:
            return
        if state == State.READY and user.state in (State.IDLE, State.RESULTS):
            await self._do(user_id, "ready")
        elif state == State.IDLE:
            if user.state in IN_GAMEPLAY:
                raise RoomError("The match has to be left first.")
            if user.state == State.READY:
                await self._do(user_id, "not_ready")
            else:
                await self._set_state(user, State.IDLE)
        elif state == State.LOADED and user.state == State.WAITING_FOR_LOAD:
            await self._set_state(user, State.LOADED)
        elif state == State.READY_FOR_GAMEPLAY and user.state == State.LOADED:
            await self._set_state(user, State.READY_FOR_GAMEPLAY)
            await self._do(user_id, "loaded")
        elif state == State.FINISHED_PLAY and user.state == State.PLAYING:
            await self._last_frame(user_id)
            await self._set_state(user, State.FINISHED_PLAY)
            await self._do(user_id, "finished")
        elif state == State.SPECTATING:
            raise RoomError("Watching is not possible in a room shared with stable.")
        elif not (user.state == State.IDLE and state in IN_GAMEPLAY):
            raise RoomError(f"Can't go from {user.state.name} to {state.name}.")

    async def request(self, user_id: int, kind: int, values: list) -> None:
        self.user(user_id)
        if kind == 0:
            await self._do(user_id, "team", 1 if values[0] == 1 else 2)
        elif kind == 5:
            await self._do(user_id, "lock", int(bool(values[0])))
        elif kind == 7:
            if not 0 <= values[0] < len(self.places):
                raise RoomError("This place is taken.")
            await self._do(user_id, "slot", self.places[values[0]])
        elif kind in (1, 2):
            raise RoomError("In a shared room write !mp start 30 in the chat for a countdown.")
        else:
            await super().request(user_id, kind, values)

    async def start(self, user_id: int) -> None:
        self.only_host(user_id)
        await self._do(user_id, "start")

    async def abort_match(self, user_id: int) -> None:
        self.only_host(user_id)
        await self._do(user_id, "abort")

    async def abort_gameplay(self, user_id: int) -> None:
        user = self.user(user_id)
        if user.state in IN_GAMEPLAY:
            self._frames.pop(user_id, None)
            await self._set_state(user, State.IDLE)
            await self._do(user_id, "quit")

    async def failed(self, user_id: int) -> None:
        """For the results in the room; the end of the match may be faster, then nothing is lost."""
        if user_id in self._failed:
            return
        self._failed.add(user_id)
        async with self.lock:
            try:
                await self._do(user_id, "failed")
            except (RoomError, BanchoUnavailable) as e:
                logger.info("room %s: %r", self.id, e)

    async def vote_to_skip(self, user_id: int) -> None:
        if self.user(user_id).state == State.PLAYING:
            await self._do(user_id, "skip")

    async def availability(self, user_id: int, value: BeatmapAvailability) -> None:
        user = self.user(user_id)
        before, user.beatmap_availability = user.beatmap_availability.state, value
        await self.tell("UserBeatmapAvailabilityChanged", user_id, value)
        has_map = value.state == DownloadState.LOCALLY_AVAILABLE
        slot = next((s for s in self.state["slots"] if s["user_id"] == user_id), None)
        if slot is None or value.state == DownloadState.UNKNOWN or value.state == before:
            return
        if has_map == (slot["status"] == NO_MAP):
            await self._do(user_id, "has_map" if has_map else "no_map")

    async def change_mods(self, user_id: int, mods: list[APIMod]) -> None:
        user = self.user(user_id)
        allowed = {m.acronym for m in self.current.allowed_mods}
        before, user.mods = user.mods, [APIMod(m.acronym, {}) for m in mods if m.acronym in allowed]
        await self.tell("UserModsChanged", user_id, user.mods)
        if self.state["freemods"] and _bits(user.mods) != _bits(before):
            await self._do(user_id, "mods", _bits(user.mods))

    async def change_style(self, user_id: int, beatmap_id: int | None, ruleset_id: int | None) -> None:
        if beatmap_id is not None or ruleset_id is not None:
            raise RoomError("Everybody plays the same difficulty here.")

    async def add_item(self, user_id: int, item: Item) -> None:
        self.only_host(user_id)
        await self.apply(await _ask("room_change", user_id=user_id, chosen=_chosen(item)))

    async def edit_item(self, user_id: int, item: Item) -> None:
        await self.add_item(user_id, item)

    async def remove_item(self, user_id: int, item_id: int) -> None:
        raise RoomError("A room shared with stable has always one map.")

    async def finish(self) -> None:
        """The room does not exist any more."""
        if self._loading is not None:
            self._loading.cancel()
        for user in [u for u in self.users if self._here(u.user_id)]:
            await self._gone(user, kicked=True)
        self.users.clear()
        self.close()


def _accuracy(row: dict, mode: int) -> float:
    n300, n100, n50, geki, katu, miss = (row[k] for k in ("n300", "n100", "n50", "ngeki", "nkatu", "nmiss"))
    if mode == 1:
        total, value = n300 + n100 + miss, n300 + n100 / 2
    elif mode == 2:
        total, value = n300 + n100 + n50 + katu + miss, n300 + n100 + n50
    elif mode == 3:
        total, value = n300 + n100 + n50 + geki + katu + miss, n300 + geki + katu * 2 / 3 + n100 / 3 + n50 / 6
    else:
        total, value = n300 + n100 + n50 + miss, n300 + n100 / 3 + n50 / 6
    return value / total if total else 1.0


def _name(name: str) -> str:
    name = " ".join(name.split())[:50]
    if not name:
        raise RoomError("The room needs a name.")
    return name


# --- all of them ----------------------------------------------------------


def _get(state: dict, send: Send) -> SharedRoom:
    room = rooms._rooms.get(SHARED + state["number"])
    if room is None:
        room = rooms._rooms[SHARED + state["number"]] = SharedRoom(state, send)
    return room


def by_number(number: int) -> SharedRoom | None:
    return rooms._rooms.get(SHARED + number)


async def _enter(user_id: int, state: dict, send: Send) -> list:
    room = _get(state, send)
    async with room.lock:
        # before the picture is applied, so the others hear about the player and the player does not
        await room.apply(state)
        if all(u.user_id != user_id for u in room.users) or room.ended is not None:
            raise RoomError("The room could not be joined.")
        if not room.data.playlist:
            await room.let_go(user_id)
            raise RoomError("This room plays a map which is not on TSG.")
        rooms._where[user_id] = room
        return room.snapshot()


async def join(user_id: int, room: SharedRoom, password: str, send: Send) -> list:
    return await _enter(user_id, await _ask(
        "room_join", user_id=user_id, room=room.number, password=password[:100],
    ), send)


async def create(user_id: int, wanted: MultiplayerRoom, send: Send) -> list:
    settings = wanted.settings
    if not wanted.playlist:
        raise RoomError("The room needs a map.")
    return await _enter(user_id, await _ask(
        "room_create", user_id=user_id, name=_name(settings.name), password=settings.password[:64],
        teams=settings.match_type == MatchType.TEAM_VERSUS, size=min(settings.max_participants or SLOTS, SLOTS),
        **_chosen(wanted.playlist[0]),
    ), send)


_applying: set[asyncio.Task] = set()


def on_picture(state: dict, send: Send) -> asyncio.Task:
    """In a task of its own: a map seen for the first time may take a while to describe."""
    room = _get(state, send)

    async def apply() -> None:
        try:
            async with room.lock:
                await room.apply(state)
        except Exception as e:  # noqa: BLE001 (the next picture has everything again)
            logger.exception("room %s: %s", room.id, e)

    task = asyncio.create_task(apply())
    _applying.add(task)
    task.add_done_callback(_applying.discard)
    return task


async def on_gone(number: int) -> None:
    room = by_number(number)
    if room is not None:
        async with room.lock:
            await room.finish()
        rooms._forget_if_empty(room)


async def reload(send: Send) -> None:
    """All rooms at once, after a restart of this server or of bancho."""
    answer = await bancho_data.write("room_list")
    open_now = {state["number"] for state in answer["rooms"]}
    for room in [r for r in rooms._rooms.values() if isinstance(r, SharedRoom)]:
        if room.number not in open_now:
            await on_gone(room.number)
    for state in answer["rooms"]:
        on_picture(state, send)
