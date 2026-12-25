"""Chat, uploading maps and watching plays: what goes between bancho and the client."""

import json

import httpx
import pytest

from app.protocol.enums import ReplayButtonState
from app.protocol.enums import SpectatedUserState
from app.protocol.models import APIMod
from app.protocol.models import FrameDataBundle
from app.protocol.models import FrameHeader
from app.protocol.models import LegacyReplayFrame
from app.protocol.models import SpectatorState
from app.protocol.serialization import pack_invocation
from app.protocol.serialization import unpack_messages
from app.services import bancho_data
from app.services import chat
from app.services import spectating

SENDER = {"id": 4, "name": "MarShy", "country": "pl", "priv": 3}


async def _login(client) -> dict:
    r = await client.post("/oauth/token", data={
        "grant_type": "password", "username": "Player One", "password": "secret",
        "client_id": "5", "client_secret": "change-me", "scope": "*",
    })
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


class Bancho:
    """Answers of bancho by path, and what it was asked."""

    def __init__(self, monkeypatch, **answers):
        self.answers, self.asked = answers, []
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer), base_url="http://b")
        monkeypatch.setattr(bancho_data, "_get_client", lambda: client)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/lazer/")
        self.asked.append((path, request))
        return httpx.Response(200, json=self.answers.get(path, {}))


def test_mod_settings_survive():
    """The client writes them in a way that is not valid MessagePack."""
    state = SpectatorState(
        beatmap_id=1, ruleset_id=0, state=SpectatedUserState.PLAYING,
        mods=[APIMod("NC", {"speed_change": 1.25, "adjust_pitch": True}), APIMod("HD")],
    )
    ((parsed),) = unpack_messages(pack_invocation("UserBeganPlaying", [3, state.to_msgpack()]))
    back = SpectatorState.from_msgpack(parsed["arguments"][1])
    assert back.mods[0].settings == {"speed_change": 1.25, "adjust_pitch": True}
    assert (back.mods[1].acronym, back.state) == ("HD", SpectatedUserState.PLAYING)


async def test_chat(client, fake_bancho, monkeypatch):
    headers = await _login(client)
    row = {"id": 1_798_158_000_123, "sender": SENDER, "text": "hej", "action": False, "uuid": "u"}
    channel = {"id": 1, "name": "#osu", "topic": "t", "type": "PUBLIC", "users": 2, "last": 5, "read": 5}
    bancho = Bancho(
        monkeypatch, chat_channels={"channels": [channel]}, chat_send={"message": row},
        chat_messages={"messages": [row]}, chat_channel={"channel": channel}, chat_join={"channel": {
            "id": 1_000_000_004, "name": "MarShy", "topic": "", "type": "PM", "with": 4,
        }},
    )
    (found,) = (await client.get("/api/v2/chat/channels", headers=headers)).json()
    assert (found["channel_id"], found["name"], found["type"]) == (1, "#osu", "PUBLIC")

    url = "/api/v2/chat/channels/1/messages"
    sent = await client.post(url, headers=headers, data={"message": "hej", "is_action": "false", "uuid": "u"})
    assert sent.json()["uuid"] == "u" and sent.json()["sender"]["username"] == "MarShy"
    assert sent.json()["timestamp"].startswith("2026-12-25T00:20:00.123")
    opened = await client.post("/api/v2/chat/channels", headers=headers, data={"type": "PM", "target_id": "4"})
    assert opened.json()["channel_id"] == 1_000_000_004 and len(opened.json()["recent_messages"]) == 1

    bancho.answers["chat_send"] = {"refused": "You are silenced."}
    refused = await client.post(url, headers=headers, data={"message": "hej"})
    assert refused.status_code == 422 and refused.json()["error"] == "You are silenced."
    assert (await client.get(url)).status_code == 401


async def test_messages_go_to_everybody():
    got = {}

    async def deliver(user_id, event):
        got[user_id] = event

    await chat._pass_on({
        "message": {"id": 1000, "sender": SENDER, "text": "x", "action": True},
        "channels": {"3": 1, "14": 1},
    }, deliver)
    data = got[3]["data"]
    assert got.keys() == {3, 14} and got[3]["event"] == "chat.message.new"
    # the client looks for the sender here and drops the connection without it
    assert data["users"][0]["id"] == data["messages"][0]["sender_id"] == 4


