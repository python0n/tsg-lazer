"""Rooms of stable in lazer: pictures from bancho become events of the lazer client."""

import asyncio
from types import SimpleNamespace

import pytest

from app.protocol.enums import DownloadState
from app.protocol.enums import MatchType
from app.protocol.enums import MultiplayerRoomState as RoomState
from app.protocol.enums import MultiplayerUserState as State
from app.protocol.models import APIMod
from app.protocol.models import BeatmapAvailability
from app.protocol.models import FrameDataBundle
from app.protocol.models import FrameHeader
from app.protocol.models import MultiplayerPlaylistItem as Item
from app.protocol.serialization import pack_completion
from app.services import bancho_data
from app.services import maps
from app.services import rooms
from app.services import shared_rooms

OPEN, LOCKED, NOT_READY, READY, PLAYING, COMPLETE = 1, 2, 4, 8, 32, 64


class Bancho:
    """One room as bancho keeps it; player 1 is in stable, others in lazer."""

    def __init__(self):
        self.told, self.asked, self.revision = [], [], 0
        self.room = {
            "number": 7, "name": "pokoj", "password": "", "host": 1, "creator": 1, "choosing": False,
            "map_id": 75, "mode": 0, "mods": 0, "freemods": True, "teams": 0, "condition": 0,
            "in_progress": False, "locked": False, "finished": 0, "results": [], "skip": False,
            "slots": [self.slot() for _ in range(16)],
        }
        self.sit(0, 1, lazer=False)

    @staticmethod
    def slot(status=OPEN):
        return {"status": status, "user_id": 0, "lazer": False, "team": 0, "mods": 0,
                "loaded": False, "skipped": False}

    def sit(self, place, user_id, lazer=True):
        self.room["slots"][place] |= {"status": NOT_READY, "user_id": user_id, "lazer": lazer}

    def of(self, user_id):
        return next(s for s in self.room["slots"] if s["user_id"] == user_id)

    def picture(self):
        self.revision += 1
        return {**self.room, "revision": self.revision, "slots": [dict(s) for s in self.room["slots"]]}

    async def changed(self):
        await shared_rooms.on_picture(self.picture(), self.send)

    async def send(self, user_id, target, arguments):
        self.told.append((user_id, target, arguments))

    def heard(self, user_id, target):
        return [a for u, t, a in self.told if u == user_id and t == target]

    async def write(self, path, **p):
        self.asked.append((path, p))
        if path == "room_join":
            if p["password"] != self.room["password"]:
                return {"refused": "Invalid password"}
            self.sit(next(n for n, s in enumerate(self.room["slots"]) if s["status"] == OPEN), p["user_id"])
        elif path == "room_do":
            slot, action = self.of(p["user_id"]), p["action"]
            if action == "leave":
                slot |= self.slot()
            elif action in ("ready", "not_ready"):
                slot["status"] = READY if action == "ready" else NOT_READY
            elif action == "mods":
                slot["mods"] = p["value"]
            elif action == "slot":
                self.room["slots"][p["value"]] |= {k: slot[k] for k in ("status", "user_id", "lazer")}
                slot |= self.slot()
            elif action == "loaded":
                slot["loaded"] = True
            elif action == "finished":
                slot["status"] = COMPLETE
                self.over()
        elif path == "room_frame":
            return {}
        return {"room": self.picture()}

    def over(self):
        if any(s["status"] == PLAYING for s in self.room["slots"]):
            return
        row = {"score": 5000, "max_combo": 9, "n300": 9, "n100": 0, "n50": 0, "ngeki": 0, "nkatu": 0,
               "nmiss": 0, "acc": 100.0, "mods": 0, "passed": True, "grade": "X", "team": 0}
        done = [s for s in self.room["slots"] if s["status"] == COMPLETE]
        self.room |= {"in_progress": False, "finished": self.room["finished"] + 1,
                      "results": [{**row, "user_id": s["user_id"]} for s in done]}
        for slot in done:
            slot["status"] = NOT_READY


@pytest.fixture
def bancho(monkeypatch):
    for known in (rooms._rooms, rooms._where, rooms._ended, rooms._maps):
        known.clear()
    fake = Bancho()

    async def lookup(map_id):
        return {"id": map_id, "checksum": "a" * 32, "difficulty_rating": 3.5} if map_id < 1000 else None

    async def users(ids, mode=None):
        return [{"id": i, "username": str(i)} for i in ids]

    monkeypatch.setattr(bancho_data, "write", fake.write)
    monkeypatch.setattr(bancho_data, "users", users)
    monkeypatch.setattr(maps, "lookup", lookup)
    return fake


