"""Edge Shares and Edge Ducts (plans/edge-shares.md): a Catchment keeps some Pond lines in an Edge's storage after
every Run, and another Catchment draws them from that storage without calling the first."""

from __future__ import annotations

import io
import json
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import edge_fake_compute
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.timeout(60)

KEY = "full-key-for-share-tests"
_SOURCE_TOML = '[pond]\nname = "sales"\nversion = "1.2.0"\n'
_SOURCE_PY = "from duckstring import ripple\n\n@ripple\ndef revenue(pond):\n    pass\n"
_APP_TOML = ('[pond]\nname = "dash"\nversion = "1.0.0"\ntype = "app"\n\n[sources]\nsales = "1.0.0"\n\n'
             '[app]\ncommand = "python serve.py"\nstate = "none"\n')


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def _deploy(client, name: str, files: dict[str, str], version: str = "1.0.0"):
    r = client.post("/api/deploy", files={"pond": ("pond.zip", _zip(files), "application/zip")},
                    data={"name": name, "version": version, "type": "pond"})
    assert r.status_code == 200, r.text


def _publish_source(root: Path, f: datetime, rows: int = 4) -> Path:
    """The Source line's published state at ``f``: one more version of ``revenue`` and the sidecar."""
    from duckstring.trickle import part_name

    data = root / "ponds" / "sales" / "m1" / "data"
    (data / "revenue__v").mkdir(parents=True, exist_ok=True)
    path = data / "revenue__v" / part_name(f)
    duckdb.connect().execute(f"COPY (SELECT range AS id FROM range({rows})) TO '{path}' (FORMAT PARQUET)")
    (data / "_trickle.json").write_text(json.dumps({"revenue": {"mode": "overwrite", "f": f.isoformat()},
                                                    "_duckstring_run": {"f": f.isoformat()}}))
    return data


def _source_ran(client, f: datetime, rows: int = 4) -> None:
    """``sales`` completed a Run at ``f``, for its own reasons: nothing downstream asked."""
    driver = client.app.state.driver
    _publish_source(client.app.state.root, f, rows)
    with driver.lock:
        ps = driver.state.pond_states["sales@1"]
        ps.start_f = ps.end_f = ps.changed_f = f
    driver.scheduler_tick()


