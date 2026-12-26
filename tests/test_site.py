"""What the game shows from the website: profile extras, changelog, wiki, favourites, comments."""

import asyncio
import io

import pytest
from PIL import Image

from app.core.config import get_settings
from app.services import bancho_data
from app.services import maps
from app.services import site
from tests.test_data import _login

PAGE = """
<div class="legend"><span data-en="+ added">+ dodano</span></div>
<details class="month-group"><summary>grudzień 2026</summary><div class="entry">
<div class="date"><span class="date-left">2026-12-22<span class="version-badge">5.26.2</span></span></div>
<h3><span class="tag tag-osu" data-en="osu! server">osu! serwer</span><span class="topic" data-en-html="replays &amp;amp; more">powtórki</span></h3>
<ul>
<li class="fix" data-en-html="✓ Replays &lt;b&gt;work&lt;/b&gt;.">✓ Powtórki <b>działają</b>.</li>
<li class="important"><span data-en-html="! Read this">! Przeczytaj to</span><details><summary>x</summary><ul><li>w środku</li></ul></details></li>
</ul>
<h3><span class="tag tag-sys">System</span><span class="topic">dysk</span></h3>
<ul><li class="add">+ Dysk</li></ul>
</div>
<div class="entry"><div class="date"><span class="date-left">2026-12-19</span></div>
<h3><span class="tag tag-net">Sieć</span></h3><ul><li class="add">+ DNS</li></ul></div>
<div class="entry"><div class="date"><span class="date-left">2026-12-18</span></div>
<h3><span class="tag tag-shiina">Shiina</span></h3><ul><li class="change">~ Strona<br>nowa</li></ul></div>
</details>
<details class="archive"><div class="entry"><div class="date"><span class="date-left">2025-01-01</span></div>
<h3><span class="tag tag-osu">osu!</span></h3><ul><li class="add">+ Stare</li></ul></div></details>
"""


@pytest.fixture
def website(monkeypatch, tmp_path):
    """Answers of the website; docs in a folder of their own."""
    monkeypatch.setattr(get_settings(), "site_url", "https://osu.test")
    monkeypatch.setattr(get_settings(), "public_url", "https://lazer.test")
    monkeypatch.setattr(get_settings(), "changelog_url", "https://test/changelog/")
    monkeypatch.setattr(get_settings(), "docs_path", str(tmp_path))
    monkeypatch.setattr(site, "_changelog", (0.0, ""))
    site._banners.clear()
    bancho_data._clans.clear()
    asked = []

    async def get(url: str) -> bytes | None:
        asked.append(url)
        return {"https://osu.test/banner/3": b"png", "https://test/changelog/": PAGE.encode()}.get(url)

    monkeypatch.setattr(site, "_get", get)
    return asked


def test_changelog_page():
    polish, english = (site.parse_changelog(PAGE, e) for e in (False, True))
    assert [b["version"] for b in polish] == ["2026.12.22", "2026.12.18"]
    assert [b["display_version"] for b in polish] == ["5.26.2", "2026-12-18"]
    first, second = polish[0]["changelog_entries"]
    assert first["title"] == "Powtórki działają." and first["type"] == "fix"
    assert first["category"] == "osu! serwer: powtórki"
    assert second["title"] == "Przeczytaj to" and second["major"] and second["type"] == "misc"
    assert polish[1]["changelog_entries"][0]["title"] == "Strona nowa"
    first, second = english[0]["changelog_entries"]
    assert (first["title"], first["category"]) == ("Replays work.", "osu! server: replays & more")
    assert second["title"] == "Read this"


async def test_changelog(client, website):
    r = (await client.get("/api/v2/changelog", headers={"Accept-Language": "pl"})).json()
    assert r["streams"][0]["latest_build"]["version"] == "2026.12.22" and len(r["builds"]) == 2
    b = (await client.get("/api/v2/changelog/web/2026.12.22")).json()
    assert b["versions"]["next"] is None and b["versions"]["previous"]["version"] == "2026.12.18"
    assert b["changelog_entries"][0]["title"].startswith("Replays")
    assert (await client.get("/api/v2/changelog/web/1")).status_code == 404
    assert website.count("https://test/changelog/") == 1


