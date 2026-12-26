"""A play in lazer: token, frames over the hub, score, saving in bancho."""

import base64

import msgpack
import pytest

from app.core.config import get_settings
from app.protocol.enums import HIT_RESULT_FROM_NAME
from app.protocol.models import FrameDataBundle
from app.protocol.models import SpectatorState
from app.protocol.serialization import pack_void_completion
from app.protocol.serialization import unpack_messages
from app.services import bancho_data
from app.services import maps
from app.services import replays
from app.services import submission
from tests.conftest import MAP
from tests.conftest import SCORE

MD5 = "9" * 32
MAP_ID = 5286388


def _state(mods: tuple[str, ...] = (), beatmap: int = MAP_ID) -> SpectatorState:
    return SpectatorState.from_msgpack([beatmap, 0, [[m, {}] for m in mods], 1, {}])


def _bundle(time: float, great: int, combo: int = 0, miss: int = 0) -> FrameDataBundle:
    statistics = {
        int(HIT_RESULT_FROM_NAME["great"]): great, int(HIT_RESULT_FROM_NAME["miss"]): miss,
    }
    header = [0, 1.0, combo, combo, statistics, [0.0, 0.0, 0, 0.0, 0.0], None, [], 0, []]
    return FrameDataBundle.from_msgpack([header, [[time - 16, 1.0, 2.0, 1], [time, 3.0, 4.0, 0]]])


@pytest.fixture(autouse=True)
def _no_recordings():
    replays._recordings.clear()
    yield
    replays._recordings.clear()


async def test_recording_waits_for_the_last_packet():
    import asyncio

    replays.begin(3, 7, _state())
    replays.add(3, 7, _bundle(100, 1))

    async def late():
        await asyncio.sleep(0.05)
        replays.add(3, 7, _bundle(300, 5))

    task = asyncio.create_task(late())
    recording = await replays.wait_for(3, 7, {"great": 5, "miss": 0}, timeout=2)
    await task
    assert recording.is_complete({"great": 5})
    assert [frame[0] for frame in recording.frames] == [84, 100, 284, 300]


async def test_recording_of_someone_else_is_not_found():
    replays.begin(3, 7, _state())
    assert await replays.wait_for(4, 7, {"great": 1}, timeout=0.05) is None


def test_reconnect_keeps_the_frames_and_a_new_play_drops_the_old_one():
    replays.begin(3, 7, _state())
    replays.add(3, 7, _bundle(100, 1))
    replays.begin(3, 7, _state())
    assert len(replays._recordings[3, 7].packets) == 1
    replays.begin(3, 8, _state())
    assert list(replays._recordings) == [(3, 8)]


def test_nothing_is_recorded_without_a_token():
    replays.begin(3, None, _state())
    replays.add(3, None, _bundle(100, 1))
    assert not replays._recordings


def test_played_time_skips_the_intro_and_counts_the_rate():
    frames = [[t, 0.0, 0.0, 0] for t in (0, 100, 200, 60_000, 60_100)]
    assert submission.played_seconds(frames, set()) == pytest.approx(0.3)
    assert submission.played_seconds(frames, {"DT"}) == pytest.approx(0.2)


def test_header_goes_to_spectators_in_the_format_of_the_client():
    header = _bundle(100, 1).to_msgpack()[0]
    assert len(header) == 11  # the last one only for the client of TSG
    assert isinstance(header[6][0], msgpack.Timestamp) and header[6][1] == 0
    assert msgpack.packb(header)


def test_void_completion():
    done, failed = pack_void_completion("1"), pack_void_completion("1", "no")
    assert msgpack.unpackb(done[1:]) == [3, {}, "1", 2]
    assert msgpack.unpackb(failed[1:]) == [3, {}, "1", 1, "no"]
    assert unpack_messages(done)[0]["type"] == 3


