"""Edges, part 2 (plans/edge-apps.md): an Edge with compute runs its Apps' instances, the Catchment keeps a copy of
each Source in the Edge's storage, and the App's handle reads that copy through a disk cache."""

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

_SOURCE_TOML = '[pond]\nname = "sales"\nversion = "1.0.0"\n'
_SOURCE_PY = "from duckstring import ripple\n\n@ripple\ndef revenue(pond):\n    pass\n"
_APP_TOML = ('[pond]\nname = "dash"\nversion = "1.0.0"\ntype = "app"\n\n[sources]\nsales = "1.0.0"\n\n'
             '[app]\ncommand = "python serve.py"\nstate = "none"\n')
TOKEN = "edge-token-for-tests"


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def _deploy(client, name: str, files: dict[str, str], version: str = "1.0.0", headers=None):
    return client.post("/api/deploy", files={"pond": ("pond.zip", _zip(files), "application/zip")},
                       data={"name": name, "version": version, "type": "pond"}, headers=headers or {})


def _publish_source(root: Path, f: datetime, rows: int = 4) -> Path:
    """The Source line's published state at ``f``: one version of ``revenue`` and the sidecar."""
    data = root / "ponds" / "sales" / "m1" / "data"
    (data / "revenue__v").mkdir(parents=True, exist_ok=True)
    from duckstring.trickle import part_name

    path = data / "revenue__v" / part_name(f)
    duckdb.connect().execute(f"COPY (SELECT range AS id FROM range({rows})) TO '{path}' (FORMAT PARQUET)")
    (data / "_trickle.json").write_text(json.dumps({"revenue": {"mode": "overwrite", "f": f.isoformat()},
                                                    "_duckstring_run": {"f": f.isoformat()}}))
    return data


def _add_edge(client, edge_dir: Path, *, compute: bool = True, headers=None, **extra):
    body = {"name": "cdn", "storage": str(edge_dir)}
    if compute:
        body.update(compute="edge_fake_compute:FakeCompute", token="${env:DUCKSTRING_TEST_EDGE_TOKEN}",
                    url="https://apps.example.com")
    body.update(extra)
    r = client.post("/api/catchment/edges", json=body, headers=headers or {})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture(autouse=True)
def fake_compute(monkeypatch):
    monkeypatch.setenv("DUCKSTRING_TEST_EDGE_TOKEN", TOKEN)
    edge_fake_compute.SYNCS.clear()
    edge_fake_compute.REFUSE.clear()
    yield edge_fake_compute