async def test_wiki(client, website, tmp_path):
    (tmp_path / "rules-pl.md").write_text(
        "placeholder\nroute:rules-pl\ntitle:Regulamin\n\n> [English version](rules?lang=en)\n\n"
        "Pisz na [czacie](/chat) albo w [Kontakt](#kontakt).\n",
    )
    page = (await client.get("/api/v2/wiki/pl/rules")).json()
    assert page["title"] == "Regulamin" and page["locale"] == "pl"
    assert page["markdown"] == "# Regulamin\n\nPisz na [czacie](https://osu.test/chat) albo w Kontakt."
    index = (await client.get("/api/v2/wiki/pl/Main_page")).json()
    assert index["path"] == "Main_page"
    assert "- [Regulamin](https://osu.test/wiki/rules)" in index["markdown"]
    assert "no page" in (await client.get("/api/v2/wiki/en/Main_page")).json()["markdown"]
    assert (await client.get("/api/v2/wiki/en/rules")).status_code == 404
    assert (await client.get("/api/v2/wiki/en/../../.env")).status_code == 404


async def test_empty_pages(client):
    assert (await client.get("/api/v2/spotlights")).json() == {"spotlights": []}
    assert (await client.get("/api/v2/rankings/kudosu")).json() == {"ranking": []}
    assert (await client.get("/api/v2/news")).json()["news_posts"] == []


async def test_profile_extras(client, fake_data, website):
    user = (await client.get("/api/v2/users/3/osu?key=id")).json()
    assert user["cover_url"].startswith("https://osu.test/banner/3?v=")
    assert user["team"]["short_name"] == "TSG"
    assert user["team"]["flag_url"].startswith("https://lazer.test/api/v2/clans/2/flag.png?v=")
    assert [m["slug"] for m in user["user_achievements"]] == ["osu-combo-500"]
    assert user["badges"][0]["awarded_at"].startswith("2026-11-11")
    assert user["badges"][0]["image_url"] == "https://osu.test/badge/img/a.png"
    assert user["badges"][1]["awarded_at"] == user["join_date"]
    assert user["groups"][0]["short_name"] == "title" and user["discord"] == "nick"
    assert (user["ranked_beatmapset_count"], user["loved_beatmapset_count"]) == (1, 1)
    assert user["favourite_beatmapset_count"] == 2 and user["comments_count"] == 1
    assert user["profile_order"] == [
        "recent_activity", "top_ranks", "medals", "historical", "beatmaps",
    ]
    assert user["is_online"] and user["support_level"] == 1


async def test_cover_without_banner(client, website):
    assert await site.cover_url(5, has_banner=True) == "https://lazer.test/api/v2/covers/default.png"
    website.clear()
    assert await site.cover_url(3, has_banner=False) == await site.cover_url(5, has_banner=True)
    assert website == []  # a missing banner is remembered too
    r = await client.get("/api/v2/covers/default.png")
    assert Image.open(io.BytesIO(r.content)).size == (1200, 300)


async def test_flag(client, fake_data, website):
    r = await client.get("/api/v2/clans/2/flag.png")
    assert r.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(r.content)).size == (240, 120)
    assert (await client.get("/api/v2/clans/9/flag.png")).status_code == 404


async def test_recent_activity(client, fake_data, website):
    (a,) = (await client.get("/api/v2/users/3/recent_activity?limit=6")).json()
    assert a["type"] == "rank" and a["scoreRank"] == "SH" and a["mode"] == "osu"
    assert a["beatmap"] == {"title": "A - T [Expert]", "url": "/b/5286388"}


