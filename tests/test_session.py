"""The web UI's sign-in (routes/session.py): the key lives in httponly cookies, never in the page's storage. The API
cookie is used only with the UI's header and not from an App's page; the App gate's cookie is set beside it."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from duckstring.catchment import auth
from duckstring.catchment.app import create_app

pytestmark = pytest.mark.timeout(10)

UI = {"x-duckstring-ui": "1"}


@pytest.fixture
def laddered(tmp_path):
    app = create_app(tmp_path)
    keys = auth.generate(app.state.db)
    with TestClient(app) as client:
        yield client, keys


def _set_cookies(response) -> dict[str, str]:
    return {h.split("=", 1)[0]: h for h in response.headers.get_list("set-cookie")}


def test_signing_in_sets_httponly_cookies_for_the_api_and_the_apps(laddered):
    client, keys = laddered
    r = client.post("/api/session", json={"key": keys["demand"]}, headers=UI)
    assert r.status_code == 200 and r.json() == {"access_level": "demand"}
    cookies = _set_cookies(r)
    session = cookies["duckstring_session"]
    assert "HttpOnly" in session and "SameSite=strict" in session and "Path" not in session
    app_cookie = cookies["duckstring_key"]
    assert "HttpOnly" in app_cookie and "Path=/apps/" in app_cookie

    status = client.get("/api/status", headers=UI)
    assert status.status_code == 200
    assert status.json()["access_level"] == "demand" and status.json()["signed_in"] is True


def test_a_bad_key_does_not_sign_in(laddered):
    client, _ = laddered
    r = client.post("/api/session", json={"key": "nope"}, headers=UI)
    assert r.status_code == 401 and "set-cookie" not in r.headers


def test_signing_in_needs_the_ui_header(laddered):
    client, keys = laddered
    r = client.post("/api/session", json={"key": keys["full"]})
    assert r.status_code == 403 and "set-cookie" not in r.headers


def test_the_cookie_is_ignored_without_the_ui_header_or_from_an_apps_page(laddered):
    client, keys = laddered
    client.post("/api/session", json={"key": keys["full"]}, headers=UI)
    assert client.get("/api/status").status_code == 401
    from_app = {**UI, "referer": "http://testserver/apps/dash/v1/"}
    assert client.get("/api/status", headers=from_app).status_code == 401
    from_ui = {**UI, "referer": "http://testserver/"}
    assert client.get("/api/status", headers=from_ui).status_code == 200


def test_a_bearer_key_still_works_and_is_not_a_session(laddered):
    client, keys = laddered
    r = client.get("/api/status", headers={"Authorization": f"Bearer {keys['read']}"})
    assert r.status_code == 200 and r.json()["signed_in"] is False


def test_signing_out_clears_both_cookies(laddered):
    client, keys = laddered
    client.post("/api/session", json={"key": keys["full"]}, headers=UI)
    r = client.delete("/api/session", headers=UI)
    assert r.status_code == 200
    cleared = _set_cookies(r)
    assert set(cleared) == {"duckstring_session", "duckstring_key"}
    assert all("Max-Age=0" in v for v in cleared.values())
    assert client.get("/api/status", headers=UI).status_code == 401


def test_a_rotated_key_ends_the_session(laddered):
    client, keys = laddered
    client.post("/api/session", json={"key": keys["full"]}, headers=UI)
    assert client.post("/api/catchment/keys/rotate", json={"levels": ["full"]}, headers=UI).status_code == 200
    assert client.get("/api/status", headers=UI).status_code == 401


def test_an_open_catchment_needs_no_session(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        r = client.post("/api/session", json={"key": "anything"}, headers=UI)
        assert r.status_code == 200 and "set-cookie" not in r.headers
        assert client.get("/api/status").json()["signed_in"] is False