def test_mod_with_changed_settings_is_read():
    # as the client writes it: an array of 2, then 2 keys and 2 values
    def pack(value):
        return msgpack.packb(value)

    settings = b"\x92" + b"".join(map(pack, ("circle_size", 4.5, "extended", True)))
    mods = b"\x92" + b"\x92" + pack("HD") + b"\x90" + b"\x92" + pack("DA") + settings
    state = b"\x95" + pack(MAP_ID) + pack(0) + mods + pack(1) + pack({3: 10})
    message = b"\x95" + pack(1) + pack({}) + pack("1") + pack("BeginPlaySessionV2")
    message += b"\x92" + pack(7) + state
    after = pack([6])
    data = b"".join(bytes([len(part)]) + part for part in (message, after))

    first, second = unpack_messages(data)
    assert second["type"] == 6
    token, read = first["arguments"]
    assert token == 7
    parsed = SpectatorState.from_msgpack(read)
    assert [mod.acronym for mod in parsed.mods] == ["HD", "DA"]
    assert parsed.mods[1].settings == {"circle_size": 4.5, "extended": True}
    assert parsed.maximum_statistics


async def test_server_pings_while_the_client_only_sends(monkeypatch):
    import asyncio

    from app.api.hubs import base

    monkeypatch.setattr(base, "PING_INTERVAL", 0.05)

    class Socket:
        def __init__(self) -> None:
            self.left, self.sent = 40, []

        async def receive(self):
            await asyncio.sleep(0.01)
            self.left -= 1
            if not self.left:
                return {"type": "websocket.disconnect"}
            frame = msgpack.packb([1, {}, None, "SendFrameDataV2", []])
            return {"type": "websocket.receive", "bytes": bytes([len(frame)]) + frame}

        async def send_bytes(self, data):
            self.sent.append(data)

    async def handler(parsed):
        return None

    socket = Socket()
    await base.run_message_loop(socket, True, handler)
    assert len(socket.sent) >= 4
    assert unpack_messages(socket.sent[0])[0]["type"] == 6


def test_lost_connection_is_noted():
    replays.begin(3, 7, _state())
    for time, hits in ((200, 1), (400, 2), (3800, 12), (4000, 13), (9000, 13)):
        replays.add(3, 7, _bundle(time, hits))
    assert submission.lost_parts(replays._recordings[3, 7]) == 1


def _arrivals(real: float, seconds: int = 60, pause_at: float | None = None):
    """Packets of a play that goes with the given speed, with delays of a poor connection."""
    wall = song = 0.0
    found = []
    for i in range(seconds * 5):
        delay = (i * 7 % 11) * 0.02
        found.append([wall + delay, song])
        wall += 0.2
        song += 200 * real
        if pause_at is not None and wall >= pause_at:
            wall, pause_at = wall + 30, None
    return found


def test_pace_of_a_play():
    from app.api.v2.schemas import ModResponse

    assert submission.pace(_arrivals(1.0), 1.0) == pytest.approx(1, abs=0.01)
    assert submission.pace(_arrivals(1.5, pause_at=20), 1.5) == pytest.approx(1, abs=0.01)
    # says DT, but the whole game is slowed down to 75%
    assert submission.pace(_arrivals(1.125), 1.5) == pytest.approx(0.75, abs=0.01)
    assert submission.pace(_arrivals(1.0, seconds=8), 1.0) is None  # too short to say
    assert submission.steady_rate([ModResponse(acronym="WU")]) is None
    assert submission.steady_rate([ModResponse(acronym="DT")]) == 1.5


# --- the whole way --------------------------------------------------------


async def _login(client) -> dict[str, str]:
    answer = await client.post(
        "/oauth/token",
        data={
            "grant_type": "password", "username": "Player One", "password": "secret",
            "client_id": "5", "client_secret": "change-me", "scope": "*",
        },
    )
    return {"Authorization": f"Bearer {answer.json()['access_token']}"}