async def test_favourites(client, fake_data, website, monkeypatch):
    async def described(set_id: int) -> dict | None:
        if set_id != 7:
            return None
        return {
            "id": 7, "artist": "A", "title": "T", "creator": "C", "status": "ranked",
            "beatmaps": [{"id": 70, "mode_int": 0, "status": "ranked"}],
        }

    monkeypatch.setattr(maps, "_described_set", described)
    assert (await client.get("/api/v2/me/beatmapset-favourites")).status_code == 401
    headers = await _login(client)
    r = await client.get("/api/v2/me/beatmapset-favourites", headers=headers)
    assert r.json() == {"beatmapset_ids": [7, 8]}
    assert (await client.get("/api/v2/beatmapsets/7", headers=headers)).json()["has_favourited"]
    assert not (await client.get("/api/v2/beatmapsets/7")).json()["has_favourited"]
    (one,) = (await client.get("/api/v2/users/3/beatmapsets/favourite")).json()
    assert one["id"] == 7 and not one["has_favourited"]
    (one,) = (await client.get("/api/v2/users/3/beatmapsets/favourite", headers=headers)).json()
    assert one["has_favourited"]
    url = "/api/v2/beatmapsets/search?s=favourites"
    assert (await client.get(url)).json()["total"] == 0
    assert (await client.get(url + "&q=a&m=0", headers=headers)).json()["total"] == 1
    assert (await client.get(url + "&q=nope", headers=headers)).json()["total"] == 0
    (one,) = (await client.get(url, headers=headers)).json()["beatmapsets"]
    assert one["has_favourited"]

    async def change(set_id: int, action: str) -> int:
        r = await client.post(
            f"/api/v2/beatmapsets/{set_id}/favourites", headers=headers, data={"action": action},
        )
        return r.status_code

    assert await change(7, "favourite") == 200
    assert fake_data[-1] == ("/v1/lazer/favourite", {"user_id": 3, "set_id": 7, "add": True})
    assert await change(9, "favourite") == 404
    assert await change(9, "unfavourite") == 200 and fake_data[-1][1]["add"] is False
    assert await change(7, "other") == 422


async def test_comments(client, fake_data, website):
    url = "/api/v2/comments?commentable_type=beatmapset&commentable_id=7&page=1&sort=new"
    r = (await client.get(url, headers={"Accept-Language": "pl"})).json()
    assert r["total"] == 1 and r["users"][0]["id"] == 3
    assert r["comments"][0]["message"] == r"**Expert** \<b\>hej\</b\> \[x\]\(y\)"
    assert r["commentable_meta"][0]["current_user_attributes"]["can_new_comment_reason"] is None
    other = (await client.get("/api/v2/comments?commentable_type=build&commentable_id=7")).json()
    assert other["comments"] == []
    form = {"comment[commentable_type]": "beatmapset", "comment[commentable_id]": 7}
    headers = await _login(client)
    text = {"comment[message]": " dobra  mapa "}
    r = await client.post("/api/v2/comments", data={**form, **text}, headers=headers)
    assert [c["id"] for c in r.json()["comments"]] == [1]
    assert fake_data[-2] == ("comment", {"user_id": 3, "set_id": 7, "message": "dobra mapa"})
    for wrong in ({"comment[message]": "x" * 81}, {**text, "comment[parent_id]": 1}):
        r = await client.post("/api/v2/comments", data={**form, **wrong}, headers=headers)
        assert r.status_code == 422
    assert (await client.delete("/api/v2/comments/1", headers=headers)).status_code == 200
    assert fake_data[-1] == ("comment_delete", {"user_id": 3, "comment_id": 1})


async def test_clan_page(client, fake_data, website):
    for key in ("2/osu", "2/", "@TSG/osu"):
        team = (await client.get(f"/api/v2/teams/{key}")).json()
        assert team["leader"]["username"] == "Player One" and team["statistics"]["performance"] == 10
    assert (await client.get("/api/v2/teams/9/osu")).status_code == 404


async def test_blocks(client, fake_data, website):
    headers = await _login(client)
    (blocked,) = (await client.get("/api/v2/blocks", headers=headers)).json()
    assert blocked["relation_type"] == "block" and blocked["target"]["id"] == 3
    assert (await client.post("/api/v2/blocks?target=3", headers=headers)).status_code == 422
    assert (await client.post("/api/v2/blocks?target=9", headers=headers)).status_code == 404
    assert (await client.delete("/api/v2/blocks/9", headers=headers)).status_code == 200


