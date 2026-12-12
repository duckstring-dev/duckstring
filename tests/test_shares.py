"""Shares and Share Ducts (plans/shares.md, plans/edge-shares.md): a Catchment keeps some Pond lines in a store after
every Run, and another Catchment draws them from that store without calling the first, through a replica in a nearer
store when it names one."""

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
    """A source Catchment with a share store, an Edge (storage only) and the ``sales`` line deployed."""
    with TestClient(create_app(tmp_path / "source")) as client:
        r = client.put("/api/catchment/share-store", json={"share_store": str(tmp_path / "store")})
        assert r.status_code == 200, r.text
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


def test_a_share_keeps_its_lines_in_its_store_after_every_run(source, tmp_path):
    driver = source.app.state.driver
    assert source.get("/api/catchment/settings").json()["share_store"] == str(tmp_path / "store")
    r = source.post("/api/shares", json={"name": "open", "lines": ["sales"]})
    assert r.status_code == 200, r.text
    assert r.json()["key"] is None and not r.json()["share"]["requests"]
    assert r.json()["share"]["store"] == str(tmp_path / "store" / "open") and r.json()["share"]["keep_s"] == 3600
    share = tmp_path / "store" / "open"
    manifest = json.loads((share / "share.json").read_text())
    assert manifest["share"] == "open" and manifest["lines"] == ["sales@1"] and manifest["requests"] is None
    assert manifest["keep_s"] == 3600 and manifest["edge"] is None
    assert "share:open:sales@1" in driver.meta and driver.state.pond_states["share:open:sales@1"].standing_wake

    f = datetime.now(timezone.utc) - timedelta(minutes=1)
    _source_ran(source, f)
    fresh = share / "sales" / "m1" / "freshness.json"
    got = _wait_for(lambda: _read_json(fresh))
    assert got["freshness"] == f.isoformat() and got["changed"] == f.isoformat() and got["version"] == "1.2.0"
    assert (share / "sales" / "m1" / "data" / "_trickle.json").is_file()
    versions = list((share / "sales" / "m1" / "data" / "revenue__v").iterdir())
    assert len(versions) == 1
    sums = json.loads((share / "sales" / "m1" / "data" / "_duckstring_sums.json").read_text())
    assert set(sums) == {f"revenue__v/{versions[0].name}"}  # what readers check a replica against
    line = source.get("/api/shares").json()["shares"][0]["lines"][0]
    assert line == {"pond": "sales", "major": 1, "deployed": True, "copy": "share:open:sales@1",
                    "freshness": f.isoformat(), "failed": False}

    assert source.delete("/api/shares/open").status_code == 200
    assert not share.exists() and "share:open:sales@1" not in driver.meta
    with driver.lock:
        assert driver.db.execute("SELECT COUNT(*) FROM share_copy").fetchone()[0] == 0


def test_a_share_is_refused_what_it_cant_hold(source):
    bad = [({"name": "a/b", "lines": ["sales@1"]}, "name"),
           ({"name": "s", "edge": "nowhere", "lines": ["sales@1"]}, "no Edge"),
           ({"name": "s", "store": "relative/path", "lines": ["sales@1"]}, "absolute path"),
           ({"name": "s", "lines": ["ghost"]}, "isn't deployed")]
    for body, why in bad:
        r = source.post("/api/shares", json=body)
        assert r.status_code == 422 and why in r.text, r.text
    assert source.put("/api/catchment/share-store", json={"share_store": "nope"}).status_code == 422
    assert source.put("/api/catchment/share-store", json={"share_store": ""}).status_code == 200
    r = source.post("/api/shares", json={"name": "s", "lines": ["sales"]})
    assert r.status_code == 422 and "--store" in r.text  # nowhere to live