@pytest.fixture
def server(monkeypatch, fake_data):
    """Scores turned on, the rules service and bancho replaced."""
    from app.core.config import get_settings

    sent: dict = {"submitted": [], "converted": []}
    monkeypatch.setattr(get_settings(), "scores_enabled", True)

    async def lookup(map_id=None, checksum=None):
        return {"id": MAP_ID} if checksum == MD5 else None

    async def map_file(md5):
        return {"id": MAP_ID, "status": 2, "mode": 0, "osu": ""} if md5 == MD5 else None

    async def convert(payload):
        sent["converted"].append(payload)
        return {
            "refused": sent.get("refuse"), "ranked": True, "speed": None, "score": 1000, "mods": 0, "n300": 5, "n100": 0,
            "n50": 0, "ngeki": 1, "nkatu": 0, "nmiss": 0, "max_combo": 5, "perfect": True,
            "grade": "X", "guessed": 0, "classic": False,
            "osr": base64.b64encode(b"osr").decode(), "frames": base64.b64encode(b"f").decode(),
        }

    async def submit(payload):
        sent["submitted"].append(payload)
        return {**bancho_data.score({**SCORE, **MAP}, MAP_ID), "position": 1}

    monkeypatch.setattr(maps, "lookup", lookup)
    monkeypatch.setattr(bancho_data, "map_file", map_file)
    monkeypatch.setattr(bancho_data, "submit", submit)
    monkeypatch.setattr(submission, "_convert", convert)
    monkeypatch.setattr(submission, "_keep_osr", lambda *_: None)
    return sent


BODY = {
    "accuracy": 1.0, "max_combo": 5, "mods": [], "passed": True, "rank": "X",
    "statistics": {"great": 5}, "maximum_statistics": {"great": 5}, "total_score": 1_000_000,
}


async def _token(client, headers, md5: str = MD5):
    return await client.post(
        f"/api/v2/beatmaps/{MAP_ID}/solo/scores",
        data={"beatmap_hash": md5, "ruleset_id": 0, "version_hash": "b" * 32}, headers=headers,
    )


async def test_score_is_saved_once(client, server):
    headers = await _login(client)
    token = (await _token(client, headers)).json()["id"]
    replays.begin(3, token, _state())
    replays.add(3, token, _bundle(100, 5, combo=5))
    url = f"/api/v2/beatmaps/{MAP_ID}/solo/scores/{token}"

    first = await client.put(url, json=BODY, headers=headers)
    assert first.status_code == 200
    assert first.json()["id"] == SCORE["id"] and first.json()["position"] == 1
    assert server["submitted"][0]["user_id"] == 3
    assert server["submitted"][0]["replay"]
    assert server["submitted"][0]["lazer"]["client"] == "b" * 32

    again = await client.put(url, json=BODY, headers=headers)
    assert again.status_code == 409
    assert len(server["submitted"]) == 1


@pytest.mark.parametrize("program", [3, 4])
async def test_duels_of_the_program_stay_off_its_profile(client, server, monkeypatch, program):
    told = []

    async def score_saved(user_id, beatmap_id, *_, **more):
        told.append((user_id, beatmap_id, _[-1], more["max_combo"]))

    monkeypatch.setattr("app.api.v2.scores.duels.score_saved", score_saved)
    monkeypatch.setattr("app.api.v2.scores.duels.program_id", lambda: program)
    headers = await _login(client)
    token = (await _token(client, headers)).json()["id"]
    replays.begin(3, token, _state())
    replays.add(3, token, _bundle(100, 5, combo=5))
    url = f"/api/v2/beatmaps/{MAP_ID}/solo/scores/{token}?duel=true"
    assert (await client.put(url, json=BODY, headers=headers)).status_code == 200
    # a player cannot hide a play this way
    assert len(server["submitted"]) == (0 if program == 3 else 1)
    assert told == [(3, MAP_ID, None if program == 3 else SCORE["id"], BODY["max_combo"])]
    assert (await client.put(url, json=BODY, headers=headers)).status_code == 409