def _pipeline(client, tmp_path, headers=None) -> Path:
    edge_dir = tmp_path / "edge"
    _add_edge(client, edge_dir, headers=headers)
    assert _deploy(client, "sales", {"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}, headers=headers).status_code == 200
    r = _deploy(client, "dash", {"pond.toml": _APP_TOML, "serve.py": "print('hi')\n"}, headers=headers)
    assert r.status_code == 200, r.text
    client.app.state.driver.reconcile_edges()
    return edge_dir


def _wait_for(predicate, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def _last_line(name: str = "dash") -> dict:
    return next(line for line in edge_fake_compute.SYNCS[-1]["lines"] if line["name"] == name)


# ─── definition ────────────────────────────────────────────────────────────────


def test_an_edges_compute_needs_its_token_as_a_reference(catchment_client, tmp_path):
    base = {"name": "cdn", "storage": str(tmp_path / "e"), "compute": "https://edge.example.com"}
    r = catchment_client.post("/api/catchment/edges", json=base)
    assert r.status_code == 422 and "--token" in r.json()["detail"]
    r = catchment_client.post("/api/catchment/edges", json={**base, "token": "plain-value"})
    assert r.status_code == 422 and "reference" in r.json()["detail"]
    r = catchment_client.post("/api/catchment/edges", json={**base, "compute": "ftp://x", "token": "${secret:T}"})
    assert r.status_code == 422
    r = catchment_client.post("/api/catchment/edges", json={**base, "token": "${secret:T}", "url": "apps.example.com"})
    assert r.status_code == 422 and "url" in r.json()["detail"]
    edge = _add_edge(catchment_client, tmp_path / "e")
    assert edge["compute"] == "edge_fake_compute:FakeCompute" and edge["url"] == "https://apps.example.com"
    assert edge["token"] == "${env:DUCKSTRING_TEST_EDGE_TOKEN}"  # the reference, never the value


# ─── an App its Edge runs ──────────────────────────────────────────────────────


def test_an_app_on_an_edge_with_compute_runs_only_there(catchment_client, tmp_path):
    client = catchment_client
    _pipeline(client, tmp_path)
    driver = client.app.state.driver
    copy = "dash:cdn:sales@1"
    assert driver.meta[copy]["is_copy"] and driver.meta[copy]["copy"]["source_key"] == "sales@1"
    assert driver.state.ponds["dash@1"].sources == [copy]  # the App reads through its copy
    assert driver.state.ponds[copy].sources == ["sales@1"]

    sync = edge_fake_compute.SYNCS[-1]
    assert sync["token"] == TOKEN and sync["edge"] == "cdn"
    line = _last_line()
    assert line["major"] == 1 and line["state"] == "running" and line["restart"] == 0
    assert line["manifest"]["data"] == "apps/dash/m1/sources"
    assert line["manifest"]["freshness"] == "apps/dash/m1/freshness.json"
    count = len(edge_fake_compute.SYNCS)
    driver.reconcile_edges()
    assert len(edge_fake_compute.SYNCS) == count  # nothing changed: nothing sent

    r = client.get("/apps/dash/v1/hello?x=1", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "https://apps.example.com/apps/dash/v1/hello?x=1"
    assert not client.app.state.app_supervisor._instances.get("dash@1")
    entry = next(p for p in client.get("/api/status").json()["ponds"] if p["name"] == "dash")
    assert entry["app"]["edge"]["name"] == "cdn"


def test_an_edge_without_a_url_elsewhere_is_named_in_a_503(catchment_client, tmp_path):
    client = catchment_client
    _pipeline(client, tmp_path)
    _add_edge(client, tmp_path / "edge", url=None)
    r = client.get("/apps/dash/v1/", follow_redirects=False)
    assert r.status_code == 503 and "Edge cdn" in r.text


def test_kill_and_restart_reach_the_edge(catchment_client, tmp_path):
    client = catchment_client
    driver = client.app.state.driver
    _pipeline(client, tmp_path)
    assert client.post("/api/ponds/dash/kill").status_code == 200
    driver.reconcile_edges()
    assert _last_line()["state"] == "stopped"
    assert client.post("/api/ponds/dash/clear").status_code == 200
    driver.reconcile_edges()
    assert _last_line()["state"] == "running"
    assert client.post("/api/ponds/dash/app/restart").status_code == 200
    driver.reconcile_edges()
    assert _last_line()["restart"] == 1


def test_a_refused_sync_is_shown_and_sent_again(catchment_client, tmp_path):
    client = catchment_client
    driver = client.app.state.driver
    edge_fake_compute.REFUSE.append("the edge is down")
    _pipeline(client, tmp_path)
    assert "the edge is down" in driver._edge_sync_errors["cdn"]
    edge_fake_compute.REFUSE.clear()
    driver.reconcile_edges()
    assert "cdn" not in driver._edge_sync_errors and _last_line()["state"] == "running"


def test_an_edge_losing_its_compute_gives_the_app_back_to_the_catchment(catchment_client, tmp_path):
    client = catchment_client
    driver = client.app.state.driver
    _pipeline(client, tmp_path)
    _add_edge(client, tmp_path / "edge", compute=False)
    assert "dash:cdn:sales@1" not in driver.meta
    assert driver.state.ponds["dash@1"].sources == ["sales@1"]
    with driver.lock:
        assert driver.db.execute("SELECT COUNT(*) FROM edge_copy").fetchone()[0] == 0
        assert driver.db.execute("SELECT COUNT(*) FROM pond WHERE is_copy = 1").fetchone()[0] == 0


def test_removing_the_app_removes_its_copies(catchment_client, tmp_path):
    client = catchment_client
    driver = client.app.state.driver
    _pipeline(client, tmp_path)
    assert client.post("/api/ponds/dash/sleep").status_code == 200
    assert client.delete("/api/ponds/dash", params={"major": 1}).status_code == 200
    assert "dash:cdn:sales@1" not in driver.meta
    with driver.lock:
        assert driver.db.execute("SELECT COUNT(*) FROM edge_copy").fetchone()[0] == 0


# ─── the copy ──────────────────────────────────────────────────────────────────


def test_a_refresh_delivers_the_copy_and_the_apps_freshness(catchment_client, tmp_path):
    client = catchment_client
    driver = client.app.state.driver
    edge_dir = _pipeline(client, tmp_path)
    f = datetime.now(timezone.utc) + timedelta(hours=1)
    _publish_source(client.app.state.root, f)
    with driver.lock:
        ps = driver.state.pond_states["sales@1"]
        ps.start_f = ps.end_f = ps.changed_f = f
    assert client.post("/api/ponds/dash/refresh").status_code == 200
    fresh = edge_dir / "apps" / "dash" / "m1" / "freshness.json"
    raw = json.loads(_wait_for(lambda: fresh.is_file() and fresh.read_text()))
    assert raw["sources"]["sales"] == f.isoformat() and raw["changed"]["sales"] == f.isoformat()
    copy = edge_dir / "apps" / "dash" / "m1" / "sources" / "sales" / "m1" / "data"
    assert (copy / "_trickle.json").is_file() and len(list((copy / "revenue__v").iterdir())) == 1
    runs = client.get("/api/runs", params={"pond": "dash:cdn:sales"}).json()["runs"]
    assert runs and runs[0]["status"] == "success"


def test_delivery_sends_only_what_changed_and_keeps_removed_files_for_a_while(tmp_path):
    from duckstring.edge.copy import GRACE_S, LEDGER, deliver
    from duckstring.storage import get_storage

    f1 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    data = _publish_source(tmp_path / "root", f1)
    source, dest = get_storage(str(data)), get_storage(str(tmp_path / "copy"))
    with pytest.raises(FileNotFoundError):
        deliver(get_storage(str(tmp_path / "nothing")), dest)
    first = deliver(source, dest, now=f1)
    assert first["files"] == 1 and first["removed"] == 0
    assert deliver(source, dest, now=f1)["files"] == 0  # nothing changed: nothing sent

    f2 = f1 + timedelta(days=1)
    old = next((data / "revenue__v").iterdir())
    _publish_source(tmp_path / "root", f2)
    old.unlink()  # the Source pruned its older version
    (data / "revenue__v" / ".staging.parquet").write_text("half")
    second = deliver(source, dest, now=f2)
    assert second["files"] == 1 and second["removed"] == 0
    kept = tmp_path / "copy" / "revenue__v" / old.name
    assert kept.is_file()  # a request in flight at the Edge may still read it
    assert not (tmp_path / "copy" / "revenue__v" / ".staging.parquet").exists()
    assert json.loads((tmp_path / "copy" / LEDGER).read_text()) == {f"revenue__v/{old.name}": f2.isoformat()}
    third = deliver(source, dest, now=f2 + timedelta(seconds=GRACE_S))
    assert third["removed"] == 1 and not kept.exists()
    assert json.loads((tmp_path / "copy" / LEDGER).read_text()) == {}
    assert json.loads((tmp_path / "copy" / "_trickle.json").read_text())["_duckstring_run"]["f"] == f2.isoformat()


# ─── the Edge's calls ──────────────────────────────────────────────────────────


def test_an_edges_report_runs_its_apps_taps_and_needs_its_token(tmp_path, monkeypatch):
    from duckstring.catchment.app import create_app

    key = "full-key-for-edge-tests"
    with TestClient(create_app(tmp_path / "c", api_key=key)) as client:
        full = {"Authorization": f"Bearer {key}"}
        _pipeline(client, tmp_path, headers=full)
        driver = client.app.state.driver
        assert client.post("/api/ponds/dash/taps", json={"name": "use", "fresh_within_ms": 0}, headers=full).status_code == 200
        calls = []
        monkeypatch.setattr(driver, "app_request", lambda k: calls.append(k))
        body = {"lines": {"dash@1": {"requests": 3, "bytes_out": 900, "instances": 1, "active": 1}}}
        assert client.post("/api/edges/cdn/report", json=body).status_code == 401
        bad = {"Authorization": "Bearer not-the-token"}
        assert client.post("/api/edges/cdn/report", json=body, headers=bad).status_code == 401
        edge = {"Authorization": f"Bearer {TOKEN}"}
        r = client.post("/api/edges/cdn/report", json=body, headers=edge)
        assert r.status_code == 200, r.text
        assert calls == ["dash@1"]
        assert driver.edge_activity[("cdn", "dash@1")]["requests"] == 3
        state = client.get("/api/edges/cdn/state", headers=edge).json()
        assert [line["name"] for line in state["lines"]] == ["dash"]
        assert client.get("/api/status", headers=edge).status_code == 401  # the token opens nothing else
        assert client.post("/api/edges/other/report", json=body, headers=edge).status_code == 401
        metrics = [m for m in client.get("/metrics").text.splitlines() if m.startswith("duckstring_edge_")]
        assert any("requests_total" in m and 'edge="cdn"' in m and 'pond="dash"' in m and m.endswith(" 3")
                   for m in metrics), metrics
        assert any("bytes_out_total" in m and m.endswith(" 900") for m in metrics), metrics


# ─── the handle at an Edge ─────────────────────────────────────────────────────


def test_the_handle_at_an_edge_reads_the_copy_through_its_cache(tmp_path, monkeypatch):
    import duckstring.app as ds_app
    from duckstring.edge.copy import deliver
    from duckstring.storage import get_storage

    f = datetime(2026, 1, 1, tzinfo=timezone.utc)
    data = _publish_source(tmp_path / "root", f, rows=5)
    edge = tmp_path / "edge"
    deliver(get_storage(str(data)), get_storage(str(edge / "apps/dash/m1/sources/sales/m1/data")))
    (edge / "apps/dash/m1/freshness.json").write_text(json.dumps(
        {"freshness": f.isoformat(), "sources": {"sales": f.isoformat()}, "changed": {"sales": f.isoformat()}}))
    cache = tmp_path / "cache"
    monkeypatch.setenv(ds_app.ENV, json.dumps({
        "name": "dash", "major": 1, "root": str(tmp_path / "work"), "sources": ["sales"],
        "source_majors": {"sales": 1}, "runtime": str(tmp_path / "work" / "runtime"),
        "edge": {"storage": str(edge), "data": "apps/dash/m1/sources", "freshness": "apps/dash/m1/freshness.json",
                 "cache": str(cache)}}))
    monkeypatch.setattr(ds_app, "_handle", None)
    pond = ds_app.pond()
    assert pond.count_table("sales.revenue") == 5
    assert pond.read_table("sales.revenue").aggregate("sum(id)").fetchall()[0][0] == 10
    cached = [p for p in cache.iterdir() if p.name.endswith(".parquet")]
    assert len(cached) == 1  # fetched once, read locally
    assert pond.freshness()["sources"]["sales"] == f
    with pond.hold():
        pass
    assert not (tmp_path / "work" / "runtime" / "holds").exists()


def _edge_handle(tmp_path, monkeypatch, edge: Path, cache: Path):
    import duckstring.app as ds_app

    monkeypatch.setenv(ds_app.ENV, json.dumps({
        "name": "dash", "major": 1, "root": str(tmp_path / "work"), "sources": ["sales"],
        "source_majors": {"sales": 1}, "runtime": str(tmp_path / "work" / "runtime"),
        "edge": {"storage": str(edge), "data": "apps/dash/m1/sources", "freshness": None, "cache": str(cache)}}))
    monkeypatch.setattr(ds_app, "_handle", None)
    return ds_app.pond()


def test_the_boots_prefetch_answers_the_first_reads_without_the_store(tmp_path, monkeypatch):
    import duckstring.edge.cache as edge_cache
    from duckstring.edge.copy import deliver
    from duckstring.storage import LocalStorage, get_storage

    f = datetime(2026, 1, 1, tzinfo=timezone.utc)
    data = _publish_source(tmp_path / "root", f, rows=5)
    edge = tmp_path / "edge"
    deliver(get_storage(str(data)), get_storage(str(edge / "apps/dash/m1/sources/sales/m1/data")))
    cache = tmp_path / "cache"
    seen = []
    got = edge_cache.prefetch(get_storage(str(edge)).child("apps", "dash", "m1", "sources"), cache,
                              progress=lambda done, total: seen.append((done, total)))
    assert got["files"] == 1 and seen[0][0] == 0 and seen[-1][0] == seen[-1][1] == got["bytes"] > 0

    # The store is out of reach: the first reads come from the snapshot and the cache alone.
    def unreachable(*args, **kwargs):
        raise AssertionError("the store was asked")

    for name in ("read_text", "parquet_sizes", "parquet_names", "size", "exists", "read_bytes", "fetch"):
        monkeypatch.setattr(LocalStorage, name, unreachable)
    pond = _edge_handle(tmp_path, monkeypatch, edge, cache)
    assert pond.count_table("sales.revenue") == 5
    assert pond.read_table("sales.revenue").aggregate("sum(id)").fetchall()[0][0] == 10

    # Once the snapshot is too old to trust, reads go to the store again.
    monkeypatch.setattr(edge_cache, "SNAPSHOT_TTL_S", 0)
    with pytest.raises(AssertionError, match="the store was asked"):
        pond.count_table("sales.revenue")


def test_a_snapshot_of_another_store_is_ignored(tmp_path):
    from duckstring.edge.cache import CachedStorage, prefetch
    from duckstring.storage import get_storage

    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.json").write_text("{}")
    prefetch(get_storage(str(tmp_path / "a")), tmp_path / "cache")
    (tmp_path / "b").mkdir()
    other = CachedStorage(get_storage(str(tmp_path / "b")), directory=tmp_path / "cache")
    assert other.read_text("x.json") is None  # b's own answer, not a's snapshot
    assert CachedStorage(get_storage(str(tmp_path / "a")), directory=tmp_path / "cache").read_text("x.json") == "{}"


def test_the_boot_reports_how_far_it_has_got(tmp_path):
    import socket
    import urllib.request

    from duckstring.edge.boot import Progress, serve_status

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    progress = Progress()
    server = serve_status(port, progress)
    try:
        read = lambda: json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read())  # noqa: E731
        assert read() == {"code": False, "data": None}
        progress.bytes(10, 40)
        progress.code = True
        assert read() == {"code": True, "data": {"done": 10, "total": 40}}
    finally:
        server.shutdown()
        server.server_close()


def test_the_cache_keeps_to_its_size(tmp_path, monkeypatch):
    import duckstring.edge.cache as edge_cache
    from duckstring.edge.cache import CachedStorage
    from duckstring.storage import get_storage

    store = tmp_path / "store"
    store.mkdir()
    for i in range(4):
        (store / f"{i}.parquet").write_bytes(b"x" * 100)
    cached = CachedStorage(get_storage(str(store)), directory=tmp_path / "cache", max_bytes=250)
    for i in range(4):
        path = Path(cached.uri(f"{i}.parquet"))
        assert path.read_bytes() == b"x" * 100 and path.parent == tmp_path / "cache"
        time.sleep(0.01)
    assert sorted(p.name.split("-")[-1] for p in (tmp_path / "cache").iterdir()) == ["2.parquet", "3.parquet"]
    (store / "3.parquet").write_bytes(b"y" * 120)  # a replayed Run rewrote it: another size, another entry
    assert Path(cached.uri("3.parquet")).read_bytes() == b"x" * 100  # its size is trusted for a while
    monkeypatch.setattr(edge_cache, "SIZE_TTL_S", 0)
    assert Path(cached.uri("3.parquet")).read_bytes() == b"y" * 120
    assert cached.uri("_trickle.json") == str(store / "_trickle.json")  # only Parquet is cached


# ─── what each line carries for its instances ──────────────────────────────────


def test_a_line_carries_its_secrets_taps_and_whether_it_is_served(catchment_client, tmp_path, monkeypatch):
    from duckstring.egress import credentials

    monkeypatch.setattr(credentials, "_secret_provider", {"API_TOKEN": "t0p"}.get)
    client = catchment_client
    edge_dir = tmp_path / "edge"
    _add_edge(client, edge_dir)
    assert _deploy(client, "sales", {"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}).status_code == 200
    toml = _APP_TOML.replace('type = "app"\n', 'type = "app"\nsecrets = ["API_TOKEN"]\n')
    assert _deploy(client, "dash", {"pond.toml": toml, "serve.py": "print('hi')\n"}).status_code == 200
    driver = client.app.state.driver
    driver.reconcile_edges()
    line = _last_line()
    assert line["env"] == {"API_TOKEN": "t0p"} and line["error"] is None
    assert line["taps"] is False and line["served"] is True and line["data_state"] is None
    assert client.post("/api/ponds/dash/taps", json={"name": "use", "fresh_within_ms": 0}).status_code == 200
    driver.reconcile_edges()
    assert _last_line()["taps"] is True  # a new state: the Edge learns that requests now matter to the Catchment


def test_a_line_with_media_is_told_where_and_a_catchment_disk_is_refused(catchment_client, tmp_path):
    client = catchment_client
    edge_dir = tmp_path / "edge"
    _add_edge(client, edge_dir)
    assert _deploy(client, "sales", {"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}).status_code == 200
    toml = _APP_TOML.replace('state = "none"\n', 'state = "none"\nmedia = true\n')
    assert _deploy(client, "dash", {"pond.toml": toml, "serve.py": "print('hi')\n"}).status_code == 200
    driver = client.app.state.driver
    driver.reconcile_edges()
    line = _last_line()
    assert "Media on the Catchment's disk" in line["error"] and "DUCKSTRING_MEDIA_URL" not in line["env"]

    driver.media._fixed = "s3://edge-media/m?endpoint=http://127.0.0.1:9"  # an object store (never reached here)
    driver.reconcile_edges()
    line = _last_line()
    assert line["error"] is None and line["data_state"] == "live"
    assert line["env"]["DUCKSTRING_MEDIA_URL"] == "s3://edge-media/m/dash/m1"
    # The Edge serves the line's signed Media links with the key its instances sign them with.
    assert line["env"]["DUCKSTRING_MEDIA_LINK_KEY"] == driver.media.link_key("dash", 1)
    assert [d["major"] for d in client.get("/api/app-data").json()["lines"] if d["name"] == "dash"] == [1]


def test_the_boot_trusts_a_records_certificate_from_the_lines_environment(tmp_path, monkeypatch):
    from duckstring.edge.boot import Source, prepare

    storage = tmp_path / "storage"
    build = storage / "apps" / "dash" / "m1" / "builds" / "1.0.0-abc"
    (build).mkdir(parents=True)
    import tarfile

    with tarfile.open(build / "code.tar.gz", "w:gz") as tar:
        f = tmp_path / "serve.py"
        f.write_text("print('hi')\n")
        tar.add(f, arcname="serve.py")
    manifest = {"name": "dash", "major": 1, "version": "1.0.0", "build": "1.0.0-abc",
                "code": "apps/dash/m1/builds/1.0.0-abc/code.tar.gz", "env": None, "path": "/apps/dash/v1",
                "app": {"command": "python serve.py", "state": "none"}, "sources": {}}
    monkeypatch.setenv("DUCKSTRING_RECORDS_URL", "postgresql://dash_v1:pw@db.example.com:6001/duckstring?sslmode=verify-full")
    monkeypatch.setenv("DUCKSTRING_RECORDS_CA", "-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n")
    _, env = prepare(Source(str(storage)), manifest, tmp_path / "work", port=8080)
    assert "DUCKSTRING_RECORDS_CA" not in env
    url, _, path = env["DUCKSTRING_RECORDS_URL"].partition("&sslrootcert=")
    assert url.endswith("sslmode=verify-full") and Path(path).read_text().startswith("-----BEGIN CERTIFICATE")


# ─── an Edge its operator runs (--compute external) ────────────────────────────

_SERVE_PY = '''import json, os
from http.server import BaseHTTPRequestHandler, HTTPServer

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"build": os.environ.get("DUCKSTRING_EDGE_BUILD"), "secret": os.environ.get("DASH_SECRET"),
                           "token": os.environ.get("DUCKSTRING_EDGE_TOKEN"), "pid": os.getpid(),
                           "cwd": os.getcwd(), "says": SAYS}).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass

SAYS = "%s"
HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
'''


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def served_catchment(tmp_path):
    """A Catchment over HTTP, for a boot to fetch its Edge's state from."""
    import threading

    import httpx
    import uvicorn

    from duckstring.catchment.app import create_app

    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(create_app(tmp_path / "root", base_url=url), host="127.0.0.1", port=port,
                                           log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    with httpx.Client(base_url=url, timeout=30) as client:
        _wait_for(lambda: _healthy(client))
        yield url, client
    server.should_exit = True
    thread.join(timeout=10)


def _healthy(client) -> bool:
    import httpx

    try:
        return client.get("/api/health").status_code == 200
    except httpx.HTTPError:
        return False


def _app(client, port: int) -> dict | None:
    import httpx

    try:
        return httpx.get(f"http://127.0.0.1:{port}/", timeout=1).json()
    except (httpx.HTTPError, ValueError):
        return None


def test_an_external_edge_gets_no_sync_and_runs_its_apps_itself(catchment_client, tmp_path, fake_compute):
    client = catchment_client
    r = client.post("/api/catchment/edges", json={"name": "cdn", "storage": str(tmp_path / "edge"),
                                                  "compute": "external", "url": "https://apps.example.com",
                                                  "token": "${env:DUCKSTRING_TEST_EDGE_TOKEN}"})
    assert r.status_code == 200 and r.json()["compute"] == "external"
    assert _deploy(client, "sales", {"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}).status_code == 200
    assert _deploy(client, "dash", {"pond.toml": _APP_TOML, "serve.py": "print('hi')\n"}).status_code == 200
    client.app.state.driver.reconcile_edges()
    assert fake_compute.SYNCS == []
    r = client.get("/apps/dash/v1/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "https://apps.example.com/apps/dash/v1/"
    assert "dash:cdn:sales@1" in client.app.state.driver.meta  # the copy is kept for it
    r = client.get("/api/edges/cdn/state", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and [line["name"] for line in r.json()["lines"]] == ["dash"]


@pytest.mark.timeout(120)
def test_a_boot_at_an_external_edge_fetches_its_state_and_follows_the_line(served_catchment, tmp_path, monkeypatch):
    import os
    import signal
    import subprocess
    import sys

    url, client = served_catchment
    monkeypatch.setenv("DASH_SECRET", "from the catchment")
    edge_dir = tmp_path / "edge"
    r = client.post("/api/catchment/edges", json={"name": "cdn", "storage": str(edge_dir), "compute": "external",
                                                  "token": "${env:DUCKSTRING_TEST_EDGE_TOKEN}"})
    assert r.status_code == 200, r.text
    toml = _APP_TOML.replace('type = "app"\n', 'type = "app"\nsecrets = ["DASH_SECRET"]\n')
    assert _deploy(client, "sales", {"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}).status_code == 200
    r = _deploy(client, "dash", {"pond.toml": toml, "serve.py": _SERVE_PY % "one"})
    assert r.status_code == 200, r.text

    port = _free_port()
    boot = [sys.executable, "-m", "duckstring.edge.boot", str(edge_dir), "dash@1", "--dir", str(tmp_path / "boot"),
            "--port", str(port), "--catchment", url, "--edge", "cdn"]
    env = {**os.environ, "DUCKSTRING_EDGE_TOKEN": TOKEN}
    # An Edge the Catchment doesn't run Apps on: nothing starts.
    wrong = subprocess.run([*boot[:-1], "elsewhere"], env=env, capture_output=True, text=True, timeout=60)
    assert wrong.returncode == 1 and "404" in wrong.stderr, wrong.stderr

    proc = subprocess.Popen([*boot, "--follow", "0.3"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        first = _wait_for(lambda: _app(client, port), timeout=40)
        assert first["says"] == "one" and first["secret"] == "from the catchment"
        assert first["token"] is None  # the Edge's token stays with the boot
        assert Path(first["cwd"]).resolve() == (tmp_path / "boot" / "builds" / "0" / "code").resolve()

        # A redeploy: the boot unpacks the new build and replaces the App.
        r = _deploy(client, "dash", {"pond.toml": toml.replace("1.0.0", "1.0.1", 1), "serve.py": _SERVE_PY % "two"},
                    version="1.0.1")
        assert r.status_code == 200, r.text
        second = _wait_for(lambda: (b := _app(client, port)) and b["says"] == "two" and b, timeout=40)
        assert second["build"] != first["build"] and not (tmp_path / "boot" / "builds" / "0").exists()

        # `app restart`: the same build, a new process.
        assert client.post("/api/ponds/dash/app/restart").status_code == 200
        third = _wait_for(lambda: (b := _app(client, port)) and b["pid"] != second["pid"] and b, timeout=40)
        assert third["says"] == "two"
    finally:
        proc.send_signal(signal.SIGTERM)
        out = proc.communicate(timeout=30)[0].decode()
    assert proc.returncode == 0, out
    assert _app(client, port) is None  # the App went with it
