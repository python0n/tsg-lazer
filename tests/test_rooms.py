"""Multiplayer rooms without the network: what everybody inside is told and when."""

import pytest

from app.protocol.enums import MatchType
from app.protocol.enums import MultiplayerRoomState as RoomState
from app.protocol.enums import MultiplayerUserState as State
from app.protocol.enums import QueueMode
from app.protocol.models import APIMod
from app.protocol.models import MultiplayerPlaylistItem as Item
from app.protocol.models import MultiplayerRoom
from app.protocol.models import MultiplayerRoomSettings as Settings
from app.protocol.serialization import pack_completion
from app.services import rooms


class Games:
    """What the games of players were told."""

    def __init__(self):
        self.told = []

    async def send(self, user_id, target, arguments):
        self.told.append((user_id, target, arguments))

    def of(self, user_id, target=None):
        return [(t, a) if target is None else a for u, t, a in self.told if u == user_id and target in (None, t)]


@pytest.fixture
def games():
    for known in (rooms._rooms, rooms._where, rooms._ended):
        known.clear()
    return Games()


def _wanted(count=1, **settings) -> MultiplayerRoom:
    return MultiplayerRoom(settings=Settings(name="  Pokój   testowy ", **settings), playlist=[
        Item(beatmap_id=75 + i, beatmap_checksum="a" * 32, allowed_mods=[APIMod("HD")]) for i in range(count)
    ])


async def _change(user_id, state):
    room = rooms.must_be_in(user_id)
    async with room.lock:
        await room.change_state(user_id, state)


async def _play(room, *players, finish=True):
    for player in players:
        await _change(player, State.READY)
    async with room.lock:
        await room.start(room.data.host.user_id)
    for player in players:
        await _change(player, State.LOADED)
    for player in players:
        await _change(player, State.READY_FOR_GAMEPLAY)
    if finish:
        for player in players:
            await _change(player, State.FINISHED_PLAY)


async def test_match(games):
    snapshot = await rooms.create(1, _wanted(), games.send)
    assert pack_completion("1", snapshot)
    room = rooms.room_of(1)
    assert room.settings.name == "Pokój testowy"
    await rooms.join(2, room.id, "")
    assert games.of(1, "UserJoined")[0][0].user_id == 2

    first = room.current.id
    await _play(room, 1, 2, finish=False)
    assert room.data.state == RoomState.PLAYING
    assert len(games.of(1, "LoadRequested")) == len(games.of(2, "GameplayStarted")) == 1
    await _change(1, State.FINISHED_PLAY)
    assert not games.of(1, "ResultsReady")
    await _change(2, State.FINISHED_PLAY)
    assert games.of(1, "ResultsReady") and games.of(2, "ResultsReady")
    assert {u.state for u in room.users} == {State.RESULTS}
    # the host picks maps, so the same one waits again
    assert room.settings.playlist_item_id != first
    assert room.current.beatmap_id == 75 and not room.current.expired
    assert not room.countdowns


async def test_leaving(games):
    await rooms.create(1, _wanted(), games.send)
    room = rooms.room_of(1)
    await rooms.join(2, room.id, "")
    await _play(room, 1, 2, finish=False)
    await rooms.leave(1)
    assert games.of(2, "HostChanged") == [[2]]
    await _change(2, State.FINISHED_PLAY)
    assert games.of(2, "ResultsReady")
    await rooms.leave(2)
    assert not rooms.open_rooms()
    with pytest.raises(rooms.RoomError):
        await rooms.join(3, room.id, "")


async def test_host_rules(games):
    await rooms.create(1, _wanted(password="x", max_participants=2), games.send)
    room = rooms.room_of(1)
    with pytest.raises(rooms.RoomError, match="Invalid password"):
        await rooms.join(2, room.id, "y")
    await rooms.join(2, room.id, "x")
    assert room.slots == [1, 2]
    with pytest.raises(rooms.RoomError, match="full"):
        await rooms.join(3, room.id, "x")
    with pytest.raises(rooms.RoomError):
        await rooms.kick(2, 1)
    async with room.lock:
        with pytest.raises(rooms.RoomError):
            await room.add_item(2, Item(beatmap_id=80))
        with pytest.raises(rooms.RoomError):
            await room.start(1)  # nobody is ready
    await rooms.kick(1, 2)
    assert games.of(2, "UserKicked") and rooms.room_of(2) is None and room.slots == [1, None]


