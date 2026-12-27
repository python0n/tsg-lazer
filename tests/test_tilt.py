"""Duels of TSG!tilt."""

import random
import time

import httpx
import pytest

from app.services import bancho_data
from app.services import maps
from app.services.tilt import live
from app.services.tilt import robot
from app.services.tilt import rules
from app.services.tilt.rules import NotAllowed
from app.services.tilt.rules import Table

CLEAN = {"misses": 0, "missed": 0.0, "passed": True}
PROGRAM_PLAY = {"misses": 50, "missed": 1.0, "passed": False, "accuracy": 0.0, "max_combo": 0}


def table(seed: int = 1, **more) -> Table:
    duel = rules.new_duel([{"id": 3, "name": "A"}, {"id": 4, "name": "B"}], **more)
    made = Table(duel, random.Random(seed))
    made.next_round()
    return made


def set_powers(t: Table, *powers: int) -> None:
    for slot, power in zip(t.duel["table"], powers, strict=True):
        slot["power"] = power


def played(t: Table) -> list[dict]:
    return [e for e in t.duel["log"] if e["event"] == "played"]


def test_a_round():
    t = table()
    assert t.duel["phase"] == "offer" and tuple(t.duel["length"]) in rules.LENGTHS
    with pytest.raises(NotAllowed):
        t.lock_in(1)
    t.change_maps(0)  # free
    assert t.player(0)["tokens"] == 2
    t.change_maps(0)
    assert t.player(0)["tokens"] == 1
    with pytest.raises(NotAllowed):
        t.change_maps(0)
    length = t.duel["length"]
    t.lock_in(0)
    set_powers(t, 5, 1, 7)
    t.pick(0, 0)
    assert (t.duel["phase"], t.duel["turn"]) == ("pick", 1)
    with pytest.raises(NotAllowed):
        t.pick(1, 0)
    t.pick(1, 2)
    # both play now, in any order, and the results come together
    assert t.duel["phase"] == "play"
    assert t.played(1, **CLEAN) == [] and not played(t) and t.player(1)["tilt"] == 0
    with pytest.raises(NotAllowed):
        t.played(1, **CLEAN)
    done = t.played(0, misses=12, missed=0.03, passed=True)
    # 5 for the map and 3 for three percent of misses, and half of the power for a full combo
    assert [play["gained"] for play in done] == [8, 3] == [e["gained"] for e in played(t)]
    assert t.duel["round"] == 2 and t.duel["phase"] == "announce" and t.duel["length"] != length
    assert [len(p["cards"]) for p in t.duel["players"]] == [1, 1]


def test_a_rule_lasts_for_one_round():
    t = table()
    seen = []
    for _ in range(12):
        while t.duel["phase"] != "play":
            robot.move(t, t.duel["turn"])
        seen.append(len(t.duel["rules"]))
        for player in t.duel["players"]:
            player["tilt"] = 0
        while t.duel["phase"] == "play":
            seat = next(play["seat"] for play in t.duel["plays"] if play["result"] is None)
            t.played(seat, **CLEAN)
    assert seen == [0, 1] * 6


def test_cards():
    t = table()
    t.lock_in(0)
    set_powers(t, 5, 6, 7)
    t.player(0)["cards"] = ["coin", "double", "hidden"]
    t.use_card(0, 0, 1)
    slot = t.duel["table"][1]
    assert slot["power"] in (rules.WALL, rules.BREATHER) and slot["seen"] == [0]  # a secret of the challenger
    t.use_card(0, 1)
    t.use_card(0, 0)
    t.pick(0, 1)
    t.pick(1, t.left()[0])
    mine, more, theirs = t.duel["plays"]
    assert (mine["seat"], more["seat"], theirs["seat"]) == (0, 0, 1) and theirs["mods"] == ["HD"]
    t.played(1, **CLEAN)
    t.played(0, **CLEAN)
    assert t.current(0) is more
    assert len(t.played(0, **CLEAN)) == 3

    t = table()
    t.lock_in(0)
    t.player(0)["cards"] = ["smash"]
    t.player(1)["known"] = {}
    t.use_card(0, 0, 1)
    assert t.duel["turn"] == 1
    t.pick(1, t.left()[0])
    assert t.current(0) is None and len(t.played(1, **CLEAN)) == 1
    assert t.player(1)["cards"] == []  # the one who knows no cards gets none


