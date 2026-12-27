"""Profiles, rankings and scores read from bancho."""

import pytest

from app.services import bancho_data


async def test_profile(client, fake_data):
    user = (await client.get("/api/v2/users/3/osu?key=id")).json()
    assert user["username"] == "Player One" and user["join_date"].startswith("2025-12-25")
    assert user["statistics"]["global_rank"] == 4 and user["statistics"]["pp"] == 5635
    assert user["statistics"]["level"]["current"] > 90
    assert user["scores_best_count"] == 830
    assert (await client.get("/api/v2/users/Player One/osu?key=username")).json()["id"] == 3
    assert (await client.get("/api/v2/users/77/osu?key=id")).status_code == 404


async def test_profile_scores(client, fake_data):
    (s,) = (await client.get("/api/v2/users/3/scores/best?mode=osu&limit=5&offset=5")).json()
    assert fake_data[-1][1]["offset"] == 5
    assert [m["acronym"] for m in s["mods"]] == ["HD", "NC", "CL"]
    assert s["total_score"] == 1116222 and s["accuracy"] == pytest.approx(0.98384)
    assert s["ended_at"].endswith("Z") and s["rank"] == "SH"
    assert s["beatmap"]["version"] == "Expert" and s["beatmapset"]["title"] == "T"


def test_classic_only_for_stable():
    assert bancho_data.mods(0) == [{"acronym": "CL"}]
    assert bancho_data.mods(0, "[]") == []
    assert bancho_data.mods(8, '[{"acronym": "HD"}]') == [{"acronym": "HD"}]
    assert bancho_data.mods(0, '[{"acronym": "CL"}]') == [{"acronym": "CL"}]


async def test_map_leaderboard(client, fake_data):
    r = (await client.get("/api/v2/beatmaps/5286388/scores?mode=osu&type=global")).json()
    assert r["score_count"] == 1 and r["user_score"]["position"] == 1
    assert fake_data[-1][1]["mods"] is None and fake_data[-1][1]["mode"] == 0


@pytest.mark.parametrize(("query", "mode", "mods"), [
    ("mods[]=RX", 4, None), ("mods[]=RX&mods[]=HD", 4, 136),
    ("mods[]=NM", 0, 0), ("mods[]=DT", 0, 64), ("mods[]=AP", 8, None),
])
async def test_mod_leaderboards(client, fake_data, query, mode, mods):
    await client.get(f"/api/v2/beatmaps/1/scores?mode=osu&{query}")
    assert (fake_data[-1][1]["mode"], fake_data[-1][1]["mods"]) == (mode, mods)


async def test_rankings(client, fake_data):
    r = (await client.get("/api/v2/rankings/osu/performance?page=2")).json()
    assert r["ranking"][0]["global_rank"] == 51 and r["cursor"] is None
    c = (await client.get("/api/v2/rankings/osu/country")).json()
    assert c["ranking"][0]["code"] == "PL"


async def test_many_users(client, fake_data):
    r = (await client.get("/api/v2/users/lookup/?ids[]=3&ids[]=99&ruleset_id=0")).json()
    assert [u["id"] for u in r["users"]] == [3] and r["users"][0]["global_rank"]["rank"] == 4


@pytest.mark.parametrize("ruleset", range(4))
def test_hits_add_up(ruleset):
    row = dict(n300=5, n100=4, n50=3, nmiss=2, ngeki=1, nkatu=6)
    got, maximum = bancho_data.hits(row, ruleset)
    assert sum(got.values()) == sum(maximum.values())


def test_level():
    assert bancho_data.level(0)["current"] == 1
    assert bancho_data.level(26_931_190_830)["current"] == 100
    assert bancho_data.level(126_931_190_826)["current"] == 101


async def _login(client) -> dict:
    from app.core.config import get_settings

    s = get_settings()
    r = await client.post("/oauth/token", data={
        "grant_type": "password", "username": "Player One", "password": "secret", "scope": "*",
        "client_id": s.oauth_client_id, "client_secret": s.oauth_client_secret,
    })
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_rank_history(client, fake_data):
    user = (await client.get("/api/v2/users/3/osu?key=id")).json()
    ranks = user["rank_history"]["data"]
    assert len(ranks) == 90 and ranks[88:] == [5, 4]  # today is the current rank
    assert user["statistics"]["rank_history"]["data"] == ranks
    assert user["follower_count"] == 7