def test_an_edge_share_is_kept_at_its_edge_location_by_its_source(source, tmp_path):
    """An Edge Share lives in its store like any Share, and its source keeps a second copy at its Edge location, laid
    out the same way, for readers anywhere; both go with the Share."""
    store = tmp_path / "elsewhere" / "open"
    r = source.post("/api/shares", json={"name": "open", "store": str(store), "edge": "cdn", "lines": ["sales"]})
    assert r.status_code == 200, r.text
    assert r.json()["share"]["edge"] == "cdn" and r.json()["share"]["edge_path"] == "shares/open"
    at_edge = tmp_path / "edge" / "shares" / "open"
    for root in (store, at_edge):
        assert json.loads((root / "share.json").read_text())["edge"] == {"name": "cdn", "path": "shares/open"}
    f = datetime.now(timezone.utc) - timedelta(minutes=1)
    _source_ran(source, f)
    for root in (store, at_edge):
        fresh = _wait_for(lambda root=root: _read_json(root / "sales" / "m1" / "freshness.json"))
        assert fresh["freshness"] == f.isoformat()
        assert (root / "sales" / "m1" / "data" / "_duckstring_sums.json").is_file()
    line = source.get("/api/shares").json()["shares"][0]["lines"][0]
    assert line["copy"] == "share:open:sales@1" and line["edge"]["copy"] == "share-edge:open:sales@1"
    assert line["edge"]["freshness"] == f.isoformat()

    r = source.delete("/api/catchment/edges/cdn")
    assert r.status_code == 409 and "Shares" in r.text
    assert source.delete("/api/shares/open").status_code == 200
    assert not store.exists() and not at_edge.exists()


def test_an_edge_shares_edge_copy_failing_leaves_its_store_alone(source, tmp_path):
    """The Edge copy is its own: when the Edge can't be written, the store still follows the source."""
    blocked = tmp_path / "edge" / "shares"
    blocked.write_text("not a directory")
    store = tmp_path / "store" / "open"
    assert source.post("/api/shares", json={"name": "open", "edge": "cdn", "lines": ["sales"]}).status_code == 200
    f = datetime.now(timezone.utc) - timedelta(minutes=1)
    _source_ran(source, f)
    driver = source.app.state.driver
    _wait_for(lambda: driver.state.pond_states["share-edge:open:sales@1"].is_failed)
    assert _wait_for(lambda: _read_json(store / "sales" / "m1" / "freshness.json"))["freshness"] == f.isoformat()
    line = source.get("/api/shares").json()["shares"][0]["lines"][0]
    assert not line["failed"] and line["edge"]["failed"]


