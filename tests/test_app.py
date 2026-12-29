"""Apps (plans/apps.md): an Outlet that serves HTTP. Deploying one, the engine node, the AppSupervisor's
instances, forwarding (HTTP and WebSockets) with the Catchment's gate, and the read-only Pond handle."""

from __future__ import annotations

import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from duckstring.app import app_config

pytestmark = pytest.mark.timeout(90)

_SOURCE_TOML = '[pond]\nname = "sales"\nversion = "1.0.0"\n'
_SOURCE_PY = "from duckstring import ripple\n\n@ripple\ndef revenue(pond):\n    pass\n"

_APP_PY = '''import os

from fastapi import FastAPI, Request, WebSocket

from duckstring import app as ds_app

api = FastAPI()
pond = ds_app.pond()


@api.get("/healthz")
def healthz():
    return {"ok": True}


@api.get("/hello")
def hello(request: Request):
    return {"base": os.environ["DUCKSTRING_APP_PATH"], "state": os.environ.get("DUCKSTRING_APP_STATE"),
            "headers": dict(request.headers), "key_env": os.environ.get("DUCKSTRING_API_KEY")}


@api.get("/rows")
def rows():
    total = pond.read_table("sales.revenue").aggregate("sum(id)").fetchall()[0][0]
    return {"n": pond.count_table("sales.revenue"), "sum": int(total), "fresh": str(pond.freshness()["freshness"])}


@api.get("/mem")
def mem():
    return {"limit": pond.con.execute("SELECT current_setting('memory_limit')").fetchall()[0][0]}


@api.get("/spill")
def spill():
    return {"dir": pond.con.execute("SELECT current_setting('temp_directory')").fetchall()[0][0]}


@api.websocket("/ws")
async def ws(socket: WebSocket):
    await socket.accept()
    message = await socket.receive_text()
    await socket.send_text("echo:" + message)
    await socket.close()
'''


def _app_toml(command: str = "uvicorn main:api --port $PORT --root-path $DUCKSTRING_APP_PATH",
              extra: str = "", sources: str = 'sales = "1.0.0"\n') -> str:
    return ('[pond]\nname = "dash"\nversion = "1.0.0"\ntype = "app"\n\n[sources]\n' + sources +
            f'\n[app]\ncommand = {json.dumps(command)}\nhealth = "/healthz"\n' + extra)


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def _deploy(client, name: str, files: dict[str, str], version: str = "1.0.0", headers=None):
    return client.post("/api/deploy", files={"pond": ("pond.zip", _zip(files), "application/zip")},
                       data={"name": name, "version": version, "type": "pond"}, headers=headers or {})


def _seed(root, rows: int = 4) -> None:
    data = root / "ponds" / "sales" / "m1" / "data"
    data.mkdir(parents=True, exist_ok=True)
    duckdb.connect().execute(f"COPY (SELECT range AS id FROM range({rows})) TO '{data / 'revenue.parquet'}' (FORMAT PARQUET)")


def _deploy_pipeline(client, app_files: dict[str, str] | None = None, headers=None):
    r = _deploy(client, "sales", {"pond.toml": _SOURCE_TOML, "src/pond.py": _SOURCE_PY}, headers=headers)
    assert r.status_code == 200, r.text
    _seed(client.app.state.root)
    r = _deploy(client, "dash", app_files or {"pond.toml": _app_toml(), "main.py": _APP_PY}, headers=headers)
    assert r.status_code == 200, r.text


def _app_entry(client, headers=None) -> dict:
    status = client.get("/api/status", headers=headers or {}).json()
    return next(p for p in status["ponds"] if p["name"] == "dash")


# ─── declaration ───────────────────────────────────────────────────────────────


def test_app_config_validates_the_declaration(tmp_path):
    assert app_config({"pond": {"name": "x"}}) is None
    cfg = app_config({"pond": {"type": "app"}, "app": {"command": "run", "idle_timeout": "1h30m"}})
    assert cfg == {"command": "run", "static": None, "memory": None, "idle_timeout_s": 5400, "state": "local",
                   "health": None, "splash": True, "strip_path": True, "download": None, "records": False, "media": False,
                   "migrate": None, "instances": 1, "min_instances": 0, "concurrency": 4, "connections": None,
                   "stop_grace_s": 10, "scale": {}, "save_state_every_s": None}
    assert app_config({"pond": {"type": "app", "memory": "2GB"}, "app": {"command": "run"}})["memory"] == 2 * 10**9
    assert app_config({"pond": {"type": "app"}, "app": {"command": "run", "idle_timeout": "0"}})["idle_timeout_s"] == 0
    (tmp_path / "out").mkdir()
    assert app_config({"pond": {"type": "app"}, "app": {"static": "out"}}, tmp_path)["command"] is None
    for bad in ({"pond": {"type": "app"}},
                {"pond": {"type": "app"}, "app": {"command": "run", "state": "shared"}},
                {"pond": {"type": "app"}, "app": {"command": "run", "health": "healthz"}},
                {"pond": {"type": "app"}, "app": {"command": "run", "idle_timeout": "soon"}},
                {"pond": {"type": "app"}, "app": {"command": "run", "port": 1}},
                {"pond": {"type": "app"}, "app": {"command": "run", "strip_path": "no"}},
                {"pond": {"type": "app"}, "app": {"command": "run", "splash": "no"}},
                {"pond": {"type": "app", "memory": "lots"}, "app": {"command": "run"}},
                {"pond": {"type": "app"}, "app": {"command": "run", "download": ""}},
                {"pond": {"type": "app"}, "app": {"command": "run", "state": "none", "download": "snap"}},
                {"pond": {}, "app": {"command": "run"}},
                {"pond": {"type": "app"}, "app": {"command": "run", "min_instances": 2}},
                {"pond": {"type": "app"}, "app": {"command": "run", "concurrency": 0}},
                {"pond": {"type": "app"}, "app": {"command": "run", "scale": {"cpu": 1.5}}},
                {"pond": {"type": "app"}, "app": {"command": "run", "scale": {"burst": 1}}}):
        with pytest.raises(ValueError):
            app_config(bad)
    with pytest.raises(ValueError, match="no directory"):
        app_config({"pond": {"type": "app"}, "app": {"static": "missing"}}, tmp_path)