async def test_upload(client, fake_bancho, monkeypatch):
    headers = await _login(client)
    bancho = Bancho(monkeypatch, bss_prepare={
        "set_id": 2**30, "map_ids": [2**30], "files": [{"name": "a.osu", "sha256": "ff"}],
    })
    prepared = await client.put("/api/v2/bss/beatmapsets", headers=headers, json={
        "beatmapset_id": None, "beatmaps_to_create": 1, "beatmaps_to_keep": [], "target": "WIP",
    })
    assert prepared.json() == {
        "beatmapset_id": 2**30, "beatmap_ids": [2**30],
        "files": [{"filename": "a.osu", "sha2_hash": "ff"}],
    }
    url = f"/api/v2/bss/beatmapsets/{2**30}"
    # as the client writes a name with other letters
    body = (
        b"--B\r\nContent-Disposition: form-data; name=filesChanged; "
        b"filename=\"=?utf-8?B?xbwub3N1?=\"; filename*=utf-8''%C5%BC.osu\r\n\r\nosu file\r\n"
        b"--B\r\nContent-Disposition: form-data; name=filesDeleted\r\n\r\nstary.png\r\n--B--\r\n"
    )
    done = await client.patch(
        url, content=body, headers={**headers, "Content-Type": "multipart/form-data; boundary=B"},
    )
    assert done.status_code == 204
    sent = bancho.asked[-1][1].content
    info = json.loads(sent.split(b'name="info"\r\n\r\n')[1].split(b"\r\n")[0])
    assert (info["changed"], info["deleted"], info["set_id"]) == (["ż.osu"], ["stary.png"], 2**30)
    assert b"osu file" in sent

    bancho.answers["bss_upload"] = {"refused": "This set belongs to another player."}
    refused = await client.put(url, headers=headers, files={"beatmapArchive": b"PK"})
    assert refused.status_code == 422 and "another player" in refused.json()["error"]


PLAY = {
    "host": 4, "map_id": 77, "mode": 0, "mods": 64, "action": "Standard",
    "frames": [[1000, 1.0, 2.0, 5], [1016, 3.0, 4.0, 0]],
    "score": {
        "n300": 3, "n100": 1, "n50": 0, "ngeki": 0, "nkatu": 0, "nmiss": 0,
        "total": 1234, "combo": 4, "max_combo": 4,
    },
}


async def test_watching_stable():
    sent = []

    async def send(user_id, target, arguments):
        sent.append((user_id, target, arguments))

    def seen():
        found = [(user_id, target) for user_id, target, _ in sent]
        sent.clear()
        return found

    spectating._stable_plays.clear()
    await spectating.on_event({"play": PLAY, "watchers": [3]}, send)
    state = SpectatorState.from_msgpack(sent[0][2][1])
    assert (state.beatmap_id, [m.acronym for m in state.mods]) == (77, ["DT", "CL"])
    bundle = FrameDataBundle.from_msgpack(sent[1][2][1])
    assert bundle.header.stable_score == 1234 and bundle.header.statistics["great"] == 3
    assert (bundle.frames[1].time, bundle.frames[0].button_state) == (1016, 5)
    assert seen() == [(3, "UserBeganPlaying"), (3, "UserSentFrames")]

    # somebody else joins: the first one goes on without starting again
    await spectating.on_event({"play": PLAY | {"action": "NewSong"}, "watchers": [3, 14]}, send)
    assert seen() == [(14, "UserBeganPlaying"), (3, "UserSentFrames"), (14, "UserSentFrames")]
    later = PLAY | {"frames": [[60_000, 0.0, 0.0, 0]]}
    await spectating.on_event({"play": later, "watchers": [3]}, send)
    seen()
    # a retry
    await spectating.on_event({"play": PLAY, "watchers": [3]}, send)
    assert seen()[0] == (3, "UserBeganPlaying")
    await spectating.on_event({"play": PLAY | {"action": "Completion", "frames": []}, "watchers": [3]}, send)
    assert SpectatorState.from_msgpack(sent[-1][2][1]).state == SpectatedUserState.PASSED


async def test_watched_from_stable():
    sent = []

    async def send(user_id, target, arguments):
        sent.append((user_id, target, arguments))

    def passed_on():
        found = []
        while not spectating._outbox.empty():
            found.append(spectating._outbox.get_nowait())
        return found

    state = SpectatorState(beatmap_id=77, ruleset_id=0, mods=[APIMod("HD"), APIMod("RXC"), APIMod("CL")])
    spectating.began(3, state)
    assert passed_on() == []  # nobody watches
    await spectating.set_watchers(3, [[4, "MarShy"]], send)
    assert sent == [(3, "UserStartedWatching", [[[4, "MarShy"]]])]
    (first,) = passed_on()
    assert (first["action"], first["mods"], first["unsupported"]) == ("start", 8, "")

    header = FrameHeader(total_score=900_000, combo=2, max_combo=5, statistics={"great": 7, "miss": 1})
    header.stable_score = 4321
    spectating.sent_frames(3, FrameDataBundle(header, [LegacyReplayFrame(10.6, 1.5, None, ReplayButtonState(5))]))
    (play,) = passed_on()
    assert play["frames"] == [[11, 1.5, 0.0, 5]]
    assert (play["score"]["total"], play["score"]["n300"], play["score"]["nmiss"]) == (4321, 7, 1)
    spectating.finished(3, SpectatedUserState.FAILED)
    assert passed_on()[0]["action"] == "failed" and spectating.mods_of(3) == 0

    spectating.began(3, SpectatorState(
        beatmap_id=77, ruleset_id=0, mods=[APIMod("NC", {"speed_change": 1.25}), APIMod("BR")],
    ))
    assert passed_on()[0]["unsupported"] == "NC 1.25x, BR"
    await spectating.set_watchers(3, [], send)
    assert sent[-1] == (3, "UserEndedWatching", [4])
    spectating.finished(3, SpectatedUserState.QUIT)


@pytest.fixture(autouse=True)
def _clean():
    yield
    spectating._stable_watchers.clear()
    spectating._playing.clear()
