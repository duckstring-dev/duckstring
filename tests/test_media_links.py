"""Signed Media links (``duckstring.app.media_link``): an App line's Media files, served by the Catchment's App proxy
to whoever holds an unexpired link, without a key and without reaching the App."""

from __future__ import annotations

import io
import time
from urllib.parse import urlsplit

import pytest
from test_app import _deploy

from duckstring.app import MEDIA_LINK_ENV, media_link, media_link_signature

_TOML = ('[pond]\nname = "gallery"\nversion = "1.0.0"\ntype = "app"\n\n[app]\n'
         'command = "python -c \'import time; time.sleep(60)\'"\nstate = "none"\nmedia = true\n')


def test_a_link_is_signed_with_the_lines_key_and_names_its_expiry(monkeypatch):
    monkeypatch.setenv(MEDIA_LINK_ENV, "k")
    monkeypatch.setenv("DUCKSTRING_APP_PATH", "/apps/gallery/v1")
    link = media_link("photos/a b.png", expires_in=60)
    url = urlsplit(link)
    assert url.path == "/apps/gallery/v1/_duckstring/media/photos/a%20b.png"
    query = dict(p.split("=", 1) for p in url.query.split("&"))
    assert abs(int(query["e"]) - (time.time() + 60)) < 5
    assert query["s"] == media_link_signature("k", "photos/a b.png", int(query["e"]))
    with pytest.raises(ValueError):
        media_link("../secret")


def test_a_link_needs_a_catchment_or_an_edge(monkeypatch):
    monkeypatch.delenv(MEDIA_LINK_ENV, raising=False)
    with pytest.raises(RuntimeError, match="Catchment or an Edge"):
        media_link("a.png")


def test_the_catchment_serves_a_valid_link_without_a_key_and_refuses_others(tmp_path):
    from fastapi.testclient import TestClient

    from duckstring.catchment.app import create_app
    from duckstring.catchment.auth import generate

    app = create_app(tmp_path)
    with TestClient(app) as client:
        keys = generate(app.state.driver.db)
        full = {"Authorization": f"Bearer {keys['full']}"}
        assert _deploy(client, "gallery", {"pond.toml": _TOML}, headers=full).status_code == 200
        media = app.state.driver.media
        media.ensure_line("gallery", 1)
        media.write("gallery", 1, "photos/a b.png", io.BytesIO(b"PNG!"))
        key = media.link_key("gallery", 1)
        assert key == media.link_key("gallery", 1) != media.link_key("gallery", 2)

        def link(path: str, expires: int, sig: str | None = None) -> str:
            sig = sig or media_link_signature(key, path, expires)
            return f"/apps/gallery/v1/_duckstring/media/{path.replace(' ', '%20')}?e={expires}&s={sig}"

        later = int(time.time()) + 60
        r = client.get(link("photos/a b.png", later))  # no key: the signature is the permission
        assert r.status_code == 200 and r.content == b"PNG!" and r.headers["content-type"] == "image/png"
        assert client.head(link("photos/a b.png", later)).headers["content-length"] == "4"
        assert client.get(link("photos/a b.png", later, sig="forged")).status_code == 403
        assert client.get(link("photos/a b.png", int(time.time()) - 1)).status_code == 403
        assert client.get(link("photos/missing.png", later)).status_code == 404
        # Another line's key doesn't open this one's files, and anything else under the App still needs a key.
        other = media_link_signature(media.link_key("gallery", 2), "photos/a b.png", later)
        assert client.get(link("photos/a b.png", later, sig=other)).status_code == 403
        assert client.get("/apps/gallery/v1/").status_code == 401