@pytest.mark.parametrize(
    ("mods", "cheat"),
    [
        ([{"acronym": "HD"}], False),
        ([{"acronym": "HD"}, {"acronym": "HDR"}], True),
        ([{"acronym": "NC"}, {"acronym": "TW"}], True),
        ([{"acronym": "TW", "settings": {"speed_change": 0.6}}, {"acronym": "RX"}], True),
        ([{"acronym": "SSC"}], True),
        ([{"acronym": "ADC"}], True),
        ([{"acronym": "CAS"}], True),
        ([{"acronym": "CGD"}], True),
        ([{"acronym": "TW", "settings": {"speed_change": 5}}], None),
        ([{"acronym": "TW", "settings": {"speed_change": "x"}}], None),
    ],
)
async def test_cheats_are_marked(client, server, mods, cheat):
    headers = await _login(client)
    token = (await _token(client, headers)).json()["id"]
    replays.begin(3, token, _state(tuple(mod["acronym"] for mod in mods)))
    replays.add(3, token, _bundle(100, 5, combo=5))
    answer = await client.put(
        f"/api/v2/beatmaps/{MAP_ID}/solo/scores/{token}", json=BODY | {"mods": mods}, headers=headers,
    )
    if cheat is None:
        assert answer.status_code == 422 and "Timewarp" in answer.json()["error"]
        assert server["submitted"] == []
        return
    (sent,) = server["submitted"]
    assert sent["cheat"] is cheat and sent["speed"] is None  # timewarp is not for pp
    assert sent["lazer"]["mods"] == mods  # with the settings, to show on the score


def test_speed_of_a_play():
    from app.api.v2.schemas import ModResponse

    def speed(*mods):
        return submission.play_speed([ModResponse(acronym=a, settings=s) for a, s in mods])

    assert speed(("NC", {})) is None  # the usual one
    assert speed(("NC", {"speed_change": 1.25})) == 1.25
    assert speed(("NC", {"speed_change": 1.25}), ("TW", {})) == 1.0
    assert speed(("WU", {})) == 2.0


def test_timewarp_decides_how_long_a_play_took():
    frames = [[t, 0.0, 0.0, 0] for t in (0, 100, 200)]
    assert submission.played_seconds(frames, {"NC", "TW"}, 0.5) == pytest.approx(0.4)


async def test_test_mode_counts_but_saves_nothing(client, server, monkeypatch, tmp_path):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "scores_enabled", False)
    monkeypatch.setattr(get_settings(), "scores_test", True)
    monkeypatch.setattr(get_settings(), "replays_path", str(tmp_path))
    headers = await _login(client)
    token = (await _token(client, headers)).json()["id"]
    replays.begin(3, token, _state())
    replays.add(3, token, _bundle(100, 5))
    answer = await client.put(
        f"/api/v2/beatmaps/{MAP_ID}/solo/scores/{token}", json=BODY, headers=headers,
    )
    assert answer.status_code == 422 and "1,000" in answer.json()["error"]
    assert server["submitted"] == []
    assert (tmp_path / "test" / f"{token}.osr").read_bytes() == b"osr"


async def test_failed_play_goes_without_a_replay(client, server):
    headers = await _login(client)
    token = (await _token(client, headers)).json()["id"]
    replays.begin(3, token, _state())
    replays.add(3, token, _bundle(100, 5))
    answer = await client.put(
        f"/api/v2/beatmaps/{MAP_ID}/solo/scores/{token}",
        json={**BODY, "passed": False, "rank": "F"}, headers=headers,
    )
    assert answer.status_code == 200
    assert server["submitted"][0]["grade"] == "F" and server["submitted"][0]["replay"] is None


@pytest.mark.parametrize(
    ("state", "body", "refuse"),
    [
        (None, {}, None),  # nothing recorded
        (_state(beatmap=1), {}, None),  # recorded on another map
        (_state(("HD",)), {}, None),  # recorded with other mods
        (_state(), {}, "the replay is not complete"),
    ],
)
async def test_refused_scores_reach_nobody(client, server, monkeypatch, state, body, refuse):
    async def quick(user_id, token, statistics, timeout=0.0):
        return replays._recordings.get((user_id, token))

    monkeypatch.setattr(replays, "wait_for", quick)
    server["refuse"] = refuse
    headers = await _login(client)
    token = (await _token(client, headers)).json()["id"]
    if state is not None:
        replays.begin(3, token, state)
        replays.add(3, token, _bundle(100, 5))
    answer = await client.put(
        f"/api/v2/beatmaps/{MAP_ID}/solo/scores/{token}", json=BODY | body, headers=headers,
    )
    assert answer.status_code == 422
    assert answer.json()["error"]
    assert server["submitted"] == []