async def test_what_players_send_in(client, fake_data):
    headers = await _login(client)
    report = {"reportable_type": "user", "reportable_id": 9, "reason": "Cheating", "comments": "x"}
    assert (await client.post("/api/v2/reports", data=report, headers=headers)).status_code == 204
    assert fake_data[-1][1]["target_id"] == 9 and fake_data[-1][1]["reason"] == "Cheating"
    for content, code in ((b"\xff\xd8\xff...", 200), (b"GIF89a", 422)):
        files = {"screenshot": ("screenshot", content)}
        r = await client.post("/api/v2/screenshots", files=files, headers=headers)
        assert r.status_code == code
    assert (await client.post("/api/v2/client-errors", json={"type": "E"})).status_code == 401


async def test_training_center(client, fake_data):
    play = {"replay": "0" * 32, "map_md5": "1" * 32, "played_at": 1_790_000_000, "score": 5, "max_combo": 3, "misses": 0, "data": ";;;;;;;;"}
    assert (await client.post("/api/v2/tsg/training/plays", json={"plays": [play]})).status_code == 401
    headers = await _login(client)
    assert (await client.post("/api/v2/tsg/training/plays", json={"plays": [play]}, headers=headers)).status_code == 200
    path, sent = fake_data[-1]
    # always the player of the token, whatever is sent
    assert path == "training_import" and sent["user_id"] == 3 and sent["plays"] == [play]
    for wrong in ({**play, "replay": "x"}, {**play, "data": "1" * 3000}):
        assert (await client.post("/api/v2/tsg/training/plays", json={"plays": [wrong]}, headers=headers)).status_code == 422
    assert (await client.post("/api/v2/tsg/training/plays", json={"plays": [play] * 201}, headers=headers)).status_code == 422
    assert (await client.get("/api/v2/tsg/training?ask=true", headers=headers)).status_code == 200
    assert fake_data[-1] == ("training_profile", {"user_id": 3, "ask": True})
    practice = "/api/v2/tsg/training/practice"
    assert (await client.get(f"{practice}?skill=speed&mods=HD&mods=DT&harder=2", headers=headers)).status_code == 200
    assert fake_data[-1] == (
        "training_practice", {"user_id": 3, "skill": "speed", "mods": ["HD", "DT"], "harder": 2, "seed": 0},
    )
    for wrong in ("skill=cooking", "mods=RX", "mods=EZ&mods=HR"):
        assert (await client.get(f"{practice}?{wrong}", headers=headers)).status_code == 422
    assert (await client.get("/api/v2/tsg/training/plays", headers=headers)).status_code == 200
    assert (await client.delete("/api/v2/tsg/training/plays", headers=headers)).status_code == 204
    assert fake_data[-1] == ("training_clear", {"user_id": 3})
    r = await client.put("/api/v2/tsg/training/playcounts", json={"plays": {"2024-02": 300}}, headers=headers)
    assert r.status_code == 204
    assert (await client.get("/api/v2/tsg/training/plan?harder=-2&seed=7", headers=headers)).status_code == 200
    assert fake_data[-1] == ("training_plan", {"user_id": 3, "harder": -2, "seed": 7, "changes": []})
    r = await client.get("/api/v2/tsg/training/plan?change=small:1:3&change=streams:-20:0", headers=headers)
    assert r.status_code == 200 and fake_data[-1][1]["changes"] == [
        {"task": "small", "harder": 1, "seed": 3}, {"task": "streams", "harder": -10, "seed": 0},
    ]
    assert (await client.get("/api/v2/tsg/training/plan?change=all:1:3", headers=headers)).status_code == 422
    assert (await client.get("/api/v2/tsg/training/plan?harder=50", headers=headers)).status_code == 422
    r = await client.post("/api/v2/tsg/training/plan", json={"task": "stay", "done": True}, headers=headers)
    assert r.status_code == 204 and fake_data[-1] == ("training_tick", {"user_id": 3, "task": "stay", "done": True})
    r = await client.post("/api/v2/tsg/training/plan", json={"task": "all", "done": True}, headers=headers)
    assert r.status_code == 422
    r = await client.put("/api/v2/tsg/training/playcounts", json={"plays": {"2024-02": 300}}, headers=headers)
    assert r.status_code == 204 and fake_data[-1] == ("training_playcounts", {"user_id": 3, "plays": {"2024-02": 300}})


