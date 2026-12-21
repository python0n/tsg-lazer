"""Logging in with a bancho account."""

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.core.config import get_settings
from app.main import app
from app.models.user import User

S = get_settings()
CLIENT = {"client_id": S.oauth_client_id, "client_secret": S.oauth_client_secret}


async def _login(client, password="secret", **extra):
    form = {"grant_type": "password", "username": "Player One", "password": password}
    return await client.post("/oauth/token", data={**form, **CLIENT, **extra})


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def test_login_keeps_bancho_id(client, db_session, fake_data):
    r = await _login(client)
    assert r.status_code == 200
    me = await client.get("/api/v2/me", headers=_auth(r.json()["access_token"]))
    assert me.status_code == 200
    assert (me.json()["id"], me.json()["username"]) == (3, "Player One")
    # no last_visit = the client shows the player as "appear offline"
    assert me.json()["last_visit"] and me.json()["last_visit"].endswith(("Z", "+00:00"))
    row = (await db_session.execute(select(User))).scalar_one()
    assert row.password_hash == "!" and row.country_acronym == "PL"
    assert (await _login(client)).status_code == 200  # second login, same row


async def test_wrong_password(client, fake_bancho):
    r = await _login(client, password="nope")
    assert r.status_code == 401 and r.json()["hint"]


async def test_unknown_client(client, fake_bancho):
    assert (await _login(client, client_secret="x")).status_code == 401


async def test_restricted_cannot_log_in(client, fake_bancho):
    fake_bancho.account = replace(fake_bancho.account, priv=2)
    assert (await _login(client)).status_code == 403


async def test_token_dies_with_restriction_and_password_change(client, fake_bancho):
    token = (await _login(client)).json()["access_token"]
    good = fake_bancho.account
    for changed in (replace(good, priv=2), replace(good, key_version=222), None):
        fake_bancho.account = changed
        assert (await client.get("/api/v2/me", headers=_auth(token))).status_code == 401


async def test_token_types_do_not_mix(client, fake_bancho):
    t = (await _login(client)).json()
    assert (await client.get("/api/v2/me", headers=_auth(t["refresh_token"]))).status_code == 401
    form = {"grant_type": "refresh_token", **CLIENT}
    bad = await client.post("/oauth/token", data={**form, "refresh_token": t["access_token"]})
    ok = await client.post("/oauth/token", data={**form, "refresh_token": t["refresh_token"]})
    assert (bad.status_code, ok.status_code) == (401, 200)


async def test_bancho_down_lets_nobody_in(client, fake_bancho):
    token = (await _login(client)).json()["access_token"]
    fake_bancho.down = True
    assert (await _login(client)).status_code == 503
    assert (await client.get("/api/v2/me", headers=_auth(token))).status_code == 503


async def test_account_endpoints_are_gone(client, fake_bancho):
    token = (await _login(client)).json()["access_token"]
    for method, path in (
        ("POST", "/api/v2/users"), ("POST", "/api/v2/me/password"), ("PATCH", "/api/v2/me"),
        ("POST", "/api/v2/me/avatar"), ("GET", "/api/v2/admin/users"),
        ("POST", "/api/v2/password-reset/x"), ("POST", "/metadata/trigger-refresh"),
    ):
        r = await client.request(method, path, headers=_auth(token))
        assert r.status_code in (404, 405), path


async def test_no_score_token_while_scores_are_off(client, fake_bancho):
    token = (await _login(client)).json()["access_token"]
    r = await client.post(
        "/api/v2/beatmaps/1/solo/scores", data={"beatmap_hash": "a" * 32}, headers=_auth(token),
    )
    assert r.status_code == 503


@pytest.mark.parametrize("hub", ["spectator", "metadata", "multiplayer"])
async def test_hubs_need_a_token(client, fake_bancho, hub):
    assert (await client.post(f"/{hub}/negotiate")).status_code == 401
    token = (await _login(client)).json()["access_token"]
    assert (await client.post(f"/{hub}/negotiate", headers=_auth(token))).status_code == 200


@pytest.mark.parametrize(
    "path", ["/spectator", "/metadata", "/multiplayer", "/api/v2/notifications/websocket"],
)
def test_sockets_need_a_token(fake_bancho, path):
    with pytest.raises(WebSocketDisconnect), TestClient(app).websocket_connect(path):
        pass