async def _join(bancho, *players):
    await bancho.changed()
    room = shared_rooms.by_number(7)
    for player in players:
        assert pack_completion("1", await shared_rooms.join(player, room, bancho.room["password"], bancho.send))
    return room


async def _change(room, user_id, state):
    async with room.lock:
        await room.change_state(user_id, state)


async def test_joining(bancho):
    bancho.room["password"] = "x"
    await bancho.changed()
    room = shared_rooms.by_number(7)
    assert rooms.open_rooms() == [room]
    with pytest.raises(rooms.RoomError, match="Invalid password"):
        await shared_rooms.join(2, room, "", bancho.send)
    await _join(bancho, 2, 3)
    assert [u.user_id for u in room.users] == [1, 2, 3]
    assert [a[0].user_id for a in bancho.heard(2, "UserJoined")] == [3]
    assert not bancho.heard(3, "UserJoined") and not bancho.heard(1, "UserJoined")
    assert room.slots[:4] == [1, 2, 3, None] and room.data.host.user_id == 1

    await rooms.leave(2)
    assert [a[0].user_id for a in bancho.heard(3, "UserLeft")] == [2]
    assert rooms.room_of(2) is None and rooms.open_rooms() == [room]
    # kicked by somebody in stable
    bancho.of(3).update(Bancho.slot(LOCKED))
    await bancho.changed()
    assert bancho.heard(3, "UserKicked") and rooms.room_of(3) is None
    assert room.settings.max_participants == 15


async def test_old_pictures(bancho):
    await bancho.changed()
    old = bancho.picture()
    room = await _join(bancho, 2)
    await shared_rooms.on_picture(old, bancho.send)
    assert len(room.users) == 2 and rooms.room_of(2) is room


async def test_settings_and_map(bancho):
    room = await _join(bancho, 2)
    first = room.current.id
    bancho.room |= {"name": "nowa", "teams": 2, "map_id": 76, "mods": 64}
    bancho.of(1)["team"], bancho.of(2)["team"] = 1, 2
    await bancho.changed()
    assert room.settings.name == "nowa" and room.settings.match_type == MatchType.TEAM_VERSUS
    assert room.user(1).match_state == [0, [1]] and room.user(2).match_state == [0, [0]]
    # another map is still the same place on the playlist
    assert room.current.beatmap_id == 76 and room.current.id == first
    assert [m.acronym for m in room.current.required_mods] == ["DT"]
    # a map which only the host has does not take the last one away
    bancho.room["map_id"] = 5000
    await bancho.changed()
    assert room.current.beatmap_id == 76
    told = len(bancho.told)
    await bancho.changed()
    assert len(bancho.told) == told  # the same picture is no news


async def test_player_of_lazer(bancho):
    room = await _join(bancho, 2)
    await _change(room, 2, State.READY)
    assert room.user(2).state == State.READY
    await _change(room, 2, State.IDLE)
    async with room.lock:
        await room.change_mods(2, [APIMod("HD"), APIMod("CL"), APIMod("DT")])
        assert [m.acronym for m in room.user(2).mods] == ["HD", "CL"]
        assert bancho.of(2)["mods"] == 8
        await room.request(2, 7, [5])
        assert room.slots[5] == 2
        await room.availability(2, BeatmapAvailability(DownloadState.NOT_DOWNLOADED))
    assert bancho.asked[-1][1]["action"] == "no_map"
    with pytest.raises(rooms.RoomError, match="host"):
        async with room.lock:
            await room.start(2)
    with pytest.raises(rooms.RoomError, match="Freestyle"):
        shared_rooms._chosen(Item(beatmap_id=75, freestyle=True))
    with pytest.raises(rooms.RoomError, match="DT"):
        shared_rooms._chosen(Item(beatmap_id=75, required_mods=[APIMod("DT", {"speed_change": 1.3})]))
    assert shared_rooms._chosen(Item(beatmap_id=75, required_mods=[APIMod("NC")]))["mods"] == 64 | 512