async def test_same_error_is_one_error(client, fake_data):
    headers = await _login(client)
    stack = "System.E: a {}\n   at osu.A.b(Int32 c) in C:\\x\\A.cs:line {}\n   at osu.C.<>c__DisplayClass{}_0.<d>b__1()"
    found = []
    for numbers in ((1, 2, 3), (4, 5, 6)):
        error = {"type": "System.E", "message": "a", "stack": stack.format(*numbers)}
        r = await client.post("/api/v2/client-errors", json=error, headers=headers)
        assert r.status_code == 204
        found.append(fake_data[-1][1]["fingerprint"])
    assert found[0] == found[1]


async def test_tags(client, fake_data):
    headers = await _login(client)
    tags = (await client.get("/api/v2/tags")).json()["tags"]
    assert len({t["name"] for t in tags}) == len(tags) > 30
    assert (await client.put("/api/v2/beatmaps/7/tags/9", headers=headers)).status_code == 204
    assert fake_data[-1][1] == {"user_id": 3, "map_id": 7, "tag_id": 9, "add": True}
    assert (await client.delete("/api/v2/beatmaps/7/tags/9", headers=headers)).status_code == 204
    assert (await client.put("/api/v2/beatmaps/7/tags/999", headers=headers)).status_code == 404

    from app.services import tags as service

    found = await service.on_set({"id": 1, "beatmaps": [{"id": 7}]}, 3)
    assert found["beatmaps"][0]["top_tag_ids"] == [{"tag_id": 9, "count": 2}]
    assert found["beatmaps"][0]["current_user_tag_ids"] == [9]
    assert [t["id"] for t in found["related_tags"]] == [9]
    assert service.searched('tag=""aim/jumps""') == 1 and service.searched('tag="x"') == 0
    assert service.searched("camellia") is None


async def test_players_of_stable_are_online(fake_data, monkeypatch):
    from app.api.hubs import metadata
    from app.protocol.enums import UserActivityType
    from app.protocol.models import UserActivity

    sent = []

    async def send(socket, msgpack, target, args):
        sent.append((socket, target, args[0], args[1] is not None))

    monkeypatch.setattr(metadata, "send_invocation", send)
    monkeypatch.setattr(metadata, "elsewhere", {8: metadata.from_stable({"action": "idle"})})
    playing = UserActivity(
        activity_type=UserActivityType.IN_SOLO_GAME, beatmap_id=-1, beatmap_display_title="X", ruleset_id=2,
    )
    conn = metadata.MetadataConnection(
        connection_id="a", websocket="s", user_id=6, watching_presence=True,
        friends=frozenset({5}), activity=playing, ip="192.0.2.1",
    )
    monkeypatch.setattr(metadata, "connections", {"a": conn})
    monkeypatch.setattr(metadata, "user_connections", {6: "a"})
    await metadata.sync_with_stable()
    row = {"user_id": 6, "action": "playing", "text": "X", "map_id": 0, "mode": 2, "ip": "192.0.2.1"}
    row |= {"watching": 0, "mods": 0}
    assert fake_data[-1] == ("/v1/lazer/online", {"online": [row]})
    # 8 left, 5 came, 6 is here and in stable: shown as here
    assert sent == [
        ("s", "UserPresenceUpdated", 8, False), ("s", "UserPresenceUpdated", 5, True),
        ("s", "FriendPresenceUpdated", 5, True),
    ]
    assert metadata.elsewhere[5].activity.ruleset_playing_verb == "Bashing drums"
    sent.clear()
    await metadata.sync_with_stable()
    assert sent == []