def test_house_rules():
    def gain(rule: str, seat: int = 0, power: int = 6, **play) -> int:
        t = table()
        t.lock_in(0)
        set_powers(t, power, 1, 1)
        t.duel["rules"] = [rule]
        return t.gain(seat, 0, **play)

    bad = {"misses": 20, "missed": 0.08, "passed": True}
    assert gain("tax", **bad) == 14
    assert gain("double", **bad) == 20
    assert gain("decree", seat=1, **bad) == 2
    assert gain("tax", power=rules.BREATHER, **CLEAN) == -3


def test_fast_forward_needs_games_which_know_it():
    t = table()
    assert "fast" in t.house_rules()
    t.player(0)["rates"] = False
    assert "fast" not in t.house_rules()
    t = table()
    t.duel["rules"] = ["fast"]
    t.lock_in(0)
    for seat in (0, 1):
        t.pick(seat, t.left()[0])
    assert [(play["mods"], play["rate"]) for play in t.duel["plays"]] == [(["DT"], 1.2)] * 2


def test_faster_maps_feel_harder():
    beatmap = {"cs": 4, "ar": 9, "od": 8, "id": 1}
    assert live._feels_like(beatmap, 1) == {"cs": 4, "ar": 9, "od": 8}
    assert live._feels_like(beatmap, 1.2) == {"cs": 4, "ar": 9.7, "od": 8.9}
    assert live._feels_like({**beatmap, "ar": 4}, 1.2)["ar"] == 5.7


def test_missing_on_purpose_never_pays():
    for rule in rules.HOUSE_RULES:
        t = table()
        t.lock_in(0)
        set_powers(t, 6, 1, 1)
        t.duel["rules"] = [rule]
        for seat in (0, 1):
            gained = [t.gain(seat, 0, misses=m, missed=m / 100, passed=True) for m in range(12)]
            assert gained == sorted(gained)


def test_boss_needs_more_during_last_call():
    t = table()
    t.duel["rules"] = ["lastcall"]
    t.lock_in(0)
    set_powers(t, 1, 5, 5)
    t.player(1)["tilt"] = 36
    t.pick(0, 0)
    t.pick(1, 1)
    t.played(0, **CLEAN)
    t.played(1, misses=1, missed=0.02, passed=True)
    assert t.duel["winner"] is None and t.player(1)["tilt"] == 36  # 43, and back under the limit


def test_draw_and_the_end():
    t = table()
    t.lock_in(0)
    set_powers(t, 7, 7, 7)
    for player in t.duel["players"]:
        player["tilt"] = 35
    t.pick(0, 0)
    t.pick(1, 1)
    for seat in (0, 1):
        t.played(seat, misses=9, missed=0.2, passed=False)
    assert t.duel["winner"] is None and t.player(0)["tilt"] == 24


def test_every_duel_ends():
    for seed in range(400):
        rng = random.Random(seed)
        boss = {"id": 4, "name": "B"} | ({"known": {}} if seed % 2 else {})
        t = Table(rules.new_duel([{"id": 3, "name": "A"}, boss], boss_limit=rng.choice(rules.STORY_LIMITS)), rng)
        t.next_round()
        for _ in range(3000):
            duel = t.duel
            if duel["phase"] == "over":
                break
            if duel["phase"] == "play":
                missed = rng.choice((0, 0.01, 0.03, 0.08, 0.3))
                seat = rng.choice([play["seat"] for play in duel["plays"] if play["result"] is None])
                t.played(seat, misses=int(missed * 200), missed=missed, passed=missed < 0.2)
            else:
                robot.move(t, duel["turn"], slow=seed % 5 == 0)
        assert t.duel["winner"] in (0, 1), seed