async def test_replay_longer_than_the_play_is_refused(client, server):
    headers = await _login(client)
    token = (await _token(client, headers)).json()["id"]
    replays.begin(3, token, _state())
    for i in range(1, 200):
        replays.add(3, token, _bundle(i * 200, 5))
    answer = await client.put(
        f"/api/v2/beatmaps/{MAP_ID}/solo/scores/{token}", json=BODY, headers=headers,
    )
    assert answer.status_code == 422 and "shorter" in answer.json()["error"]


async def test_no_token_for_another_version_of_a_map(client, server):
    headers = await _login(client)
    assert (await _token(client, headers, "8" * 32)).status_code == 422


# --- maps uploaded to this server -----------------------------------------


async def test_download_leads_to_the_address_of_stable(client, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "map_download_url", "https://c.example.com/d/")
    for query, end in (("", "39804"), ("?noVideo=1", "39804n")):
        answer = await client.get(f"/api/v2/beatmapsets/39804/download{query}")
        assert answer.status_code == 302
        assert answer.headers["location"] == f"https://c.example.com/d/{end}"


async def test_own_sets_are_in_the_browser_and_have_a_page(client, monkeypatch):
    rows = [
        {**MAP, "map_status": 2, "set_id": 1073741824, "map_id": 1073741824 + i, "version": str(i)}
        for i in range(2)
    ]

    async def lazer(path, **payload):
        return {"maps": rows} if path == "bss_maps" else {}

    async def mirror(url, **params):
        return [{"id": 1, "beatmaps": []}] if url.endswith("/search") else None

    monkeypatch.setattr(bancho_data, "_lazer", lazer)
    monkeypatch.setattr(maps, "_mirror", mirror)

    page = (await client.get("/api/v2/beatmapsets/1073741824")).json()
    assert page["status"] == "ranked" and len(page["beatmaps"]) == 2

    async def ids(**kwargs):
        found = await maps.search(
            **{"query": None, "mode": None, "category": "any", "sort": "", "page": 1} | kwargs,
        )
        return [entry["id"] for entry in found["beatmapsets"]]

    assert await ids() == [1073741824, 1]
    assert await ids(category="loved") == [1]
    assert await ids(page=2) == [1]


async def test_play_goes_on_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "replays_path", str(tmp_path))
    assert replays.save_for_restart() == 0 and replays.load_after_restart() == 0
    replays.begin(3, 7, _state())
    replays.add(3, 7, _bundle(100, 1))
    before = replays._recordings[3, 7]
    before.client = "a" * 32
    assert replays.save_for_restart() == 1
    replays._recordings.clear()
    assert replays.load_after_restart() == 1
    assert not list(tmp_path.iterdir())  # used once
    after = replays._recordings[3, 7]
    assert (after.frames, after.packets, after.mods) == (before.frames, before.packets, before.mods)
    assert (after.arrivals, after.client) == (before.arrivals, before.client)
    assert abs(after.started - before.started) < 5
    # the client says "begin" again and sends the rest
    replays.begin(3, 7, _state())
    replays.add(3, 7, _bundle(300, 5))
    recording = await replays.wait_for(3, 7, {"great": 5, "miss": 0}, timeout=1)
    assert len(recording.packets) == 2 and submission.lost_parts(recording) == 0


def test_damaged_file_from_before_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "replays_path", str(tmp_path))
    (tmp_path / "in-progress.json").write_text('{"saved": 1, "plays": [{}]}')
    assert replays.load_after_restart() == 0 and not list(tmp_path.iterdir())