async def test_game(bancho):
    room = await _join(bancho, 2)
    await _change(room, 2, State.READY)
    first = room.current.id
    bancho.room["in_progress"] = True
    bancho.of(1)["status"] = bancho.of(2)["status"] = PLAYING
    await bancho.changed()
    assert room.data.state == RoomState.WAITING_FOR_LOAD
    assert len(bancho.heard(2, "LoadRequested")) == 1
    await _change(room, 2, State.LOADED)
    await _change(room, 2, State.READY_FOR_GAMEPLAY)
    assert not bancho.heard(2, "GameplayStarted")  # stable is still loading
    bancho.of(1)["loaded"] = True
    await bancho.changed()
    assert len(bancho.heard(2, "GameplayStarted")) == 1 and room.data.state == RoomState.PLAYING
    bancho.of(1)["skipped"] = True
    await bancho.changed()
    assert bancho.heard(2, "UserVotedToSkipIntro") == [[1, True]]

    await _change(room, 2, State.FINISHED_PLAY)
    assert not bancho.heard(2, "ResultsReady")
    bancho.of(1)["status"] = COMPLETE
    bancho.over()
    await bancho.changed()
    assert bancho.heard(2, "ResultsReady") and room.data.state == RoomState.OPEN
    assert room.user(2).state == State.RESULTS and room.user(1).state == State.IDLE
    assert room.scores[first][1]["total_score"] == 5000 and 2 not in room.scores[first]
    assert room.current.id != first and not room.current.expired
    await _change(room, 2, State.IDLE)
    await _change(room, 2, State.READY)


async def test_stopped_game(bancho):
    room = await _join(bancho, 2)
    bancho.room["in_progress"] = True
    bancho.of(1)["status"] = bancho.of(2)["status"] = PLAYING
    await bancho.changed()
    bancho.room["in_progress"] = False
    bancho.of(1)["status"] = bancho.of(2)["status"] = NOT_READY
    await bancho.changed()
    assert bancho.heard(2, "GameplayAborted") == [[rooms.ABORTED_BY_HOST]]
    assert not bancho.heard(2, "ResultsReady") and room.user(2).state == State.IDLE
    await asyncio.sleep(0)
    assert room._loading.cancelled()


async def test_end_of_room(bancho):
    room = await _join(bancho, 2)
    await shared_rooms.on_gone(7)
    assert bancho.heard(2, "UserKicked") and rooms.room_of(2) is None and not rooms.open_rooms()
    assert room.data.state == RoomState.CLOSED


async def test_failing(bancho):
    """Health and failing get to stable at once, and the play goes on."""
    bancho.sit(1, 3)
    room = await _join(bancho, 2)
    room.data.state = RoomState.PLAYING

    def frame(health=None, failed=False):
        return FrameDataBundle(header=FrameHeader(total_score=100, health=health, failed=failed), frames=[])

    def sent():
        return [p["score"]["hp"] for path, p in bancho.asked if path == "room_frame"]

    await room.lazer_frame(2, frame())
    assert sent() == [200]  # an older client
    room._frames.clear()
    await room.lazer_frame(2, frame(0.5))
    await room.lazer_frame(2, frame(0.4))
    assert sent() == [200, 100]  # not that often
    await room.lazer_frame(2, frame(0.0, failed=True))
    assert sent() == [200, 100, 0]
    room._frames.clear()
    await room.lazer_frame(2, frame(0.0, failed=True))
    await room.failed(2)  # also with the score
    assert sent() == [200, 100, 0, 0]
    assert [p["action"] for path, p in bancho.asked if path == "room_do"].count("failed") == 1


async def test_invite_of_stable_to_a_room_of_lazer(monkeypatch):
    from app.services import chat

    told, asked = [], []
    refused = {}

    async def write(path, **p):
        asked.append((path, p))
        return refused or {"message": {
            "id": 5, "action": False, "text": "only TSG Lazer",
            "sender": {"id": 1, "name": "BanchoBot", "country": "xx", "priv": 1},
        }}

    async def deliver(user_id, event):
        told.append((user_id, event["data"]["messages"][0]["content"]))

    monkeypatch.setattr(bancho_data, "write", write)
    room = SimpleNamespace(
        settings=SimpleNamespace(name="x"), data=SimpleNamespace(channel_id=9), messages=[],
        users=[SimpleNamespace(user_id=2), SimpleNamespace(user_id=4)],
    )
    assert await chat.invite_from_stable(room, 2, 3, deliver) is None
    assert asked == [("invite_only_lazer", {"user_id": 2, "target_id": 3, "name": "x"})]
    assert told == [(2, "only TSG Lazer"), (4, "only TSG Lazer")] and len(room.messages) == 1
    refused["refused"] = "This player is not online."
    assert await chat.invite_from_stable(room, 2, 3, deliver) == "This player is not online."
    assert len(told) == 2


def test_health_in_frames():
    old = FrameHeader(total_score=1).to_msgpack()
    assert FrameHeader.from_msgpack(old).hp == 200
    assert FrameHeader.from_msgpack([*old, 0.25, False]).hp == 50
    assert FrameHeader.from_msgpack([*old, 0.25, True]).hp == 0