def test_ghosts():
    assert set(rules.cards_of({})) == set(rules.BASIC)
    known = rules.cards_of({"farm": 2, "teacher": 1})
    assert known["hype"] == 2 and known["peek"] == 2
    everything = dict.fromkeys(rules.GHOSTS, 3) | {"teacher": 2, "sleep": 5}
    assert rules.ghosts_to_choose(everything, random.Random(1)) == []


@pytest.fixture
def duels(monkeypatch: pytest.MonkeyPatch):
    """Without a clock and with a map for every request."""
    saved: list = []

    async def write(path: str, **payload) -> dict:
        if path == "duel_player":
            return {"level": 5.0, "story": {"wins": 0, "losses": 0, "ghosts": {}, "offered": []}}
        if path == "duel_map":
            number = 100 + len(payload["without_sets"])
            return {
                "map": {
                    "id": number, "set_id": number, "total_length": 60, "diff": payload["stars"], "cs": 4, "ar": 9, "od": 8,
                    "title": "Secret",
                },
            }
        saved.append((path, payload))
        return {"id": 1}

    monkeypatch.setattr(bancho_data, "write", write)
    monkeypatch.setattr(live, "program_id", lambda: 9)

    async def there(set_id: int) -> bool:
        return True

    monkeypatch.setattr(maps, "can_be_downloaded", there)
    for kept in (live._duels, live._of_user, live._waiting):
        kept.clear()
    return saved


async def play_one(duel: live.Live) -> None:
    """The next move by itself, or the map of a player and what the program has ready."""
    seat = next((i for i in (0, 1) if duel.table.current(i) and duel.duel["players"][i]["id"] != 9), None)
    if duel.duel["phase"] != "play":
        duel.deadline = 0
        duel.slow = [0, 0]
        await live._tick(duel)
    elif seat is not None:
        play = duel.table.current(seat)
        await live.score_saved(
            duel.duel["players"][seat]["id"], play["beatmap"]["id"], [*play["mods"], "CL"],
            {"great": 90, "miss": 4}, {"great": 100}, True, 5,
        )
    else:
        while play := live._to_compute(duel):
            await live.program_result(play["beatmap"]["id"], PROGRAM_PLAY, 0.02)
        await live._tick(duel)


async def play_out(duel: live.Live) -> None:
    for _ in range(2000):
        if duel.duel["phase"] == "over":
            return
        await play_one(duel)