async def test_queue(games):
    await rooms.create(1, _wanted(2, queue_mode=QueueMode.ALL_PLAYERS_ROUND_ROBIN), games.send)
    room = rooms.room_of(1)
    await rooms.join(2, room.id, "")
    async with room.lock:
        await room.add_item(2, Item(beatmap_id=90))
    order = [i.beatmap_id for i in room._waiting()]
    assert order == [75, 90, 76]  # everybody in turn
    await _play(room, 1, 2)
    assert room.current.beatmap_id == 90
    for player in (1, 2):
        await _change(player, State.IDLE)
    await _play(room, 1, 2)
    for player in (1, 2):
        await _change(player, State.IDLE)
    await _play(room, 1, 2)
    assert room.current.expired
    for player in (1, 2):
        await _change(player, State.IDLE)
    with pytest.raises(rooms.RoomError, match="Everything"):
        await _change(1, State.READY)
    async with room.lock:
        await room.add_item(2, Item(beatmap_id=91))
    assert room.current.beatmap_id == 91


async def test_teams_mods_and_skipping(games):
    await rooms.create(1, _wanted(), games.send)
    room = rooms.room_of(1)
    await rooms.join(2, room.id, "")
    async with room.lock:
        await room.change_settings(1, Settings(name="a", match_type=MatchType.TEAM_VERSUS))
        assert [u.match_state for u in room.users] == [[0, [0]], [0, [1]]]
        await room.request(2, 0, [0])
        assert room.user(2).match_state == [0, [0]]
        await room.request(1, 5, [True])
        with pytest.raises(rooms.RoomError):
            await room.request(2, 0, [1])
        await room.change_mods(2, [APIMod("HD"), APIMod("DT")])
        assert [m.acronym for m in room.user(2).mods] == ["HD"]
        with pytest.raises(rooms.RoomError):
            await room.change_style(2, 80, None)
    assert pack_completion("1", room.snapshot())
    await _play(room, 1, 2, finish=False)
    async with room.lock:
        await room.vote_to_skip(1)
        assert not games.of(1, "VoteToSkipIntroPassed")
        await room.vote_to_skip(2)
    assert games.of(1, "VoteToSkipIntroPassed")

    room.add_score(room.current.id, 1, {"id": 1}, [APIMod("DT")])
    assert not room.scores  # Double Time was not allowed
    room.add_score(room.current.id, 1, {"id": 1}, [APIMod("HD")])
    assert room.scores[room.current.id] == {1: {"id": 1}}


async def test_countdown(games, monkeypatch):
    import asyncio
    from datetime import timedelta

    monkeypatch.setattr(rooms, "LOAD_TIMEOUT", 0.05)
    await rooms.create(1, _wanted(auto_start_duration=timedelta(seconds=0.05)), games.send)
    room = rooms.room_of(1)
    await rooms.join(2, room.id, "")
    await _change(1, State.READY)
    await _change(2, State.READY)
    assert room.countdowns
    await asyncio.sleep(0.07)
    assert room.data.state == RoomState.WAITING_FOR_LOAD
    await _change(1, State.LOADED)
    await asyncio.sleep(0.07)
    # the second player did not make it
    assert (room.user(1).state, room.user(2).state) == (State.PLAYING, State.IDLE)
    assert games.of(2, "GameplayAborted") == [[0]]
    await rooms.leave(1)
    await rooms.leave(2)


async def test_history(games, monkeypatch):
    import asyncio

    from app.services import bancho_data
    from app.services.bancho import BanchoUnavailable
    from app.services import match_history

    sent, broken = [], [True]

    async def write(path, **payload):
        if broken:
            broken.pop()
            raise BanchoUnavailable
        sent.append((path, payload))
        return {"match_id": 7, "game_id": 70 + len(sent)}

    monkeypatch.setattr(bancho_data, "write", write)
    monkeypatch.setattr(match_history, "PAUSES", (0.001,))
    await rooms.create(1, _wanted(match_type=MatchType.TEAM_VERSUS), games.send, keep_history=True)
    room = rooms.room_of(1)
    await rooms.join(2, room.id, "")
    await _play(room, 1, 2, finish=False)
    for player in (1, 2):
        room.add_score(room.current.id, player, {"id": 100 + player}, [])
        await _change(player, State.FINISHED_PLAY)
    await rooms.leave(1)
    await rooms.leave(2)
    await asyncio.wait_for(room.history._task, 2)
    assert [p for p, _ in sent] == [
        "match_open", "match_event", "match_event", "match_game", "match_game_end",
        "match_event", "match_event", "match_event", "match_close",
    ]
    game, end = sent[3][1], sent[4][1]
    assert (game["match_id"], game["map_id"], game["team_type"]) == (7, 75, 2)
    assert end == {"game_id": 74, "scores": [
        {"user_id": 1, "score_id": 101, "team": 2}, {"user_id": 2, "score_id": 102, "team": 1},
    ]}