async def test_search_players(client, fake_data, website):
    headers = await _login(client)
    r = (await client.get("/api/v2/search?mode=user&query=play", headers=headers)).json()
    assert r["user"]["total"] == 1 and r["user"]["data"][0]["username"] == "Player One"


async def test_medal_message():
    from app.api.v2 import notifications

    class Socket:
        sent: list = []

        async def send_text(self, text: str) -> None:
            self.sent.append(text)

    socket = Socket()
    notifications._connected[3] = {socket}
    medal = {"id": 21, "file": "osu-combo-500", "name": "500 Combo", "desc": "d"}
    await notifications.send_medal(3, medal)
    await notifications.send_medal(4, medal)
    notifications._connected.clear()
    assert len(socket.sent) == 1 and '"slug": "osu-combo-500"' in socket.sent[0]


async def test_last_seen_in_lazer(client, fake_data, website, db_session):
    from datetime import UTC
    from datetime import datetime
    from datetime import timedelta

    from app.models.user import User

    headers = await _login(client)
    mirror = await db_session.get(User, 3)
    old = datetime.now(UTC) - timedelta(hours=1)
    mirror.last_visit = old
    await db_session.commit()
    me = (await client.get("/api/v2/me", headers=headers)).json()
    assert datetime.fromisoformat(me["last_visit"]) > old + timedelta(minutes=59)


async def test_beatmaps_by_ids(client, monkeypatch):
    from app.services.bancho import BanchoUnavailable

    async def lookup(map_id: int) -> dict | None:
        if map_id == 5:
            raise BanchoUnavailable
        return {"id": map_id} if map_id == 4 else None

    monkeypatch.setattr(maps, "lookup", lookup)
    r = await client.get("/api/v2/beatmaps/?ids[]=3&ids[]=4&ids[]=5&ids[]=x")
    assert r.json() == {"beatmaps": [{"id": 4}]}


async def test_friends_after_a_restart_of_bancho(monkeypatch):
    """Somebody who connects while bancho starts gets the friends a moment later."""
    from app.api.hubs import metadata
    from app.services.bancho import BanchoUnavailable

    sent, answers = [], [BanchoUnavailable(), {5}]

    async def friend_ids(user_id):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def send(conn, target, user_id, data):
        sent.append((target, user_id, data is not None))

    async def nothing():
        if not answers:
            raise asyncio.CancelledError

    me = metadata.MetadataConnection(connection_id="me", websocket=None, user_id=3)
    friend = metadata.MetadataConnection(connection_id="friend", websocket=None, user_id=5)
    monkeypatch.setattr(metadata, "connections", {"me": me, "friend": friend})
    monkeypatch.setattr(metadata, "user_connections", {3: "me", 5: "friend"})
    monkeypatch.setattr(metadata.bancho_data, "friend_ids", friend_ids)
    monkeypatch.setattr(metadata, "_send_presence", send)
    monkeypatch.setattr(metadata, "sync_with_stable", nothing)
    monkeypatch.setattr(metadata, "SYNC_SECONDS", 0)

    await metadata.refresh_friends(3)
    assert me.friends_missing and not sent
    with pytest.raises(asyncio.CancelledError):
        await metadata.keep_in_sync()
    assert not me.friends_missing and sent == [("FriendPresenceUpdated", 5, True)]


def _wiki(tmp_path, monkeypatch, text: str, english: bool = False) -> str:
    monkeypatch.setattr(get_settings(), "docs_path", str(tmp_path))
    monkeypatch.setattr(get_settings(), "site_url", "https://osu.test")
    (tmp_path / f"connect{'' if english else '-pl'}.md").write_text(text, encoding="utf-8")
    return site.wiki_page("connect", english)["markdown"]


def test_wiki_headings_do_not_crash_the_game(tmp_path, monkeypatch):
    """The game crashes on a heading of level 3 before the first one of level 2."""
    page = _wiki(tmp_path, monkeypatch, (
        "# Tytuł\n\n### 1. Konto\n\n```\n# komentarz\n```\n\n### 2. Gra\n\n# Dalej\n\n### Pod"))
    assert page.startswith("# Tytuł\n\n## 1. Konto")
    assert "\n# komentarz\n" in page and "\n## 2. Gra" in page and "\n## Dalej" in page
    assert "\n### Pod" in page
    page = _wiki(tmp_path, monkeypatch, "Wstęp\n\n## Raz\n\n### Dwa")
    assert page.startswith("# connect\n\nWstęp") and "\n## Raz" in page and "\n### Dwa" in page