async def test_two_players(duels):
    await live.join(3, "A", program=False)
    assert (await live.state(3))["status"] == "waiting"
    await live.join(4, "B", program=False)
    states = {user: (await live.state(user))["duel"] for user in (3, 4)}
    assert {states[3]["seat"], states[4]["seat"]} == {0, 1}
    challenger = next(user for user, state in states.items() if state["seat"] == 0)
    seen = live.view(live.duel_of(challenger), challenger)
    assert [slot["map"] for slot in seen["table"]] == [{"cs": 4, "ar": 9, "od": 8}] * 3  # and not which maps they are
    await live.move(challenger, "lock_in")
    seen = live.view(live.duel_of(challenger), challenger)
    # nobody is told what lies where
    assert [slot["power"] for slot in seen["table"]] == [None] * 3 and len(seen["on_table"]) == 3
    assert not any(slot["map"] for slot in seen["table"])
    table = live.duel_of(3).duel["table"]
    table[1]["seen"].append(states[challenger]["seat"])
    assert live.view(live.duel_of(3), challenger)["table"][1]["map"]["ar"] == 9
    assert live.view(live.duel_of(3), 7 - challenger)["table"][1]["map"] is None
    with pytest.raises(NotAllowed):
        await live.move(7 - challenger, "pick", index=0)
    boss = 7 - challenger
    await live.move(challenger, "pick", index=1)
    assert live.view(live.duel_of(3), boss)["table"][1]["power"] is None  # not before both play
    await live.move(boss, "pick", index=0)
    seen = {user: live.view(live.duel_of(3), user) for user in (3, 4)}
    first, second = seen[challenger]["playing"], seen[boss]["playing"]
    assert first["beatmap"] == table[1]["maps"][0]["map"] and second["beatmap"] == table[0]["maps"][1]["map"] and not first["go"]
    assert all(state["turn"] == state["seat"] and state["table"][1]["power"] is not None for state in seen.values())
    # they start when both have their maps
    await live.move(challenger, "ready")
    assert not live.view(live.duel_of(3), challenger)["playing"]["go"]
    await live.move(boss, "ready")
    assert live.view(live.duel_of(3), challenger)["playing"]["go"]
    # another map, then other mods than asked for
    before = live.duel_of(3).revision
    await live.score_saved(challenger, 5, [], {"great": 1}, {"great": 1}, True, 5)
    mine = first["beatmap"]["id"]
    await live.score_saved(challenger, mine, ["DT"], {"great": 1}, {"great": 1}, True, 5)
    assert live.duel_of(3).revision == before
    # with a speed of its own only that speed counts
    play = live.duel_of(3).table.current(0)
    play.update(mods=["DT"], rate=1.2)
    for mods, rate in ([], 1.0), (["DT"], 1.5), (["DT"], None):
        await live.score_saved(challenger, mine, mods, {"great": 1}, {"great": 1}, True, 5, rate=rate)
    assert live.duel_of(3).revision == before and live.view(live.duel_of(3), challenger)["playing"]["rate"] == 1.2
    await live.score_saved(challenger, mine, ["DT"], {"great": 80, "miss": 2}, {"great": 100}, False, 5, rate=1.2)
    # this one is done and sees what the other one plays
    waiting = live.view(live.duel_of(3), challenger)
    assert waiting["phase"] == "play" and waiting["turn"] == 1 and waiting["playing"]["beatmap"] == second["beatmap"]
    assert not live.duel_of(3).maps and waiting["players"][0]["tilt"] == 0
    with pytest.raises(NotAllowed):
        await live.move(challenger, "give_up")
    await live.move(boss, "give_up")
    mine, theirs = live.duel_of(3).maps
    assert mine["misses"] == 20 and mine["missed"] == 0.2  # notes after the player left count too
    assert mine["user_id"] == challenger and theirs["missed"] == 1.0 and theirs["score_id"] is None


async def test_nobody_waits_for_ever(duels):
    await live.join(3, "A", program=False)
    await live.join(4, "B", program=False)
    duel = live.duel_of(3)
    while duel.duel["phase"] != "play":
        await play_one(duel)
    await live.move(3, "ready")
    await live._tick(duel)
    assert duel.went is None
    duel.together_until = 0
    await live._tick(duel)
    assert duel.went is not None
    seat = duel.seat_of(4)
    await live.score_saved(3, duel.table.current(1 - seat)["beatmap"]["id"], [], {"great": 1}, {"great": 1}, True, 5)
    duel.clocks[seat], duel.slow = 0, [0, 0]
    await live._tick(duel)
    assert duel.duel["round"] == 2 and duel.slow[seat] == 1


async def test_with_the_program(duels):
    with pytest.raises(NotAllowed, match="program_away"):
        await live.join(3, "A", program=True)
    live.program_is_here(1.1, [5, 6])
    await live.join(3, "A", program=True)
    with pytest.raises(NotAllowed, match="program_busy"):
        await live.join(4, "B", program=True)
    duel = live.duel_of(3)
    assert duel.duel["players"][1]["limit"] == rules.STORY_LIMITS[0]
    while duel.duel["phase"] != "play":
        await play_one(duel)
    program = live.view(duel, 9)["playing"]
    with pytest.raises(NotAllowed):
        await live.program_result(1, PROGRAM_PLAY, 0.02)
    # she missed everything, which is normal for her
    await live.program_result(program["beatmap"]["id"], PROGRAM_PLAY, 0.02)
    await live._tick(duel)
    assert live.view(duel, 9)["playing"] is None and duel.duel["round"] == 1  # nobody is told yet
    await play_one(duel)
    await live._tick(duel)  # the player is done, so hers is known at once
    last = [e for e in duel.duel["log"] if e["event"] == "played"][-1]
    assert duel.duel["round"] == 2 and last["misses"] == 50 and last["missed"] == 0.02
    assert duel.maps[-1]["missed"] == 1.0 and not duel.duel["players"][1]["cards"]
    monkey_slow = live.SLOW_MOVES
    live.SLOW_MOVES = 10**6
    try:
        await play_out(duel)
    finally:
        live.SLOW_MOVES = monkey_slow
    path, sent = duels[-1]
    assert path == "duel_save" and sent["story_level"] == 0 and len(sent["maps"]) >= 2
    assert len(sent["offered"]) == (3 if sent["winner_id"] == 3 else 0)
    live.close(3)
    assert (await live.state(3))["status"] == "none"


