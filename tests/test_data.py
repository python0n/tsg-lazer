"""Profiles, rankings and scores read from bancho."""

import pytest

from app.services import bancho_data


async def test_profile(client, fake_data):
    user = (await client.get("/api/v2/users/3/osu?key=id")).json()
    assert user["username"] == "Player One" and user["join_date"].startswith("2025-12-25")
    assert user["statistics"]["global_rank"] == 4 and user["statistics"]["pp"] == 5635
    assert user["statistics"]["level"]["current"] > 90
    assert user["scores_best_count"] == 830
    assert user["profile_order"] == ["top_ranks", "historical"]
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