async def test_friends(client, fake_data):
    assert (await client.get("/api/v2/friends")).status_code == 401
    headers = await _login(client)
    (friend,) = (await client.get("/api/v2/friends", headers=headers)).json()
    assert friend["target_id"] == 3 and friend["mutual"] and friend["relation_type"] == "friend"
    assert friend["target"]["username"] == "Player One"

    async def add(target: int):
        return await client.post(f"/api/v2/friends?target={target}", headers=headers)

    assert (await add(3)).status_code == 422  # yourself
    assert (await add(99)).status_code == 404
    assert ("/v1/lazer/friend", {"user_id": 3, "friend_id": 99, "add": True}) in fake_data
    assert (await client.delete("/api/v2/friends/99", headers=headers)).status_code == 200
    assert fake_data[-1][1]["add"] is False


async def test_friend_leaderboard(client, fake_data):
    url = "/api/v2/beatmaps/1/scores?mode=osu&type=friend"
    assert (await client.get(url)).json()["score_count"] == 0  # not logged in
    r = (await client.get(url, headers=await _login(client))).json()
    assert r["score_count"] == 1
    assert fake_data[-1][1]["friends"] and fake_data[-1][1]["user_id"] == 3


async def test_replay_download(client, fake_data, monkeypatch, tmp_path):
    from app.core.config import get_settings

    async def replay(score_id: int, viewer_id: int) -> bytes | None:
        return b"stable" if score_id in (5, 6) else None

    monkeypatch.setattr(bancho_data, "replay", replay)
    monkeypatch.setattr(get_settings(), "replays_path", str(tmp_path))
    text = b"\x0b\x02ab"
    head = b"\x00" + bytes(4) + text * 3 + bytes(23) + b"\x00" + bytes(8) + b"\x03\0\0\0abc"
    (tmp_path / "6.osr").write_bytes(head + b"\xff" * 8 + b"rest")

    assert (await client.get("/api/v2/scores/5/download")).status_code == 401
    headers = await _login(client)
    got = [await client.get(f"/api/v2/scores/{i}/download", headers=headers) for i in (4, 5, 6)]
    assert got[0].status_code == 404 and got[1].content == b"stable"
    assert got[2].content == head + (6).to_bytes(8, "little") + b"rest"


async def test_relax_and_autopilot_rankings(client, fake_data):
    async def asked(path: str) -> int | None:
        fake_data.clear()
        r = (await client.get(f"/api/v2/rankings/{path}")).json()
        if not fake_data:
            assert r["ranking"] == []
            return None
        return fake_data[-1][1]["mode"], r["ranking"][0]["user"]["tsg_variant"]

    assert await asked("osu/relax") == (4, "relax")
    assert await asked("fruits/relax") == (6, "relax")
    assert await asked("mania/relax") is None
    assert await asked("taiko/autopilot") == (8, "autopilot")
    assert await asked("mania/performance") == (3, "normal")


async def test_relax_profile(client, fake_data):
    async def user(path: str) -> dict:
        return (await client.get(f"/api/v2/users/3{path}")).json()

    rx = await user("/taiko?variant=relax")
    assert (rx["playmode"], rx["tsg_variant"], rx["statistics"]["pp"]) == ("taiko", "relax", 1005)
    assert rx["statistics_rulesets"]["taiko"]["pp"] == 5635
    ap = await user("?variant=autopilot")
    assert (ap["playmode"], ap["statistics"]["pp"]) == ("osu", 1008)
    assert ap["rank_history"]["mode"] == "osu" and ap["rank_history"]["data"][-1] == 8
    mania = await user("/mania?variant=relax")
    assert (mania["tsg_variant"], mania["statistics"]["pp"]) == ("normal", 5635)
    assert (await client.get("/api/v2/users/3/osu?variant=x")).status_code == 422

    await client.get("/api/v2/users/3/scores/best?mode=osu&variant=relax")
    assert fake_data[-1][1]["mode"] == 4
    (activity,) = (await client.get("/api/v2/users/3/recent_activity?mode=osu&variant=autopilot")).json()
    assert fake_data[-1][1]["mode"] == 8 and activity["mode"] == "osu"
    await client.get("/api/v2/users/3/beatmapsets/most_played?mode=fruits&variant=relax")
    assert fake_data[-1][1]["mode"] == 6
    assert (await client.get("/api/v2/users/3/scores/best?mode=mania&variant=relax")).json() == []