async def test_maps_which_were_taken_down_are_left_out(duels, monkeypatch):
    asked: list = []

    async def there(set_id: int) -> bool:
        asked.append(set_id)
        return len(asked) > 2

    monkeypatch.setattr(maps, "can_be_downloaded", there)
    live.program_is_here(1.1, [5])
    await live.join(3, "A", program=True)
    duel = live.duel_of(3)
    while duel.duel["phase"] != "play":
        await play_one(duel)
    # two of the first ones were gone, and nobody gets them later
    played = {slot["maps"][seat]["map"]["set_id"] for slot in duel.duel["table"] for seat in (0, 1) if slot["maps"][seat]}
    assert len(asked) >= 5 and not played & set(asked[:2]) and set(asked[:2]) <= set(duel.sets)
    live.close(3)


async def test_no_map_of_that_length_for_the_program(duels, monkeypatch):
    """She gets a shorter one, and when there is nothing at all nobody gets tilt for a round without playing."""
    real, longest = bancho_data.write, [240]

    async def write(path, **p):
        if path == "duel_map" and "only_maps" in p and p["length"][0] > longest[0]:
            return {"map": None}
        return await real(path, **p)

    monkeypatch.setattr(bancho_data, "write", write)
    live.program_is_here(1.1, [5])
    await live.join(3, "A", program=True)
    duel = live.duel_of(3)
    duel.duel["length"] = [241, 300]
    while duel.duel["phase"] != "play":
        await play_one(duel)
    assert all(play["beatmap"] for play in duel.duel["plays"])
    shown = duel.duel["log"][-1]
    assert shown["event"] == "reveal" and {play["seat"] for play in shown["plays"]} == {0, 1}
    assert shown["plays"][0]["beatmap"]["title"] == "Secret"
    assert [e["seat"] for e in duel.duel["log"] if e["event"] == "took"] == [0, 1]

    longest[0] = 0
    round_ = duel.duel["round"]
    while duel.duel["round"] == round_:
        await play_one(duel)
    told = [e for e in duel.duel["log"] if e["round"] == round_ and e["event"] in ("results", "played")]
    assert [e["event"] for e in told] == ["results", "played", "played"]
    assert [play["gained"] for play in told[0]["plays"]] == [e["gained"] for e in told[1:]]
    assert told[0]["plays"][0]["misses"] == 10 and told[0]["plays"][0]["beatmap"]["title"] == "Secret"
    tilt = [player["tilt"] for player in duel.duel["players"]]
    while duel.duel["log"][-1]["event"] != "again":
        await play_one(duel)
    assert [player["tilt"] for player in duel.duel["players"]] == tilt
    assert duel.duel["phase"] == "offer" and duel.duel["round"] == round_ + 1
    live.close(3)


async def test_a_changed_power_means_another_map(duels):
    live.program_is_here(1.1, [5])
    await live.join(3, "A", program=True)
    duel = live.duel_of(3)
    await live.move(3, "lock_in")
    slot = duel.duel["table"][0]
    before = slot["maps"][0]
    slot["power"] = 5
    duel.duel["players"][0]["cards"] = ["coin"]
    await live.move(3, "card", index=0, target=0)
    assert slot["maps"][0]["power"] == slot["power"] != 5 and slot["maps"][0]["map"] != before["map"]
    assert live.view(duel, 3)["table"][0]["map"] is not None  # the one who tossed the coin knows
    live.close(3)