def test_wiki_text_for_the_game(tmp_path, monkeypatch):
    page = _wiki(tmp_path, monkeypatch, (
        "> [!TIP]\n> Rada\n\n[Zasady](/docs/rules#a) i https://a.test/b, `https://c.test` oraz "
        "[link](https://d.test). Literka ᴸ."))
    assert "> **Wskazówka:** Rada" in page and "[!TIP]" not in page
    assert "[Zasady](https://osu.test/wiki/rules)" in page
    assert "[https://a.test/b](https://a.test/b)," in page
    assert "`https://c.test`" in page and "[link](https://d.test). Literka L." in page


async def test_notifications_of_the_website(client, fake_data, website):
    assert (await client.get("/api/v2/tsg/notifications")).status_code == 401
    headers = await _login(client)
    found = (await client.get("/api/v2/tsg/notifications", headers=headers)).json()
    # oldest first, without the type this server does not know
    assert [n["id"] for n in found] == [5, 6, 8]
    assert found[2]["text"] == "B took your #1 on A - T {x}." and found[2]["url"] == "https://osu.test/b/1"
    assert found[1]["text"] == "Your replay on M was rejected." and found[1]["url"] is None
    polish = (await client.get(
        "/api/v2/tsg/notifications", headers={**headers, "Accept-Language": "pl-PL"},
    )).json()
    assert polish[0]["text"] == "Twoja mapa M ma teraz status: Do aktualizacji."
    assert polish[2]["text"] == "B zabrał ci #1 na A - T {x}."


async def test_game_is_told_about_new_notifications(fake_data, monkeypatch):
    from app.api.v2 import notifications

    class Socket:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_text(self, text: str) -> None:
            self.sent.append(text)

    socket = Socket()
    monkeypatch.setattr(notifications, "_connected", {3: {socket}})
    monkeypatch.setattr(notifications, "_told", {99: 5})
    await notifications._tell_about_new()
    await notifications._tell_about_new()  # the same one is not announced again
    assert len(socket.sent) == 1 and "tsg.notifications" in socket.sent[0]
    assert notifications._told == {3: 8}


async def test_status_of_maps(client, fake_data, monkeypatch):
    import asyncio

    from fastapi import HTTPException

    from app.api.v2 import beatmaps
    from app.services import bancho_data
    from app.services import maps

    sent, told = [], []

    async def write(path, *, timeout=None, **payload):
        if payload.get("map_id") == 403:
            raise HTTPException(403, detail="You can't do that right now")
        sent.append((path, payload))
        return {"set_id": 5, "changed": [7], "failed": [8]}

    async def tell(ids):
        told.append(ids)

    async def get_set(set_id):
        return {"id": set_id, "status": "loved", "beatmaps": []}

    monkeypatch.setattr(bancho_data, "write", write)
    monkeypatch.setattr(beatmaps, "broadcast_beatmap_updates", tell)
    monkeypatch.setattr(maps, "get_set", get_set)

    url = "/api/v2/beatmaps/7/status?status=loved"
    assert (await client.put(url)).status_code == 401
    headers = await _login(client)
    r = await client.put(url, headers=headers)
    assert r.json()["id"] == 5 and r.json()["tsg_not_changed"] == [8]
    assert sent[-1] == ("map_status", {"user_id": 3, "status": 5, "map_id": 7})
    await client.put("/api/v2/beatmapsets/5/status?status=pending", headers=headers)
    assert sent[-1] == ("map_status", {"user_id": 3, "status": 0, "set_id": 5})
    await asyncio.sleep(0)  # told in the background
    assert told == [[5], [5]]
    assert (await client.put("/api/v2/beatmaps/7/status?status=best", headers=headers)).status_code == 422
    assert (await client.put("/api/v2/beatmaps/403/status?status=loved", headers=headers)).status_code == 403
    assert len(sent) == 2


