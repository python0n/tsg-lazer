"""Map information: statuses from bancho, descriptions from mirrors."""

import pytest

from app.services import maps

ROW = {
    "md5": "9" * 32, "id": 5286388, "set_id": 2390209, "artist": "A", "title": "T",
    "version": "Expert", "creator": "Mita", "last_update": "2025-10-13T23:51:57",
    "total_length": 53, "max_combo": 235, "status": 5, "plays": 1, "passes": 1, "mode": 0,
    "bpm": 178.0, "cs": 3.4, "od": 8.8, "ar": 9.1, "hp": 4.5, "diff": 5.2,
}
SET = {
    "id": 2390209, "user_id": 77, "title": "T", "status": "graveyard", "tags": "x",
    "submitted_date": "2025-06-01T00:00:00Z",
    "beatmaps": [{"id": 5286388, "status": "graveyard"}, {"id": 1000, "status": "graveyard"}],
}


@pytest.fixture
def world(monkeypatch):
    state = {"mirror": SET, "urls": []}
    maps._sets.clear()

    async def v1(path, **p):
        known = p.get("id") == ROW["id"] or p.get("md5") == ROW["md5"]
        return {"map": ROW} if known else None

    async def mirror(url, **params):
        state["urls"].append((url, params))
        return state["mirror"]

    others = maps.bancho_data._lazer

    async def lazer(path, **p):
        if path == "set_statuses":
            return {"statuses": {str(ROW["id"]): ROW["status"]}}
        return await others(path, **p)

    monkeypatch.setattr(maps.bancho_data, "_v1", v1)
    monkeypatch.setattr(maps.bancho_data, "_lazer", lazer)
    monkeypatch.setattr(maps, "_mirror", mirror)
    return state


async def test_lookup_uses_status_of_tsg(client, world):
    r = (await client.get(f"/api/v2/beatmaps/lookup?checksum={'9' * 32}&filename=x.osu")).json()
    assert (r["id"], r["status"], r["user_id"]) == (5286388, "loved", 77)
    assert r["beatmapset"]["status"] == "loved" and "beatmaps" not in r["beatmapset"]
    assert (await client.get(f"/api/v2/beatmaps/lookup?checksum={'8' * 32}")).status_code == 404


async def test_lookup_without_mirror(client, world):
    world["mirror"] = None
    r = (await client.get("/api/v2/beatmaps/5286388")).json()
    assert r["status"] == "loved" and r["beatmapset"]["title"] == "T"


async def test_set(client, world):
    r = (await client.get("/api/v2/beatmapsets/2390209")).json()
    assert [b["status"] for b in r["beatmaps"]] == ["loved", "graveyard"] and r["status"] == "loved"
    world["mirror"] = None
    assert (await client.get("/api/v2/beatmapsets/5")).status_code == 404


async def test_search(client, world):
    world["mirror"] = [SET] * 50
    r = (await client.get(
        "/api/v2/beatmapsets/search?q=a&m=3&s=loved&sort=plays_desc&nsfw=true&cursor[page]=2",
    )).json()
    params = world["urls"][-1][1]
    assert (params["status"], params["sort"], params["offset"]) == (4, "play_count:desc", 50)
    assert r["cursor"] == {"page": 3} and len(r["beatmapsets"]) == 50