def test_an_app_has_no_ripples_and_is_never_a_source(catchment_client):
    r = _deploy(catchment_client, "dash", {"pond.toml": _app_toml(sources=""), "main.py": _APP_PY,
                                           "src/pond.py": _SOURCE_PY})
    assert r.status_code == 422 and "no Ripples" in r.json()["detail"]
    assert _deploy(catchment_client, "dash", {"pond.toml": _app_toml(sources=""), "main.py": _APP_PY}).status_code == 200
    sink = '[pond]\nname = "after"\nversion = "1.0.0"\n\n[sources]\ndash = "1.0.0"\n'
    r = _deploy(catchment_client, "after", {"pond.toml": sink, "src/pond.py": _SOURCE_PY})
    assert r.status_code == 422 and "can't be a Source" in r.json()["detail"]


# ─── serving ───────────────────────────────────────────────────────────────────


def test_an_app_serves_its_sources_over_http_and_websockets(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    entry = _app_entry(client)
    assert entry["is_app"] and entry["kind"] == "outlet" and entry["duck"] is None
    assert entry["app"]["path"] == "/apps/dash/v1/" and entry["app"]["instance"] is None
    assert entry["app"]["idle_timeout_s"] == 1800

    r = client.get("/apps/dash/hello?x=1", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/apps/dash/v1/hello?x=1"
    r = client.get("/apps/dash/v1/hello")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["base"] == "/apps/dash/v1"
    assert body["state"].endswith("apps/dash/m1/state")
    assert body["headers"]["x-forwarded-proto"] == "http"
    assert body["headers"]["x-forwarded-prefix"] == "/apps/dash/v1"
    assert body["key_env"] is None

    r = client.get("/apps/dash/v1/rows")
    assert r.status_code == 200, r.text
    assert r.json()["n"] == 4 and r.json()["sum"] == 6

    with client.websocket_connect("/apps/dash/v1/ws") as ws:
        ws.send_text("hi")
        assert ws.receive_text() == "echo:hi"

    entry = _app_entry(client)
    assert entry["app"]["instance"] is not None
    instances = client.get("/api/ponds/dash/app/instances").json()["instances"]
    assert len(instances) == 1 and instances[0]["ready_at"] and instances[0]["stopped_at"] is None
    log = client.get("/api/ponds/dash/app/logs")
    assert "starting dash@1 1.0.0" in log.text and log.headers["x-log-running"] == "1"
    # Its Sources were seeded, never run, so the App hasn't taken any freshness: no runs yet.
    assert client.get("/api/runs", params={"pond": "dash"}).json()["runs"] == []


def test_an_idle_instance_stops_and_the_next_request_starts_another(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    supervisor = client.app.state.app_supervisor
    inst = supervisor._instances["dash@1"][0]
    inst.last_used -= 3600  # longer ago than the default idle timeout
    _reconcile_until_stopped(supervisor, inst)
    assert inst.proc.poll() is not None and "dash@1" not in supervisor._instances
    assert client.get("/apps/dash/v1/hello").status_code == 200
    instances = client.get("/api/ponds/dash/app/instances").json()["instances"]
    assert [i["stop_reason"] for i in instances] == [None, "idle"]


def test_an_instance_spills_under_the_runtime_and_its_spill_goes_when_it_stops(catchment_client):
    """DuckDB's default spill is ``.tmp`` in the working directory, the deployed version's, and a killed process
    leaves its files there: 51 GB across a showcase App's versions. Each instance spills in its own directory
    under the line's runtime, removed at its stop; what earlier processes left in the versions is swept."""
    client = catchment_client
    _deploy_pipeline(client)
    root = client.app.state.root
    old = root / "ponds" / "dash" / "1.0.0" / ".tmp"
    old.mkdir()
    (old / "duckdb_temp_123_0_storage_DEFAULT-0.tmp").write_bytes(b"x" * 10)
    (old / "notes.txt").write_text("the App's own")
    spill = Path(client.get("/apps/dash/v1/spill").json()["dir"])
    supervisor = client.app.state.app_supervisor
    inst = supervisor._instances["dash@1"][0]
    assert spill == root / "ponds" / "dash" / "m1" / "app" / "spill" / str(inst.id) and spill.is_dir()
    assert sorted(p.name for p in old.iterdir()) == ["notes.txt"]  # DuckDB's files swept, the App's kept
    inst.last_used -= 3600
    _reconcile_until_stopped(supervisor, inst)
    assert inst.proc.poll() is not None and not spill.exists()


def test_a_redeploy_replaces_the_instance(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    supervisor = client.app.state.app_supervisor
    inst = supervisor._instances["dash@1"][0]
    toml = _app_toml().replace('version = "1.0.0"\ntype', 'version = "1.1.0"\ntype')
    assert _deploy(client, "dash", {"pond.toml": toml, "main.py": _APP_PY}, version="1.1.0").status_code == 200
    _reconcile_until_stopped(supervisor, inst)
    instances = client.get("/api/ponds/dash/app/instances").json()["instances"]
    assert instances[0]["stop_reason"] == "redeploy"
    assert client.get("/apps/dash/v1/hello").status_code == 200
    assert client.get("/api/ponds/dash/app/instances").json()["instances"][0]["version"] == "1.1.0"


def test_an_app_redeploys_its_running_version_in_place(catchment_client):
    # Nothing pins an App, so the running version can be redeployed without --force; the instance is stopped
    # before its directory is replaced, and the next request starts the new code.
    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    assert client.get("/apps/dash/v1/new").status_code == 404
    new_py = _APP_PY + '\n\n@api.get("/new")\ndef new():\n    return {"new": True}\n'
    assert _deploy(client, "dash", {"pond.toml": _app_toml(), "main.py": new_py}).status_code == 200
    instances = client.get("/api/ponds/dash/app/instances").json()["instances"]
    assert instances[0]["stop_reason"] == "redeploy"
    assert client.get("/apps/dash/v1/new").json() == {"new": True}
    # An instance started before the redeploy's record lands is replaced by the next reconcile.
    supervisor = client.app.state.app_supervisor
    inst = supervisor._instances["dash@1"][0]
    inst.deployed_at = "an earlier deploy"
    _reconcile_until_stopped(supervisor, inst)
    assert inst.proc.poll() is not None and "dash@1" not in supervisor._instances


def test_an_app_that_has_run_is_removed_with_wipe(catchment_client):
    # Its instance rows hang off the version, so --wipe deletes them with it (before, the version's delete
    # failed on the foreign key with a 500).
    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    assert client.post("/api/ponds/dash/sleep").status_code == 200
    r = client.delete("/api/ponds/dash", params={"wipe": True})
    assert r.status_code == 200, r.text
    assert all(p["name"] != "dash" for p in client.get("/api/status").json()["ponds"])
    assert client.get("/apps/dash/v1/hello").status_code == 404


def test_an_app_that_exits_fails_until_woken(catchment_client):
    client = catchment_client
    _deploy_pipeline(client, {"pond.toml": _app_toml(command="python -c 'import sys; sys.exit(3)'"),
                              "main.py": _APP_PY})
    r = client.get("/apps/dash/v1/hello")
    assert r.status_code == 503 and "exited while starting" in r.text
    assert not _app_entry(client)["is_failed"]  # immediate_retries defaults to 1: one more start
    r = client.get("/apps/dash/v1/hello")
    assert r.status_code == 503 and "exited while starting" in r.text
    entry = _app_entry(client)
    assert entry["is_failed"] and "exit code 3" in entry["error"]
    r = client.get("/apps/dash/v1/hello")
    assert r.status_code == 503 and "failed" in r.text
    assert client.post("/api/ponds/dash/wake").status_code == 200
    assert not _app_entry(client)["is_failed"]
    assert client.get("/apps/dash/v1/hello").status_code == 503  # tried again, and failed again


def test_a_shutdown_during_a_reconcile_pass_never_fails_the_app(catchment_client):
    """The supervisor's pass runs in a thread that cancelling its loop at shutdown doesn't stop. A pass that had
    checked an instance just before shutdown stopped it found the process gone, recorded it as exited and failed
    the App, which the restarted Catchment then showed failed (the transit showcase, one restart in three).
    Reproduced here by stopping everything at the moment the pass looks the App up."""
    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    supervisor = client.app.state.app_supervisor
    inst = supervisor._instances["dash@1"][0]
    driver = supervisor.driver
    real_view = driver.app_view

    def view_then_shut_down(key):
        view = real_view(key)
        supervisor.shutdown()  # the Catchment's shutdown lands mid-pass
        return view

    driver.app_view = view_then_shut_down
    try:
        supervisor.reconcile()
    finally:
        driver.app_view = real_view
    assert inst.proc.poll() is not None
    assert not _app_entry(client)["is_failed"]
    instances = client.get("/api/ponds/dash/app/instances").json()["instances"]
    assert [i["stop_reason"] for i in instances] == ["shutdown"]


def test_kill_stops_the_instance(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    inst = client.app.state.app_supervisor._instances["dash@1"][0]
    assert client.post("/api/ponds/dash/kill").status_code == 200
    assert inst.proc.poll() is not None
    assert client.get("/apps/dash/v1/hello").status_code == 503


def _wait_for(predicate, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("timed out")


def _reconcile_until_stopped(supervisor, inst):
    """A reconcile that should stop ``inst``. The supervisor's own loop runs one every second, and where that has
    begun the stop, this one skips the instance: either way, wait for the stop's last act, its record."""
    supervisor.reconcile()

    def recorded():
        with supervisor.driver.lock:
            return supervisor.driver.db.execute(
                "SELECT stopped_at FROM app_instance WHERE id = ?", (inst.id,)).fetchone()[0]

    _wait_for(recorded)


def test_restart_replaces_the_instance_and_reports_it_on_status(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    assert _app_entry(client)["app"]["instance"] is None
    assert client.get("/apps/dash/v1/hello").status_code == 200
    app = _app_entry(client)["app"]
    first = app["instance"]
    assert first["ready_at"] and first["active"] == 0 and first["idle_at"] and app["deployed_at"]
    assert client.post("/api/ponds/dash/app/restart").status_code == 200
    second = _wait_for(lambda: (i := _app_entry(client)["app"]["instance"]) and i["id"] != first["id"]
                       and i["ready_at"] and i)
    assert second["id"] > first["id"]
    reasons = [i["stop_reason"] for i in client.get("/api/ponds/dash/app/instances").json()["instances"]]
    assert reasons[:2] == [None, "restart"]


def test_restart_brings_back_a_killed_app(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    assert client.post("/api/ponds/dash/kill").status_code == 200
    assert _app_entry(client)["is_killed"]
    assert client.post("/api/ponds/dash/app/restart").status_code == 200
    assert not _app_entry(client)["is_killed"]
    _wait_for(lambda: (i := _app_entry(client)["app"]["instance"]) and i["ready_at"])
    assert client.get("/apps/dash/v1/hello").status_code == 200
    assert client.post("/api/ponds/sales/app/restart").status_code == 422  # not an App


def test_an_apps_freshness_follows_its_sources(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    driver = client.app.state.driver
    assert _app_entry(client)["end_f"] is None
    with driver.lock:  # the Source completes a Run: the App's standing Wake takes its freshness
        from datetime import datetime, timezone

        f = datetime(2026, 1, 1, tzinfo=timezone.utc)
        ps = driver.state.pond_states["sales@1"]
        ps.start_f = ps.end_f = ps.changed_f = f
        driver.scheduler_tick()
    assert _app_entry(client)["end_f"] == f.isoformat()
    assert client.get("/apps/dash/v1/rows").json()["fresh"] == str(f)
    with driver.lock:  # and again: each freshness the App takes is one instant run in its history
        g = datetime(2026, 1, 2, tzinfo=timezone.utc)
        ps = driver.state.pond_states["sales@1"]  # a tick replaces the engine state
        ps.start_f = ps.end_f = ps.changed_f = g
        driver.scheduler_tick()
    runs = client.get("/api/runs", params={"pond": "dash"}).json()["runs"]
    assert [r["f"] for r in runs] == [g.isoformat(), f.isoformat()]
    assert all(r["status"] == "success" and r["started_at"] == r["finished_at"] for r in runs)
    with driver.lock:  # a Run that changed nothing moves the Source's freshness but not its changed time
        h = datetime(2026, 1, 3, tzinfo=timezone.utc)
        ps = driver.state.pond_states["sales@1"]
        ps.start_f = ps.end_f = h
        driver.scheduler_tick()
    assert driver.app_freshness("dash@1") == {"freshness": h.isoformat(), "sources": {"sales": h.isoformat()},
                                              "changed": {"sales": g.isoformat()}}


_ECHO_PY = """async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    body = (scope["path"] + "?" + scope["query_string"].decode()).encode()
    await send({"type": "http.response.start", "status": 200, "headers": [(b"set-cookie", b"a=1"), (b"set-cookie", b"b=2")]})
    await send({"type": "http.response.body", "body": body})
"""


def test_strip_path_false_keeps_the_base_path(catchment_client):
    _deploy_pipeline(catchment_client, {
        "pond.toml": _app_toml(command="uvicorn echo:app --port $PORT", extra="strip_path = false\n")
        .replace('health = "/healthz"\n', ""), "echo.py": _ECHO_PY})
    r = catchment_client.get("/apps/dash/v1/a/b%20c?q=1")
    assert r.status_code == 200 and r.text == "/apps/dash/v1/a/b c?q=1"
    assert r.headers.get_list("set-cookie") == ["a=1", "b=2"]


_SLOW = "sh -c 'sleep 2; exec uvicorn main:api --port $PORT --root-path $DUCKSTRING_APP_PATH'"
_PAGE = {"Sec-Fetch-Dest": "document", "Accept": "text/html,*/*"}


def test_a_page_gets_the_loading_page_while_the_app_starts(catchment_client):
    _deploy_pipeline(catchment_client, {"pond.toml": _app_toml(command=_SLOW), "main.py": _APP_PY})
    r = catchment_client.get("/apps/dash/v1/hello", headers=_PAGE)
    assert r.status_code == 503 and "Waking Up" in r.text and "_duckstring/starting" in r.text
    assert r.headers["cache-control"] == "no-store" and r.headers["retry-after"]
    assert catchment_client.get("/apps/dash/v1/_duckstring/starting").json()["ready"] is False
    # The App's own calls wait for the instance, as before.
    assert catchment_client.get("/apps/dash/v1/hello").status_code == 200
    assert catchment_client.get("/apps/dash/v1/_duckstring/starting").json() == {"ready": True}
    r = catchment_client.get("/apps/dash/v1/hello", headers=_PAGE)
    assert r.status_code == 200 and r.json()["base"] == "/apps/dash/v1"


def test_the_loading_page_starts_the_app_it_waits_for(catchment_client):
    _deploy_pipeline(catchment_client, {"pond.toml": _app_toml(command=_SLOW), "main.py": _APP_PY})
    assert catchment_client.get("/apps/dash/v1/_duckstring/starting").json()["ready"] is False
    _wait_for(lambda: catchment_client.get("/apps/dash/v1/_duckstring/starting").json()["ready"])


def test_an_app_can_turn_the_loading_page_off(catchment_client):
    _deploy_pipeline(catchment_client, {"pond.toml": _app_toml(command=_SLOW, extra="splash = false\n"),
                                        "main.py": _APP_PY})
    assert catchment_client.get("/apps/dash/v1/hello", headers=_PAGE).status_code == 200  # waited for it


def test_static_files_are_served_by_the_catchment(catchment_client):
    toml = '[pond]\nname = "site"\nversion = "1.0.0"\ntype = "app"\n\n[app]\nstatic = "out"\n'
    r = _deploy(catchment_client, "site", {"pond.toml": toml, "out/index.html": "<h1>hi</h1>",
                                           "out/docs/index.html": "docs", "out/app.js": "x"})
    assert r.status_code == 200, r.text
    assert catchment_client.get("/apps/site/v1/").text == "<h1>hi</h1>"
    assert catchment_client.get("/apps/site/v1/docs/").text == "docs"
    r = catchment_client.get("/apps/site/v1/app.js")
    assert r.text == "x" and r.headers["cache-control"] == "no-cache" and r.headers["etag"]
    assert catchment_client.get("/apps/site/v1/missing").status_code == 404
    assert catchment_client.get("/apps/site/v1/../../pond.toml").status_code == 404


# ─── access ────────────────────────────────────────────────────────────────────


def test_a_keyed_catchment_gates_apps_and_strips_the_key(tmp_path):
    from duckstring.catchment.app import create_app

    with TestClient(create_app(tmp_path, api_key="full-key")) as client:
        auth = {"Authorization": "Bearer full-key"}
        _deploy_pipeline(client, headers=auth)
        assert client.get("/apps/dash/v1/hello").status_code == 401
        page = client.get("/apps/dash/v1/hello", headers={"accept": "text/html"})
        assert page.status_code == 401 and 'name="key"' in page.text
        r = client.get("/apps/dash/v1/hello", headers=auth)
        assert r.status_code == 200 and "authorization" not in r.json()["headers"]
        r = client.post("/apps/_signin", data={"key": "wrong", "next": "/apps/dash/v1/hello"})
        assert r.status_code == 401
        r = client.post("/apps/_signin", data={"key": "full-key", "next": "/apps/dash/v1/hello"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/apps/dash/v1/hello"
        client.cookies.set("duckstring_key", "full-key")
        client.cookies.set("theme", "dark")
        r = client.get("/apps/dash/v1/hello")
        assert r.status_code == 200
        assert r.json()["headers"]["cookie"] == "theme=dark"


def test_signing_in_to_the_ui_opens_apps_and_neither_key_reaches_them(tmp_path):
    from duckstring.catchment.app import create_app

    with TestClient(create_app(tmp_path, api_key="full-key")) as client:
        _deploy_pipeline(client, headers={"Authorization": "Bearer full-key"})
        r = client.post("/api/session", json={"key": "full-key"}, headers={"x-duckstring-ui": "1"})
        assert r.status_code == 200
        client.cookies.set("duckstring_session", "full-key")  # as if a browser sent it here too
        r = client.get("/apps/dash/v1/hello")
        assert r.status_code == 200 and "full-key" not in r.json()["headers"].get("cookie", "")


# ─── the handle ────────────────────────────────────────────────────────────────


def test_the_handle_reads_sources_and_refuses_writes(tmp_path, monkeypatch):
    import duckstring.app as ds_app

    data = tmp_path / "ponds" / "sales" / "data"
    data.mkdir(parents=True)
    duckdb.connect().execute(f"COPY (SELECT range AS id FROM range(3)) TO '{data / 'revenue.parquet'}' (FORMAT PARQUET)")
    monkeypatch.setenv(ds_app.ENV, json.dumps({"name": "dash", "major": 1, "root": str(tmp_path),
                                               "sources": ["sales"]}))
    monkeypatch.setattr(ds_app, "_handle", None)
    pond = ds_app.pond()
    assert pond is ds_app.pond()
    assert pond.count_table("sales.revenue") == 3
    assert pond.read_table("sales.revenue").aggregate("max(id)").fetchall() == [(2,)]
    assert pond.freshness() == {"freshness": None, "sources": {}, "changed": {}}
    pond._runtime = tmp_path / "runtime"  # as the Catchment writes it for an instance
    pond._runtime.mkdir()
    (pond._runtime / "freshness.json").write_text(json.dumps(
        {"freshness": "2026-01-03T00:00:00+00:00", "sources": {"sales": "2026-01-03T00:00:00+00:00"},
         "changed": {"sales": "2026-01-02T00:00:00+00:00"}}))
    assert str(pond.freshness()["changed"]["sales"]) == "2026-01-02 00:00:00+00:00"
    pond._runtime = None
    with pytest.raises(ValueError, match="'other' is not a Source"):
        pond.read_table("other.revenue")
    with pytest.raises(ValueError, match="reads only its Sources"):
        pond.read_table("revenue")
    with pytest.raises(TypeError):
        pond.write_table("t", pond.con.sql("SELECT 1"))
    with pytest.raises(TypeError):
        pond.read_delta("sales.revenue")

    import threading

    seen = []
    t = threading.Thread(target=lambda: seen.append(pond.con))
    t.start()
    t.join()
    assert seen[0] is not pond.con  # each thread its own cursor
    time.sleep(0)


def test_threads_read_a_merge_source_through_the_handle_at_once(tmp_path, monkeypatch):
    """Reading a merge Trickle Source consolidates its change log into a temporary table on the reading cursor,
    and ``read_table`` names the Source as a view. That view was stored in the database, so every thread saw
    one view, pointing at whichever thread's temporary table registered it last: "Table with name
    _duckstring_ds_consol_0 does not exist!" on the others (the attention showcase, 6 of 8 concurrent
    searches)."""
    import threading
    from datetime import datetime, timezone

    import duckstring.app as ds_app
    from duckstring import trickle_io as T
    from duckstring.dataplane import get_data_plane

    data = tmp_path / "ponds" / "sales" / "data"
    data.mkdir(parents=True)
    reg = duckdb.connect(str(tmp_path / "registry.duckdb"))
    f1, f2 = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc)
    T.merge_table(reg, "hour", reg.sql("SELECT range AS k, range AS n FROM range(200)"), f1, ("k",))
    get_data_plane().export(reg, data, f=f1)
    T.merge_table(reg, "hour", reg.sql("SELECT range AS k, range * 2 AS n FROM range(200)"), f2, ("k",))
    get_data_plane().export(reg, data, f=f2)
    reg.close()
    monkeypatch.setenv(ds_app.ENV, json.dumps({"name": "dash", "major": 1, "root": str(tmp_path),
                                               "sources": ["sales"]}))
    monkeypatch.setattr(ds_app, "_handle", None)
    pond = ds_app.pond()
    errors: list[BaseException] = []
    counts: list[int] = []

    def reader():
        try:
            for _ in range(10):
                pond.read_table("sales.hour")
                counts.append(pond.con.execute("SELECT count(*), sum(n) FROM hour").fetchall()[0][1])
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors[0]
    assert counts == [2 * sum(range(200))] * 80


def test_pond_run_gives_an_app_its_puddles(tmp_path):
    from duckstring.local import load_project
    from duckstring.local.app import app_env

    (tmp_path / "pond.toml").write_text(_app_toml())
    env = app_env(load_project(tmp_path), 8123)
    assert env["PORT"] == "8123" and env["DUCKSTRING_APP_PATH"] == ""
    assert env["PATH"].split(os.pathsep)[0] == str(Path(sys.executable).parent)  # the environment's commands
    assert env["DUCKSTRING_APP_STATE"] == str(tmp_path / "puddles" / "app" / "state")
    cfg = json.loads(env["DUCKSTRING_APP"])
    assert cfg["root"] == str(tmp_path / "puddles") and cfg["sources"] == ["sales"] and "source_majors" not in cfg


_FRONTED_PY = '''import os
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket

Path("command.pid").write_text(str(os.getpid()))
api = FastAPI()


@api.api_route("/echo/{rest:path}", methods=["GET", "POST"])
async def echo(request: Request, rest: str):
    return {"path": request.url.path, "query": request.url.query, "body": (await request.body()).decode(),
            "port": os.environ["PORT"]}


@api.websocket("/ws")
async def ws(socket: WebSocket):
    await socket.accept()
    await socket.send_text("echo:" + await socket.receive_text())
    await socket.close()
'''


def _fronted_app(tmp_path, command: str) -> None:
    (tmp_path / "pond.toml").write_text('[pond]\nname = "site"\nversion = "1.0.0"\ntype = "app"\n\n[app]\n'
                                        f'command = {json.dumps(command)}\nstatic = "out"\n')
    (tmp_path / "out" / "docs").mkdir(parents=True)
    (tmp_path / "out" / "index.html").write_text("<h1>hi</h1>")
    (tmp_path / "out" / "docs" / "index.html").write_text("docs")
    (tmp_path / "out" / "app.js").write_text("x")


def test_pond_run_serves_an_apps_static_files_beside_its_command(tmp_path):
    """showcase-fixes item 9: with both ``command`` and ``static``, ``pond run`` ran only the command, so every static
    path was a 404 locally while a Catchment served it. A front server now does what the Catchment does."""
    import signal
    import subprocess

    import httpx
    from websockets.sync.client import connect

    from duckstring.local.app import _free_port

    _fronted_app(tmp_path, "uvicorn api:api --port $PORT")
    (tmp_path / "api.py").write_text(_FRONTED_PY)
    port = _free_port()
    script = ("import sys; from pathlib import Path; from duckstring.local import load_project; "
              "from duckstring.local.app import serve_app; "
              f"sys.exit(serve_app(load_project(Path({str(tmp_path)!r})), {port}))")
    proc = subprocess.Popen([sys.executable, "-c", script], cwd=tmp_path, start_new_session=True)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while True:  # the front server answers 502 until the command is listening
            try:
                if httpx.get(f"{base}/echo/ready").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert time.monotonic() < deadline and proc.poll() is None, "the App never came up"
            time.sleep(0.2)

        r = httpx.get(f"{base}/")
        assert r.text == "<h1>hi</h1>" and r.headers["cache-control"] == "no-cache"
        assert httpx.get(f"{base}/docs/").text == "docs"
        assert httpx.get(f"{base}/app.js").text == "x"
        echo = httpx.get(f"{base}/echo/a/b%20c?q=1").json()  # not a file: the command's, path and query unchanged
        assert echo["path"] == "/echo/a/b c" and echo["query"] == "q=1" and echo["port"] != str(port)
        assert httpx.post(f"{base}/echo/x", content="body").json()["body"] == "body"
        assert httpx.get(f"{base}/missing").status_code == 404  # neither a file nor a route of the command's
        assert httpx.get(f"{base}/../pond.toml").status_code == 404
        with connect(f"ws://127.0.0.1:{port}/ws") as socket:
            socket.send("hi")
            assert socket.recv(timeout=10) == "echo:hi"

        command_pid = int((tmp_path / "command.pid").read_text())
        proc.send_signal(signal.SIGINT)  # Ctrl-C stops the front server and the command
        proc.wait(timeout=30)
        with pytest.raises(ProcessLookupError):
            os.kill(command_pid, 0)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def test_pond_run_ends_when_a_fronted_apps_command_exits(tmp_path):
    from duckstring.local import load_project
    from duckstring.local.app import _free_port, serve_app

    _fronted_app(tmp_path, f"{sys.executable} -c 'import sys; sys.exit(3)'")
    assert serve_app(load_project(tmp_path), _free_port()) == 3


# ─── read leases, Taps and memory slots ───────────────────────────────────────


def _publish(driver, f) -> None:
    """The Source line publishes at ``f`` (the engine's view of it)."""
    with driver.lock:
        ps = driver.state.pond_states["sales@1"]
        ps.start_f = ps.end_f = ps.changed_f = f


def test_a_request_in_flight_keeps_the_source_version_it_may_read(catchment_client):
    from datetime import datetime, timezone

    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    driver, supervisor = client.app.state.driver, client.app.state.app_supervisor
    inst = supervisor._instances["dash@1"][0]
    f1, f2 = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc)
    _publish(driver, f1)
    ticket = supervisor.begin(inst)  # a request arrives while f1 is the published version
    _publish(driver, f2)
    with driver.lock:
        assert driver._retain_from("sales@1") == f1.isoformat()  # the publish after f2 keeps f1
    supervisor.end(inst, ticket)
    with driver.lock:
        assert driver._retain_from("sales@1") == f2.isoformat()  # the request ended: only the newest


def test_a_websocket_renews_its_lease_and_keeps_the_previous_one_for_a_while(catchment_client):
    from datetime import datetime, timezone

    from duckstring.catchment.app_supervisor import WS_LEASE_GRACE_S

    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    driver, supervisor = client.app.state.driver, client.app.state.app_supervisor
    inst = supervisor._instances["dash@1"][0]
    f1, f2, f3 = (datetime(2026, 1, d, tzinfo=timezone.utc) for d in (1, 2, 3))
    _publish(driver, f1)
    ticket = supervisor.begin(inst)  # the connection opens at f1
    _publish(driver, f2)
    supervisor.renew(inst, ticket)  # a message at f2: the work f1's message started may still read f1
    assert sorted(supervisor.leases("dash@1", "sales@1", "sales")) == [f1, f2]
    inst.leases[ticket] = [(t - WS_LEASE_GRACE_S - 1, lease) for t, lease in inst.leases[ticket]]
    _publish(driver, f3)
    supervisor.renew(inst, ticket)  # a minute on: f1 goes, f2 stays as the one before
    assert sorted(supervisor.leases("dash@1", "sales@1", "sales")) == [f2, f3]
    supervisor.end(inst, ticket)
    assert supervisor.leases("dash@1", "sales@1", "sales") == []


def test_hold_keeps_the_versions_current_when_it_began(catchment_client, monkeypatch):
    import duckstring.app as ds_app
    from duckstring.catchment.app_supervisor import app_runtime_dir

    client = catchment_client
    _deploy_pipeline(client)
    assert client.get("/apps/dash/v1/hello").status_code == 200
    root, supervisor = client.app.state.root, client.app.state.app_supervisor
    f = "2026-01-01T00:00:00+00:00"
    (root / "ponds" / "sales" / "m1" / "data" / "_trickle.json").write_text(json.dumps({"_duckstring_run": {"f": f}}))
    monkeypatch.setenv(ds_app.ENV, json.dumps({
        "name": "dash", "major": 1, "root": str(root), "sources": ["sales"], "source_majors": {"sales": 1},
        "runtime": str(app_runtime_dir(root, "dash", 1))}))
    monkeypatch.setattr(ds_app, "_handle", None)
    pond = ds_app.pond()
    with pond.hold():
        assert [d.isoformat() for d in supervisor.leases("dash@1", "sales@1", "sales")] == [f]
    assert supervisor.leases("dash@1", "sales@1", "sales") == []


def test_a_tap_on_an_app_runs_on_its_requests_and_has_no_key(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    r = client.post("/api/ponds/dash/taps", json={"name": "use", "fresh_within_ms": 0})
    assert r.status_code == 200 and r.json()["key"] is None
    assert client.post("/api/ponds/dash/taps/use/rotate").status_code == 422
    assert client.get("/apps/dash/v1/hello").status_code == 200
    tap = client.get("/api/ponds/dash/taps").json()["taps"][0]
    assert tap["query_count"] == 1 and tap["refresh_count"] == 1
    driver = client.app.state.driver
    with driver.lock:  # the Refresh reached the Source, which started a Run for it
        ps = driver.state.pond_states["sales@1"]
        assert ps.demand or ps.start_f > ps.end_f
        driver._flush_tap_counters()
    assert client.get("/apps/dash/v1/hello").status_code == 200
    tap = client.get("/api/ponds/dash/taps").json()["taps"][0]
    assert tap["query_count"] == 2 and tap["refresh_count"] == 1  # a request is already waiting on the Source


def _size(text: str) -> float:
    """DuckDB's rendering of a memory setting, such as ``953.6 MiB``, in bytes."""
    n, unit = text.split()
    return float(n) * {"KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "KB": 1e3, "MB": 1e6, "GB": 1e9}[unit]


def test_a_running_app_sets_its_memory_aside_and_the_slots_share_the_rest(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from duckstring.catchment.app import create_app

    monkeypatch.setenv("DUCKSTRING_RUN_SLOTS", "2")
    monkeypatch.setenv("DUCKSTRING_MEMORY_BUDGET", "4GB")
    with_memory = lambda size: _app_toml().replace('type = "app"\n', f'type = "app"\nmemory = "{size}"\n')  # noqa: E731
    with TestClient(create_app(tmp_path)) as client:
        _deploy_pipeline(client)
        driver, supervisor = client.app.state.driver, client.app.state.app_supervisor
        with driver.lock:  # a Run in flight holds every slot: an App doesn't wait for them
            ps = driver.state.pond_states["sales@1"]
            ps.start_f, ps.slots = datetime(2026, 1, 1, tzinfo=timezone.utc), 2
        r = client.get("/apps/dash/v1/mem")
        assert r.status_code == 200, r.text
        assert abs(_size(r.json()["limit"]) - 256 * 10**6) < 10**7  # nothing declared: nothing set aside, DuckDB held low
        assert driver.app_reserved == {} and driver._slot_bytes() == 2 * 10**9
        assert _app_entry(client)["memory"] is None

        assert _deploy(client, "dash", {"pond.toml": with_memory("1GB"), "main.py": _APP_PY},
                       version="1.0.1").status_code == 200
        r = client.get("/apps/dash/v1/mem")  # the outdated instance stops and gives back nothing; the new one sets 1 GB aside
        assert r.status_code == 200, r.text
        assert abs(_size(r.json()["limit"]) - 10**9) < 10**7
        assert driver.app_reserved == {"dash@1": 10**9} and driver._slot_bytes() == 1.5 * 10**9
        inst = supervisor._instances["dash@1"][0]
        inst.last_used -= 3600
        _reconcile_until_stopped(supervisor, inst)  # an idle stop gives it back
        assert driver.app_reserved == {} and driver._slot_bytes() == 2 * 10**9

        assert _deploy(client, "dash", {"pond.toml": with_memory("3GB"), "main.py": _APP_PY},
                       version="1.0.2").status_code == 200
        r = client.get("/apps/dash/v1/mem")  # more than half the budget: refused, never queued
        assert r.status_code == 503 and "doesn't fit" in r.text
        assert driver.app_reserved == {} and "dash@1" not in supervisor._instances


# ─── downloads ────────────────────────────────────────────────────────────────

_SNAPSHOT = ("python -c \"import os, pathlib; pathlib.Path(os.environ['DUCKSTRING_APP_DOWNLOAD'], 'db.copy')"
             ".write_text(pathlib.Path(os.environ['DUCKSTRING_APP_STATE'], 'db').read_text())\"")


def _archive_names(client) -> tuple[int, dict[str, bytes]]:
    import tarfile

    r = client.get("/api/catchment/archive")
    if r.status_code != 200:
        return r.status_code, {"detail": r.json()["detail"].encode()}
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r") as tar:
        return 200, {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


def _app_files(root) -> None:
    state = root / "apps" / "dash" / "m1" / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "db").write_text("rows")
    (state / "secret").write_text("token")
    logs = root / "ponds" / "dash" / "m1" / "app" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "1.log").write_text("printed a token")


def test_an_apps_files_stay_out_of_a_download_without_a_download_command(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    _app_files(client.app.state.root)
    status, files = _archive_names(client)
    assert status == 200 and "duck.db" in files
    assert not [n for n in files if n.startswith("apps/") or "/app/" in n]


def test_a_download_carries_what_the_apps_command_writes(catchment_client):
    client = catchment_client
    _deploy_pipeline(client, {"pond.toml": _app_toml(extra=f"download = {json.dumps(_SNAPSHOT)}\n"),
                              "main.py": _APP_PY})
    root = client.app.state.root
    _app_files(root)
    status, files = _archive_names(client)
    assert status == 200
    assert files["apps/dash/m1/state/db.copy"] == b"rows"  # what the command wrote, where a restore wants it
    assert not [n for n in files if n.startswith("apps/") and n != "apps/dash/m1/state/db.copy"]
    assert not [n for n in files if "/app/" in n]  # never its logs
    use = client.get("/api/catchment/usage").json()
    assert use["file_count"] == len([n for n in files if not n.startswith("apps/")])
    # The state backup follows the same rule.
    from duckstring.catchment.state_sync import checkpoint_full, restore_state

    backup = str(root.parent / "backup")
    assert checkpoint_full(root, backup, client.app.state.driver) is True
    fresh = root.parent / "fresh"
    assert restore_state(fresh, backup) is True
    assert (fresh / "apps" / "dash" / "m1" / "state" / "db.copy").read_text() == "rows"
    assert not (fresh / "apps" / "dash" / "m1" / "state" / "secret").exists()
    assert not (fresh / "ponds" / "dash" / "m1" / "app").exists()


def test_a_failing_download_command_fails_the_download(catchment_client):
    client = catchment_client
    failing = "python -c \"print('no database here'); raise SystemExit(4)\""
    _deploy_pipeline(client, {"pond.toml": _app_toml(extra=f"download = {json.dumps(failing)}\n"),
                              "main.py": _APP_PY})
    status, body = _archive_names(client)
    assert status == 500
    assert b"App 'dash' (v1)" in body["detail"] and b"code 4" in body["detail"] and b"no database here" in body["detail"]


def test_bulk_rebuild_and_repair_pass_over_an_app(catchment_client):
    client = catchment_client
    _deploy_pipeline(client)
    r = client.post("/api/ponds/batch", json={"ponds": [{"name": "sales"}, {"name": "dash"}],
                                             "operations": ["rebuild"]})
    assert r.status_code == 200 and r.json()["errors"] == []
    assert not _app_entry(client)["rebuild_pending"]
    sales = next(p for p in client.get("/api/status").json()["ponds"] if p["name"] == "sales")
    assert sales["rebuild_pending"]
    r = client.post("/api/ponds/batch", json={"ponds": [{"name": "dash"}], "operations": ["repair"]})
    assert r.status_code == 200 and r.json()["errors"] == []
    assert not _app_entry(client)["repairing"]


def test_media_reaches_an_abfss_url_through_duckstrings_storage(monkeypatch):
    """app.media() handed the URL to fsspec, which doesn't know abfss:// (what a Catchment on Azure is given): every
    App with Media there failed at import ("Protocol not known: abfss"). Found by the first Azure run of App scaling."""
    pytest.importorskip("adlfs")
    import importlib

    from duckstring import app as app_module

    registry = importlib.import_module("fsspec.registry")  # the module: fsspec.registry is a mapping attribute

    # As in the App environment that failed: an fsspec whose registry has no "abfss" (newer ones do).
    monkeypatch.delitem(registry.known_implementations, "abfss", raising=False)
    monkeypatch.delitem(registry._registry, "abfss", raising=False)
    monkeypatch.setenv("DUCKSTRING_MEDIA_URL", "abfss://media@acct.dfs.core.windows.net/apps/feedback/m1")
    fs = app_module.media()
    assert type(fs.fs).__name__ == "AzureBlobFileSystem" and fs.fs.account_name == "acct"
    assert fs.path == "media/apps/feedback/m1"