async def test_statuses_of_a_big_set(monkeypatch):
    from app.services import bancho_data
    from app.services import maps
    from app.services.bancho import BanchoUnavailable

    asked = []
    known = {str(i): 5 for i in range(1, 150)}

    async def described(set_id):
        return {"id": set_id, "status": "graveyard",
                "beatmaps": [{"id": i, "status": "graveyard"} for i in range(1, 151)]}

    async def lazer(path, **payload):
        asked.append((path, payload))
        if known is None:
            raise BanchoUnavailable
        return {"statuses": known}

    monkeypatch.setattr(maps, "_described_set", described)
    monkeypatch.setattr(bancho_data, "_lazer", lazer)
    found = await maps.get_set(7)
    assert asked == [("set_statuses", {"set_id": 7})]  # one question, not 150
    assert {b["status"] for b in found["beatmaps"][:149]} == {"loved"}
    assert found["beatmaps"][149]["status"] == "graveyard"  # unknown here, stays as described
    assert found["status"] == "loved"
    known = None
    assert (await maps.get_set(7))["status"] == "graveyard"


def test_announcement_of_the_admin():
    from app.services import notices

    # shown as written, also with brackets in it
    assert notices.text("announcement", {"text": "Restart {now} at 20:00"}, english=False) == "Restart {now} at 20:00"


async def test_replay_file_only_for_bancho(client, monkeypatch):
    import httpx

    from app.api import internal
    from app.core.config import get_settings

    asked = []

    class Rules:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass

        async def post(self, path, json):
            asked.append((path, json["beatmap_id"]))
            return httpx.Response(200, json={"refused": None, "score": 5, "osr": "x"})

    monkeypatch.setattr(get_settings(), "bancho_lazer_key", "secret")
    file = {"osr": "AA==", "osu": "AA==", "beatmap_id": 7, "user_id": 3, "username": "a"}
    url = "/internal/replay_file"
    assert (await client.post(url, json=file)).status_code == 404
    assert (await client.post(url, json=file, headers={"X-Lazer-Key": "other"})).status_code == 404
    monkeypatch.setattr(internal.httpx, "AsyncClient", Rules)
    r = await client.post(url, json=file, headers={"X-Lazer-Key": "secret"})
    assert r.status_code == 200 and r.json() == {"refused": None, "score": 5}
    assert asked == [("/file", 7)]


async def test_look_for_videos(client, fake_data, tmp_path, monkeypatch):
    import io
    import json
    import os
    import zipfile

    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "looks_path", str(tmp_path / "render"))
    look = {"has_skin": True, "skin": "Mine", "dim": 0.7, "beatmap_colours": False}
    assert (await client.post("/api/v2/tsg/videos/look", json=look)).status_code == 401
    assert (await client.put("/api/v2/tsg/videos/skin", content=b"x")).status_code == 401
    headers = await _login(client)
    assert (await client.post("/api/v2/tsg/videos/look", json=look, headers=headers)).status_code == 409
    assert (await client.put("/api/v2/tsg/videos/skin", content=b"not a skin", headers=headers)).status_code == 422
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("cursor.png", b"x")
    old = tmp_path / "render" / "9.osk"
    old.write_bytes(b"old")
    os.utime(old, (1, 1))
    assert (await client.put("/api/v2/tsg/videos/skin", content=archive.getvalue(), headers=headers)).status_code == 204
    assert (await client.post("/api/v2/tsg/videos/look", json=look, headers=headers)).status_code == 204
    # always the player of the token; what was not sent is not written, and nothing old or half sent is left
    assert sorted(p.name for p in (tmp_path / "render").iterdir()) == ["3.json", "3.osk"]
    assert json.loads((tmp_path / "render" / "3.json").read_text()) == look
    for wrong in ({"dim": 2}, {"skin": "x" * 200}):
        assert (await client.post("/api/v2/tsg/videos/look", json=wrong, headers=headers)).status_code == 422