async def test_what_the_mirror_says(monkeypatch):
    answers = {1: {"availability": {"download_disabled": True}}, 2: {"availability": {"download_disabled": False}}, 3: None}

    async def mirror(url: str, **params):
        return answers[int(url.split("/")[-2])]

    monkeypatch.setattr(maps, "_mirror", mirror)
    maps._taken_down.clear()
    assert [await maps.can_be_downloaded(i) for i in (1, 2, 3, maps.BSS_SET_ID_MIN)] == [False, True, True, True]
    assert maps._taken_down == {1: True, 2: False}  # no answer is asked for again


async def test_a_busy_mirror_is_asked_again(monkeypatch):
    answers = [httpx.Response(429, headers={"retry-after": "0"}), httpx.Response(200, json=[1])]
    monkeypatch.setattr(maps, "_client", httpx.AsyncClient(transport=httpx.MockTransport(lambda _: answers.pop(0))))
    assert await maps._mirror("https://mirror.test/search") == [1]
    answers.append(httpx.Response(429, headers={"retry-after": "3600"}))
    assert await maps._mirror("https://mirror.test/search") is None and not answers


async def test_the_program_plays_like_the_player(duels):
    live.program_is_here(1.1, [5], [0.8, 3.0, 4.7, 5.3])
    await live.join(3, "A", program=True)
    assert live.duel_of(3).levels == [5.0, 4.7]
    assert live.view(live.duel_of(3), 9)["level"] == 4.7
    live.close(3)


async def test_the_program_comes_when_nobody_else_does(duels):
    live.program_is_here(1.0, [5])
    await live.join(3, "A", program=False)
    await live._send_program()
    assert (await live.state(3))["status"] == "waiting"
    live._waiting[3]["since"] -= live.PROGRAM_COMES + 1
    await live._send_program()
    assert (await live.state(3))["duel"]["players"][1]["program"] and not live._waiting


async def test_leaving_and_being_slow(duels):
    await live.join(3, "A", program=False)
    await live.join(4, "B", program=False)
    await live.move(3, "leave")
    over = (await live.state(4))["duel"]
    assert over["phase"] == "over" and over["winner"] == over["seat"] and over["reason"] == "left"
    await live.join(3, "A", program=False)
    await live.join(4, "B", program=False)
    duel = live.duel_of(3)
    for _ in range(40):
        duel.deadline = 0
        duel.clocks = [0, 0]
        await live._tick(duel)
    assert duel.duel["phase"] == "over"


async def test_a_restart(duels, tmp_path, monkeypatch):
    monkeypatch.setattr(live, "_kept_file", lambda: tmp_path / "duels.json")
    await live.join(3, "A", program=False)
    await live.join(4, "B", program=False)
    before = live.view(live.duel_of(3), 3)
    assert live.save_for_restart() == 1
    live._duels.clear()
    live._of_user.clear()
    assert live.load_after_restart() == 1
    after = live.view(live.duel_of(3), 3)
    assert after["table"] == before["table"] and live.duel_of(3).deadline > time.time()


async def test_the_api(client, fake_data, duels):
    assert (await client.get("/api/v2/tsg/duel")).status_code == 401
    login = await client.post("/oauth/token", data={"grant_type": "password", "username": "Player One", "password": "secret", "client_id": "5", "client_secret": "change-me"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert (await client.get("/api/v2/tsg/duel", headers=headers)).json()["status"] == "none"
    refused = await client.post("/api/v2/tsg/duel/move", json={"action": "pick"}, headers=headers)
    assert refused.status_code == 409
    # a game which would wait for its turn
    assert (await client.post("/api/v2/tsg/duel", json={}, headers=headers)).status_code == 409
    assert (await client.post("/api/v2/tsg/duel", json={"together": True}, headers=headers)).json()["status"] == "waiting"
    assert (await client.delete("/api/v2/tsg/duel", headers=headers)).status_code == 204
    assert (await client.post("/api/v2/tsg/duel/here", json={"level": 1, "maps": []}, headers=headers)).status_code == 403


def test_strong_maps_are_only_a_little_above_the_level():
    stars = [rules.stars_for(power, 5.0) for power in (rules.BREATHER, *rules.POWERS, rules.WALL)]
    assert stars == sorted(set(stars))
    assert [round(one, 2) for one in (stars[1], stars[4], stars[7], stars[8])] == [4.4, 4.8, 5.2, 5.47]
