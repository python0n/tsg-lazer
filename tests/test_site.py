"""What the game shows from the website: profile extras, changelog, wiki, favourites, comments."""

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
    assert page["markdown"] == "Pisz na [czacie](https://osu.test/chat) albo w Kontakt."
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
    reason = r["commentable_meta"][0]["current_user_attributes"]["can_new_comment_reason"]
    assert reason.startswith("Komentarze") and reason.endswith("osu.test")
    other = (await client.get("/api/v2/comments?commentable_type=build&commentable_id=7")).json()
    assert other["comments"] == []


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