def _wait_for(predicate, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def _read_json(path: Path):
    return json.loads(path.read_text()) if path.is_file() else None


@pytest.fixture
def source(tmp_path):
    """A source Catchment with an Edge (storage only) and the ``sales`` line deployed."""
    with TestClient(create_app(tmp_path / "source")) as client:
        r = client.post("/api/catchment/edges", json={"name": "cdn", "storage": str(tmp_path / "edge")})
        assert r.status_code == 200, r.text
        _deploy(client, "sales", {"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}, version="1.2.0")
        yield client


def create_app(root, **kw):
    from duckstring.catchment.app import create_app as make

    return make(root, **kw)


# ─── copies follow publishes ───────────────────────────────────────────────────


def test_an_edge_apps_copy_follows_a_source_run_nobody_asked_for(tmp_path, monkeypatch):
    monkeypatch.setenv("DUCKSTRING_TEST_EDGE_TOKEN", "t")
    edge_fake_compute.SYNCS.clear()
    edge_dir = tmp_path / "edge"
    with TestClient(create_app(tmp_path / "root")) as client:
        r = client.post("/api/catchment/edges", json={
            "name": "cdn", "storage": str(edge_dir), "compute": "edge_fake_compute:FakeCompute",
            "token": "${env:DUCKSTRING_TEST_EDGE_TOKEN}", "url": "https://apps.example.com"})
        assert r.status_code == 200, r.text
        _deploy(client, "sales", {"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}, version="1.2.0")
        _deploy(client, "dash", {"pond.toml": _APP_TOML, "serve.py": "print('hi')\n"})
        f = datetime.now(timezone.utc) - timedelta(minutes=1)
        _source_ran(client, f)
        fresh = edge_dir / "apps" / "dash" / "m1" / "freshness.json"
        assert _wait_for(lambda: (_read_json(fresh) or {}).get("sources", {}).get("sales")) == f.isoformat()
        f2 = f + timedelta(seconds=30)
        _source_ran(client, f2)
        assert _wait_for(lambda: (_read_json(fresh) or {}).get("sources", {}).get("sales") == f2.isoformat())


# ─── the source side ───────────────────────────────────────────────────────────


def test_a_share_keeps_its_lines_in_the_edge_after_every_run(source, tmp_path):
    driver = source.app.state.driver
    r = source.post("/api/shares", json={"name": "open", "edge": "cdn", "lines": ["sales"]})
    assert r.status_code == 200, r.text
    assert r.json()["key"] is None and not r.json()["share"]["requests"]
    share = tmp_path / "edge" / "shares" / "open"
    manifest = json.loads((share / "share.json").read_text())
    assert manifest["share"] == "open" and manifest["lines"] == ["sales@1"] and manifest["requests"] is None
    assert "share:open:sales@1" in driver.meta and driver.state.pond_states["share:open:sales@1"].standing_wake

    f = datetime.now(timezone.utc) - timedelta(minutes=1)
    _source_ran(source, f)
    fresh = share / "sales" / "m1" / "freshness.json"
    got = _wait_for(lambda: _read_json(fresh))
    assert got["freshness"] == f.isoformat() and got["changed"] == f.isoformat() and got["version"] == "1.2.0"
    assert (share / "sales" / "m1" / "data" / "_trickle.json").is_file()
    assert len(list((share / "sales" / "m1" / "data" / "revenue__v").iterdir())) == 1
    line = source.get("/api/shares").json()["shares"][0]["lines"][0]
    assert line == {"pond": "sales", "major": 1, "deployed": True, "copy": "share:open:sales@1",
                    "freshness": f.isoformat(), "failed": False}

    assert source.delete("/api/shares/open").status_code == 200
    assert not share.exists() and "share:open:sales@1" not in driver.meta
    with driver.lock:
        assert driver.db.execute("SELECT COUNT(*) FROM share_copy").fetchone()[0] == 0


def test_a_share_is_refused_what_it_cant_hold(source):
    bad = [({"name": "a/b", "edge": "cdn", "lines": ["sales@1"]}, "name"),
           ({"name": "s", "edge": "nowhere", "lines": ["sales@1"]}, "no Edge"),
           ({"name": "s", "edge": "cdn", "lines": ["ghost"]}, "isn't deployed")]
    for body, why in bad:
        r = source.post("/api/shares", json=body)
        assert r.status_code == 422 and why in r.text, r.text
    assert source.post("/api/shares", json={"name": "s", "edge": "cdn", "lines": ["sales"]}).status_code == 200
    r = source.delete("/api/catchment/edges/cdn")
    assert r.status_code == 409 and "Shares" in r.text


def test_a_request_is_bounded_by_fresh_within_and_needs_the_key(tmp_path):
    with TestClient(create_app(tmp_path / "source", api_key=KEY)) as client:
        auth = {"Authorization": f"Bearer {KEY}"}
        assert client.post("/api/catchment/edges", json={"name": "cdn", "storage": str(tmp_path / "edge")},
                           headers=auth).status_code == 200
        r = client.post("/api/deploy", headers=auth,
                        files={"pond": ("pond.zip", _zip({"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}),
                                        "application/zip")},
                        data={"name": "sales", "version": "1.2.0", "type": "pond"})
        assert r.status_code == 200, r.text
        r = client.post("/api/shares", json={"name": "open", "edge": "cdn", "lines": ["sales@1"],
                                             "fresh_within_s": 3600}, headers=auth)
        key = r.json()["key"]
        assert key and key.startswith("share_")
        manifest = json.loads((tmp_path / "edge" / "shares" / "open" / "share.json").read_text())
        assert manifest["requests"] == {"fresh_within_s": 3600}

        body = {"pond": "sales", "major": 1}
        assert client.post("/api/shares/open/refresh", json=body).status_code == 401
        assert client.post("/api/shares/open/refresh", json=body,
                           headers={"Authorization": "Bearer nope"}).status_code == 401
        assert client.post("/api/shares/other/refresh", json=body,
                           headers={"Authorization": f"Bearer {key}"}).status_code == 401  # opens only its Share
        assert client.get("/api/status", headers={"Authorization": f"Bearer {key}"}).status_code == 401

        before = datetime.now(timezone.utc)
        r = client.post("/api/shares/open/refresh", json=body, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        asked = datetime.fromisoformat(r.json()["requested"])
        assert before - timedelta(hours=1, seconds=5) <= asked <= before - timedelta(minutes=59)  # never fresher
        driver = client.app.state.driver
        assert driver.state.pond_states["sales@1"].start_f >= asked  # it went up the pipeline: sales started a Run

        older = before - timedelta(days=2)
        with driver.lock:
            ps = driver.state.pond_states["share:open:sales@1"]
            ps.start_f = ps.end_f = before - timedelta(days=1)
        r = client.post("/api/shares/open/refresh", json={**body, "at": older.isoformat()},
                        headers={"Authorization": f"Bearer {key}"})
        assert r.json()["requested"] is None  # already that fresh

        new = client.post("/api/shares/open/rotate", headers=auth).json()["key"]
        assert client.post("/api/shares/open/refresh", json=body,
                           headers={"Authorization": f"Bearer {key}"}).status_code == 401
        assert client.post("/api/shares/open/refresh", json=body,
                           headers={"Authorization": f"Bearer {new}"}).status_code == 200

        # Redefined without requests: the key goes, and requests are refused even with a full key.
        client.post("/api/shares", json={"name": "open", "edge": "cdn", "lines": ["sales@1"]}, headers=auth)
        assert client.post("/api/shares/open/refresh", json=body,
                           headers={"Authorization": f"Bearer {new}"}).status_code == 401
        assert client.post("/api/shares/open/refresh", json=body, headers=auth).status_code == 403


def test_a_request_the_bound_holds_back_is_asked_for_once_the_bound_passes(source):
    """A consumer asking for fresher data than ``fresh_within`` allows isn't left waiting on nothing: the request is
    kept and asked for at ``at + fresh_within``, which is also when the Catchment says it next needs to wake."""
    from duckstring.catchment.sleep import readiness

    r = source.post("/api/shares", json={"name": "open", "edge": "cdn", "lines": ["sales@1"], "fresh_within_s": 3600})
    assert r.status_code == 200, r.text
    driver = source.app.state.driver
    now = datetime.now(timezone.utc)
    with driver.lock:
        for key in ("sales@1", "share:open:sales@1"):
            ps = driver.state.pond_states[key]
            ps.start_f = ps.end_f = ps.changed_f = now - timedelta(minutes=30)
    r = source.post("/api/shares/open/refresh", json={"pond": "sales", "major": 1, "at": now.isoformat()})
    assert r.status_code == 200, r.text
    assert r.json()["requested"] is None  # fresh enough by the bound
    due = datetime.fromisoformat(r.json()["deferred"])
    assert due == now + timedelta(hours=1)
    wakes = readiness(driver, now=now)["wakes"]
    assert any(w["reason"] == "share_request" and datetime.fromisoformat(w["at"]) == due for w in wakes)

    with driver.lock:
        driver._tick_share_requests(now + timedelta(minutes=30))  # not yet
        assert driver.state.pond_states["sales@1"].start_f < now
        driver._tick_share_requests(due)
        assert driver.state.pond_states["sales@1"].start_f >= now  # asked for now, up the pipeline
    assert driver.share_request_wakes() == []


# ─── the consumer side ─────────────────────────────────────────────────────────


def test_landing_fetches_only_new_files_and_survives_one_removed_midway(tmp_path):
    from duckstring.edge.share import LANDED, land
    from duckstring.storage import get_storage

    f1 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    data = _publish_source(tmp_path / "root", f1)
    source, dest = get_storage(str(data)), get_storage(str(tmp_path / "landing"))
    with pytest.raises(LookupError):
        land(get_storage(str(tmp_path / "nothing")), dest)
    assert land(source, dest)["files"] == 1
    assert land(source, dest)["files"] == 0

    first = next((tmp_path / "landing" / "revenue__v").iterdir())
    first.unlink()  # the consumer pruned it: never fetched again
    f2 = f1 + timedelta(days=1)
    _publish_source(tmp_path / "root", f2)
    assert land(source, dest)["files"] == 1
    assert not first.exists()
    assert set(json.loads((tmp_path / "landing" / LANDED).read_text())) == {
        f"revenue__v/{p.name}" for p in (data / "revenue__v").iterdir()}
    assert json.loads((tmp_path / "landing" / "_trickle.json").read_text())["_duckstring_run"]["f"] == f2.isoformat()

    class Vanishing:  # the source removes a file between the listing and the read, once
        def __init__(self, inner):
            self.inner, self.done = inner, False

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def read_bytes(self, *parts):
            if not self.done:
                self.done = True
                raise FileNotFoundError("/".join(parts))
            return self.inner.read_bytes(*parts)

    _publish_source(tmp_path / "root", f2 + timedelta(days=1))
    assert land(Vanishing(source), dest)["files"] == 1


def test_an_edge_duct_draws_a_share_without_calling_its_source(source, tmp_path):
    from duckstring.catchment import poller

    assert source.post("/api/shares", json={"name": "open", "edge": "cdn", "lines": ["sales@1"]}).status_code == 200
    f = datetime.now(timezone.utc) - timedelta(minutes=5)
    _source_ran(source, f)
    share = tmp_path / "edge" / "shares" / "open"
    _wait_for(lambda: _read_json(share / "sales" / "m1" / "freshness.json"))

    with TestClient(create_app(tmp_path / "consumer")) as consumer:
        driver = consumer.app.state.driver
        r = consumer.post("/api/duct", json={"origin": "open", "remote_url": str(share), "kind": "edge"})
        assert r.status_code == 200, r.text
        r = consumer.post("/api/duct/open/sync")
        assert r.status_code == 200 and r.json()["added"] == ["sales@1"], r.text
        assert driver.meta["sales@1"]["is_draw"] and driver.meta["sales@1"]["version"] == "1.2.0"
        listed = consumer.get("/api/duct").json()["ducts"][0]
        assert listed["kind"] == "edge" and listed["request_url"] is None

        # Asked for data no fresher than the Share holds: observed, landed, done.
        assert consumer.post("/api/ponds/sales/refresh", params={"at": f.isoformat()}).status_code == 200
        landing = tmp_path / "consumer" / "ponds" / "sales" / "m1" / "data"
        _wait_for(lambda: driver.state.pond_states["sales@1"].end_f == f)
        assert (landing / "_trickle.json").is_file() and len(list((landing / "revenue__v").iterdir())) == 1

        # Asked for fresher data than the Share holds, with no request address: it waits for the Share, and the
        # Catchment can sleep meanwhile (an Edge Duct holds nothing open).
        now = datetime.now(timezone.utc)
        assert consumer.post("/api/ponds/sales/refresh", params={"at": now.isoformat()}).status_code == 200
        sleep = consumer.get("/api/catchment/sleep").json()
        assert sleep["can_sleep"], sleep["busy"]

        # The Share catches up; a check reads it at once.
        _source_ran(source, now + timedelta(seconds=1), rows=6)
        _wait_for(lambda: (_read_json(share / "sales" / "m1" / "freshness.json") or {}).get("freshness")
                  == (now + timedelta(seconds=1)).isoformat())
        assert consumer.post("/api/duct/open/check").status_code == 200
        _wait_for(lambda: driver.state.pond_states["sales@1"].end_f == now + timedelta(seconds=1))
        assert len(list((landing / "revenue__v").iterdir())) >= 1
        assert poller._edge_checked.get("open") is not None


def test_an_edge_duct_sends_its_demand_to_the_request_address(tmp_path, monkeypatch):
    import asyncio

    from duckstring.catchment import poller

    share = tmp_path / "share"
    share.mkdir()
    (share / "share.json").write_text(json.dumps({"share": "open", "lines": ["sales@1"]}))
    sent = []

    class Client:
        async def post(self, url, headers=None, json=None, timeout=None):
            sent.append((url, headers, json))

            class R:
                def raise_for_status(self):
                    pass

            return R()

    monkeypatch.setenv("SHARE_KEY", "share_abc")

    class Driver:
        def take_duct_checks(self):
            return set()

        def draws(self):
            return [{"key": "sales@1", "name": "sales", "major": 1, "demand": "2026-12-11T00:00:00+00:00"}]

        def observe_remote(self, *a, **k):
            pass

        def take_transfers(self):
            return []

    duct = {"origin": "open", "remote_url": str(share), "kind": "edge", "request_url": "https://source.example",
            "request_key": "${env:SHARE_KEY}", "members": [{"name": "sales", "major": 1}]}
    solicited: dict = {}
    asyncio.run(poller._poll_edge(Driver(), tmp_path, Client(), [duct], solicited))
    asyncio.run(poller._poll_edge(Driver(), tmp_path, Client(), [duct], solicited))  # the same demand: once
    assert sent == [("https://source.example/api/shares/open/refresh", {"Authorization": "Bearer share_abc"},
                     {"pond": "sales", "major": 1, "at": "2026-12-11T00:00:00+00:00"})]


def test_an_edge_ducts_key_is_a_reference(catchment_client):
    r = catchment_client.post("/api/duct", json={"origin": "o", "remote_url": "/tmp/share", "kind": "edge",
                                                  "request_url": "https://x", "request_key": "share_plain"})
    assert r.status_code == 422 and "reference" in r.text
    r = catchment_client.post("/api/duct", json={"origin": "o", "remote_url": "relative/path", "kind": "edge"})
    assert r.status_code == 422


def test_the_poller_waits_on_an_edge_duct_by_reading_again_not_by_calling_it(monkeypatch):
    """Storage has no wait to hold: with a Draw waiting the poller comes round soon, and it never sends HTTP there."""
    import asyncio

    import httpx

    from duckstring.catchment import poller

    class Fake:
        def duct_targets(self):
            return [{"origin": "open", "kind": "edge", "remote_url": "s3://bucket/edge/shares/open", "auth": {},
                     "members": [{"name": "sales", "major": 1, "remote_f": None, "remote_down": False}]}]

        def draws(self):
            return [{"key": "sales@1", "name": "sales", "major": 1, "demand": "2026-12-11T00:00:00+00:00"}]

    def refuse(request):
        raise AssertionError(f"the poller called {request.url}")

    monkeypatch.setattr(poller, "EDGE_WAIT_POLL_S", 0.05)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
            start = time.monotonic()
            await poller._wait_for_change(Fake(), client, asyncio.Event())
            return time.monotonic() - start

    assert asyncio.run(go()) < 1.0