def test_a_request_is_bounded_by_fresh_within_and_needs_the_key(tmp_path):
    with TestClient(create_app(tmp_path / "source", api_key=KEY)) as client:
        auth = {"Authorization": f"Bearer {KEY}"}
        assert client.put("/api/catchment/share-store", json={"share_store": str(tmp_path / "store")},
                          headers=auth).status_code == 200
        r = client.post("/api/deploy", headers=auth,
                        files={"pond": ("pond.zip", _zip({"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}),
                                        "application/zip")},
                        data={"name": "sales", "version": "1.2.0", "type": "pond"})
        assert r.status_code == 200, r.text
        r = client.post("/api/shares", json={"name": "open", "lines": ["sales@1"], "fresh_within_s": 3600},
                        headers=auth)
        key = r.json()["key"]
        assert key and key.startswith("share_")
        manifest = json.loads((tmp_path / "store" / "open" / "share.json").read_text())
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
        client.post("/api/shares", json={"name": "open", "lines": ["sales@1"]}, headers=auth)
        assert client.post("/api/shares/open/refresh", json=body,
                           headers={"Authorization": f"Bearer {new}"}).status_code == 401
        assert client.post("/api/shares/open/refresh", json=body, headers=auth).status_code == 403


def test_a_request_the_bound_holds_back_is_asked_for_once_the_bound_passes(source):
    """A consumer asking for fresher data than ``fresh_within`` allows isn't left waiting on nothing: the request is
    kept and asked for at ``at + fresh_within``, which is also when the Catchment says it next needs to wake."""
    from duckstring.catchment.sleep import readiness

    r = source.post("/api/shares", json={"name": "open", "lines": ["sales@1"], "fresh_within_s": 3600})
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
    from duckstring.shares.replica import LANDED, land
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


def test_a_share_duct_draws_a_share_without_calling_its_source(source, tmp_path):
    from duckstring.catchment import poller

    assert source.post("/api/shares", json={"name": "open", "lines": ["sales@1"]}).status_code == 200
    f = datetime.now(timezone.utc) - timedelta(minutes=5)
    _source_ran(source, f)
    share = tmp_path / "store" / "open"
    _wait_for(lambda: _read_json(share / "sales" / "m1" / "freshness.json"))

    with TestClient(create_app(tmp_path / "consumer")) as consumer:
        driver = consumer.app.state.driver
        r = consumer.post("/api/duct", json={"origin": "open", "remote_url": str(share), "kind": "share"})
        assert r.status_code == 200, r.text
        r = consumer.post("/api/duct/open/sync")
        assert r.status_code == 200 and r.json()["added"] == ["sales@1"], r.text
        assert driver.meta["sales@1"]["is_draw"] and driver.meta["sales@1"]["version"] == "1.2.0"
        listed = consumer.get("/api/duct").json()["ducts"][0]
        assert listed["kind"] == "share" and listed["request_url"] is None and listed["via_url"] is None

        # Asked for data no fresher than the Share holds: observed, landed, done.
        assert consumer.post("/api/ponds/sales/refresh", params={"at": f.isoformat()}).status_code == 200
        landing = tmp_path / "consumer" / "ponds" / "sales" / "m1" / "data"
        _wait_for(lambda: driver.state.pond_states["sales@1"].end_f == f)
        assert (landing / "_trickle.json").is_file() and len(list((landing / "revenue__v").iterdir())) == 1

        # Asked for fresher data than the Share holds, with no request address: it waits for the Share, and the
        # Catchment can sleep meanwhile (a Share Duct holds nothing open).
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
        assert poller._share_checked.get("open") is not None


def test_a_share_duct_sends_its_demand_to_the_request_address(tmp_path, monkeypatch):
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

    monkeypatch.setattr(poller, "_share_manifests", {})
    duct = {"origin": "open", "remote_url": str(share), "kind": "share", "request_url": "https://source.example",
            "request_key": "${env:SHARE_KEY}", "members": [{"name": "sales", "major": 1}]}
    solicited: dict = {}
    asyncio.run(poller._poll_share(Driver(), tmp_path, Client(), [duct], solicited))
    asyncio.run(poller._poll_share(Driver(), tmp_path, Client(), [duct], solicited))  # the same demand: once
    assert sent == [("https://source.example/api/shares/open/refresh", {"Authorization": "Bearer share_abc"},
                     {"pond": "sales", "major": 1, "at": "2026-12-11T00:00:00+00:00"})]


def test_a_share_ducts_key_is_a_reference_and_its_stores_are_stores(catchment_client):
    r = catchment_client.post("/api/duct", json={"origin": "o", "remote_url": "/tmp/share", "kind": "share",
                                                  "request_url": "https://x", "request_key": "share_plain"})
    assert r.status_code == 422 and "reference" in r.text
    r = catchment_client.post("/api/duct", json={"origin": "o", "remote_url": "relative/path", "kind": "share"})
    assert r.status_code == 422
    r = catchment_client.post("/api/duct", json={"origin": "o", "remote_url": "/tmp/share", "kind": "share",
                                                  "via_url": "near"})
    assert r.status_code == 422 and "via store" in r.text


def test_the_poller_waits_on_a_share_duct_by_reading_again_not_by_calling_it(monkeypatch):
    """Storage has no wait to hold: with a Draw waiting the poller comes round soon, and it never sends HTTP there."""
    import asyncio

    import httpx

    from duckstring.catchment import poller

    class Fake:
        def duct_targets(self):
            return [{"origin": "open", "kind": "share", "remote_url": "s3://bucket/shares/open", "auth": {},
                     "members": [{"name": "sales", "major": 1, "remote_f": None, "remote_down": False}]}]

        def draws(self):
            return [{"key": "sales@1", "name": "sales", "major": 1, "demand": "2026-12-11T00:00:00+00:00"}]

    def refuse(request):
        raise AssertionError(f"the poller called {request.url}")

    monkeypatch.setattr(poller, "SHARE_WAIT_POLL_S", 0.05)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
            start = time.monotonic()
            await poller._wait_for_change(Fake(), client, asyncio.Event())
            return time.monotonic() - start

    assert asyncio.run(go()) < 1.0


# ─── replicas ──────────────────────────────────────────────────────────────────


def _share_line(tmp_path, f: datetime, rows: int = 4):
    """A Share's store holding the ``sales@1`` line as the source's copy leaves it, delivered at ``f``."""
    from duckstring.shares import line, line_data
    from duckstring.shares.copy import deliver
    from duckstring.storage import get_storage

    data = _publish_source(tmp_path / "root", f, rows)
    store = get_storage(str(tmp_path / "store"))
    deliver(get_storage(str(data)), line_data(store, "sales", 1), sums=True, now=f)
    line(store, "sales", 1).write_text(json.dumps({"freshness": f.isoformat(), "changed": f.isoformat()}),
                                       "freshness.json")
    return store


@pytest.fixture
def quick_lease(monkeypatch):
    from duckstring.shares import replica

    monkeypatch.setattr(replica, "LEASE_SETTLE_S", 0.0)
    monkeypatch.setattr(replica, "LEASE_POLL_S", 0.01)
    return replica


def test_a_replica_is_made_once_and_shared_by_readers_of_its_store(tmp_path, quick_lease):
    from duckstring.shares import line_data, line_freshness
    from duckstring.storage import get_storage

    replica = quick_lease
    f = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store = _share_line(tmp_path, f)
    via = get_storage(str(tmp_path / "near"))
    first = replica.replicate(store, via, "sales", 1, holder="a")
    assert first["copied"] and first["files"] == 1
    assert line_freshness(via, "sales", 1)["freshness"] == f.isoformat()
    assert not (tmp_path / "near" / "sales" / "m1" / replica.LEASE).exists()  # released
    assert replica.replicate(store, via, "sales", 1, holder="b") == {"copied": False, "files": 0, "bytes": 0}

    landed = replica.land(line_data(store, "sales", 1), get_storage(str(tmp_path / "landing")),
                          replica=line_data(via, "sales", 1))
    assert landed["files"] == 1 and landed["from_store"] == 0

    f2 = f + timedelta(days=1)
    _share_line(tmp_path, f2, rows=6)
    again = replica.replicate(store, via, "sales", 1, holder="b", wanted=f2)
    assert again["copied"] and again["files"] == 1  # only the new version travels


def test_a_reader_waits_for_anothers_copy_and_takes_over_a_lapsed_lease(tmp_path, quick_lease, monkeypatch):
    from duckstring.shares import line, line_freshness
    from duckstring.storage import get_storage

    replica = quick_lease
    f = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store = _share_line(tmp_path, f)
    via = get_storage(str(tmp_path / "near"))
    held = line(via, "sales", 1)
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    held.write_text(json.dumps({"holder": "other", "until": until.isoformat()}), replica.LEASE)

    # Another reader holds the lease and finishes the copy while this one waits: nothing is copied twice.
    polls = []

    def other_finishes(_s):
        polls.append(1)
        if len(polls) == 2:
            held.remove(replica.LEASE)
            replica.deliver(replica.line_data(store, "sales", 1), replica.line_data(via, "sales", 1))
            held.write_text(json.dumps({"freshness": f.isoformat()}), "freshness.json")

    monkeypatch.setattr(replica.time, "sleep", other_finishes)
    assert replica.replicate(store, via, "sales", 1, holder="me") == {"copied": False, "files": 0, "bytes": 0}

    # A lease whose holder stopped renewing it is void: the next reader copies.
    f2 = f + timedelta(days=1)
    _share_line(tmp_path, f2)
    stale = datetime.now(timezone.utc) - timedelta(seconds=1)
    held.write_text(json.dumps({"holder": "gone", "until": stale.isoformat()}), replica.LEASE)
    monkeypatch.setattr(replica.time, "sleep", lambda _s: None)
    assert replica.replicate(store, via, "sales", 1, holder="me", wanted=f2)["copied"]
    assert line_freshness(via, "sales", 1)["freshness"] == f2.isoformat()


def test_a_replica_file_that_isnt_the_sources_is_fetched_from_the_store(tmp_path, quick_lease):
    """Other readers may write a replica, so a lander takes a file from it only when its MD5 is the one the source
    recorded in its own store."""
    from duckstring.shares import line_data
    from duckstring.storage import get_storage

    replica = quick_lease
    f = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store = _share_line(tmp_path, f)
    via = get_storage(str(tmp_path / "near"))
    replica.replicate(store, via, "sales", 1, holder="a")
    version = next((tmp_path / "near" / "sales" / "m1" / "data" / "revenue__v").iterdir())
    good = version.read_bytes()
    version.write_bytes(bytes(b ^ 0xFF for b in good))  # the same size, other bytes
    dest = get_storage(str(tmp_path / "landing"))
    out = replica.land(line_data(store, "sales", 1), dest, replica=line_data(via, "sales", 1))
    assert out["from_store"] == 1
    assert (tmp_path / "landing" / "revenue__v" / version.name).read_bytes() == good


def test_a_copy_never_sets_a_replica_back(tmp_path):
    from duckstring.shares.copy import deliver
    from duckstring.storage import get_storage

    f1 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    older = get_storage(str(_publish_source(tmp_path / "old", f1)))
    newer = get_storage(str(_publish_source(tmp_path / "new", f1 + timedelta(days=1))))
    dest = get_storage(str(tmp_path / "replica"))
    deliver(newer, dest)
    out = deliver(older, dest)  # a slow copier finishing late
    assert out["behind"] and out["files"] == 0
    sidecar = json.loads((tmp_path / "replica" / "_trickle.json").read_text())
    assert sidecar["_duckstring_run"]["f"] == (f1 + timedelta(days=1)).isoformat()


def test_a_share_duct_with_a_via_store_lands_through_its_replica(source, tmp_path, monkeypatch):
    from duckstring.shares import replica

    monkeypatch.setattr(replica, "LEASE_SETTLE_S", 0.0)
    assert source.post("/api/shares", json={"name": "open", "lines": ["sales@1"]}).status_code == 200
    f = datetime.now(timezone.utc) - timedelta(minutes=5)
    _source_ran(source, f)
    share = tmp_path / "store" / "open"
    _wait_for(lambda: _read_json(share / "sales" / "m1" / "freshness.json"))
    near = tmp_path / "near" / "open"

    with TestClient(create_app(tmp_path / "consumer")) as consumer:
        driver = consumer.app.state.driver
        r = consumer.post("/api/duct", json={"origin": "open", "remote_url": str(share), "kind": "share",
                                             "via_url": str(near)})
        assert r.status_code == 200, r.text
        assert consumer.post("/api/duct/open/sync").status_code == 200
        assert consumer.get("/api/duct").json()["ducts"][0]["via_url"] == str(near)
        assert consumer.post("/api/ponds/sales/refresh", params={"at": f.isoformat()}).status_code == 200
        _wait_for(lambda: driver.state.pond_states["sales@1"].end_f == f)
        assert (near / "sales" / "m1" / "data" / "_trickle.json").is_file()
        assert _read_json(near / "sales" / "m1" / "freshness.json")["freshness"] == f.isoformat()
        landing = tmp_path / "consumer" / "ponds" / "sales" / "m1" / "data"
        assert len(list((landing / "revenue__v").iterdir())) == 1