async def test_cheat_rankings(client, fake_data):
    for name, mode in (("cheat", 12), ("cheatrelax", 16)):
        for number, ruleset in enumerate(("osu", "taiko", "fruits", "mania")):
            r = (await client.get(f"/api/v2/rankings/{ruleset}/{name}")).json()
            if (name, ruleset) == ("cheatrelax", "mania"):  # there is no relax in mania
                assert r["ranking"] == []
                continue
            assert fake_data[-1][1]["mode"] == mode + number
            assert r["ranking"][0]["user"]["tsg_variant"] == name

        user = (await client.get(f"/api/v2/users/3/osu?variant={name}")).json()
        assert user["tsg_variant"] == name
        # nothing played with cheats yet, the rest of the profile is there anyway
        assert user["statistics"]["pp"] == 0 and user["statistics"]["global_rank"] is None
        assert user["statistics_rulesets"]["osu"]["pp"] == 5635

        url = f"/api/v2/beatmaps/1/scores?mode=osu&variant={name}"
        await client.get(url)
        assert (fake_data[-1][1]["mode"], fake_data[-1][1]["mods"]) == (mode, None)
        await client.get(url + "&mods[]=HD&mods[]=AA&mods[]=TW")
        assert (fake_data[-1][1]["mode"], fake_data[-1][1]["mods"]) == (mode, 8)
        await client.get(url.replace("osu", "taiko") + "&mods[]=RXC&mods[]=SSC")
        assert (fake_data[-1][1]["mode"], fake_data[-1][1]["mods"]) == (mode + 1, None)

    await client.get("/api/v2/users/3/scores/best?mode=taiko&variant=cheat")
    assert fake_data[-1][1]["mode"] == 13
    user = (await client.get("/api/v2/users/3/mania?variant=cheat")).json()
    assert (user["tsg_variant"], user["playmode"], user["statistics"]["pp"]) == ("cheat", "mania", 0)
    assert (await client.get("/api/v2/users/3/scores/best?mode=mania&variant=cheatrelax")).json() == []


async def test_seasons(client, monkeypatch, fake_data):
    asked = []
    every = [{"number": 1, "now": True}, {"number": 0, "now": False}]
    row = {
        "player_id": 5, "name": "Somebody", "country": "pl", "pp": 1234, "acc": 98.5, "plays": 7,
        **dict.fromkeys(("tscore", "rscore", "playtime", "max_combo", "xh_count", "x_count", "sh_count", "s_count", "a_count"), 1),
    }

    async def lazer(path, **p):
        asked.append((path, p))
        if p["kind"] == "tilt":
            return {"seasons": every, "season": 1, "rows": [{"id": 5, "name": "Somebody", "country": "pl", "nerves": 60, "won": 2, "lost": 1}]}
        return {"seasons": every, "season": p["season"] or 0, "rows": [row]}

    monkeypatch.setattr(bancho_data, "_lazer", lazer)
    r = (await client.get("/api/v2/rankings/osu/cheat?season=0")).json()
    assert r["tsg_season"] == 0 and len(r["tsg_seasons"]) == 2 and r["ranking"][0]["pp"] == 1234
    assert asked[0] == ("season_ranking", {"kind": "cheat", "season": 0, "mode": 12, "limit": 51, "offset": 0})
    assert "tsg_season" not in (await client.get("/api/v2/rankings/osu/performance")).json()
    ranking = await bancho_data.tilt_ranking(None)
    assert ranking["ranking"][0]["user"]["username"] == "Somebody" and ranking["season"] == 1
