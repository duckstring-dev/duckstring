"""App instances on other machines (plans/app-scaling.md): the agent starts the App where its compute is, requests
and WebSockets reach it through the tunnel, its log comes back, it reads Pond data from the data root, and a stop
or a lost machine ends it. Against a live Catchment; the "machine" is a subprocess with its own empty root."""

from __future__ import annotations

import asyncio
import time

import duckdb
import httpx
import pytest
from app_remote_launcher import FakeRemoteLauncher
from test_app import _SOURCE_PY, _SOURCE_TOML, _zip
from test_runtime import _free_port, _serve

from duckstring.catchment.db import locked

pytestmark = pytest.mark.timeout(120)

_APP_PY = '''import os

from fastapi import FastAPI, WebSocket

from duckstring import app as ds_app

api = FastAPI()
pond = ds_app.pond()
print("remote app booting", flush=True)


@api.get("/healthz")
def healthz():
    return {"ok": True}


@api.get("/where")
def where():
    return {"root": os.environ["DUCKSTRING_APP"], "base": os.environ["DUCKSTRING_APP_PATH"]}


@api.get("/rows")
def rows():
    return {"n": pond.count_table("sales.revenue"), "fresh": str(pond.freshness()["sources"].get("sales"))}


@api.get("/big")
def big():
    return {"blob": "x" * 3_000_000}


@api.websocket("/ws")
async def ws(socket: WebSocket):
    await socket.accept()
    message = await socket.receive_text()
    await socket.send_text("echo:" + message)
    await socket.close()
'''


def _toml(extra: str = "") -> str:
    return ('[pond]\nname = "dash"\nversion = "1.0.0"\ntype = "app"\nduck = "M"\n\n[sources]\nsales = "1.0.0"\n\n[app]\n'
            'command = "uvicorn main:api --port $PORT --root-path $DUCKSTRING_APP_PATH"\nhealth = "/healthz"\n'
            'state = "none"\nmin_instances = 1\n' + extra)  # kept warm elsewhere: never on the Catchment


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """A live Catchment whose compute is "elsewhere", with a local-path data root the remote machine can read."""
    from duckstring.catchment.registry import pond_data_dir

    data_root = tmp_path / "data-root"
    data_root.mkdir()
    monkeypatch.setenv("DUCKSTRING_DATA_ROOT", str(data_root))
    root = tmp_path / "catchment"
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("DUCKSTRING_CATCHMENT_URL", url)
    server, thread = _serve(root, port)
    app = server.config.app
    launcher = FakeRemoteLauncher(url, app.state.duck_token, tmp_path / "machines", str(data_root))
    app.state.driver.launcher = launcher
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip({"pond.toml": _SOURCE_TOML,
                                                                            "src/pond.py": _SOURCE_PY}))},
                   data={"name": "sales", "version": "1.0.0", "type": "pond"}, timeout=60)
    assert r.status_code == 200, r.text
    from pathlib import Path

    target = Path(pond_data_dir(root, "sales", 1, str(data_root)).uri(""))  # the durable layer's layout
    target.mkdir(parents=True, exist_ok=True)
    duckdb.connect().execute(f"COPY (SELECT range AS id FROM range(7)) TO '{target / 'revenue.parquet'}' (FORMAT PARQUET)")
    yield url, root, app, launcher
    server.should_exit = True
    thread.join(timeout=20)
    launcher.shutdown_all()


def _deploy_app(url: str, extra: str = "") -> None:
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip({"pond.toml": _toml(extra),
                                                                            "main.py": _APP_PY}))},
                   data={"name": "dash", "version": "1.0.0", "type": "pond"}, timeout=60)
    assert r.status_code == 200, r.text


def test_an_instance_elsewhere_serves_through_the_tunnel(remote):
    import json

    from websockets.sync.client import connect

    url, root, app, launcher = remote
    _deploy_app(url)
    r = httpx.get(f"{url}/apps/dash/v1/where", timeout=90)
    assert r.status_code == 200, r.text
    where = json.loads(r.json()["root"])
    assert where["root"] != str(root) and "machines" in where["root"]  # it ran on the "other machine"
    assert r.json()["base"] == "/apps/dash/v1"
    assert [k for k, _ in launcher.spawned] == ["dash~1@1"]
    (key, duck), = launcher.spawned
    assert duck["app_instance"] == 1

    assert httpx.get(f"{url}/apps/dash/v1/rows", timeout=30).json()["n"] == 7  # from the data root, directly
    assert len(httpx.get(f"{url}/apps/dash/v1/big", timeout=30).json()["blob"]) == 3_000_000
    with connect(f"ws://127.0.0.1:{url.rsplit(':', 1)[1]}/apps/dash/v1/ws") as ws:
        ws.send("hi")
        assert ws.recv() == "echo:hi"

    rows = httpx.get(f"{url}/api/ponds/dash/app/instances", timeout=10).json()
    assert rows["instances"][0]["id"] == 1 and rows["instances"][0]["ready_at"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        logs = httpx.get(f"{url}/api/ponds/dash/app/logs", timeout=10).text
        if "remote app booting" in logs:
            break
        time.sleep(0.2)
    assert "remote app booting" in logs  # the App's output, forwarded by its agent

    r = httpx.post(f"{url}/api/ponds/dash/app/restart", timeout=30)
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and launcher.is_running("dash~1@1"):
        time.sleep(0.2)
    assert not launcher.is_running("dash~1@1")  # the old machine was ended
    assert launcher.procs["dash~1@1"].returncode == 0  # by its agent, stopping cleanly


def test_a_lost_machine_ends_its_instance_and_the_warm_floor_replaces_it(remote):
    url, root, app, launcher = remote
    _deploy_app(url, 'idle_timeout = "0"\n')
    assert httpx.get(f"{url}/apps/dash/v1/healthz", timeout=90).status_code == 200
    launcher.kill("dash~1@1")  # the machine vanishes
    supervisor = app.state.app_supervisor
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and any(i.id == 1 for i in supervisor._of("dash@1")):
        time.sleep(0.2)
    assert not any(i.id == 1 for i in supervisor._of("dash@1"))
    assert httpx.get(f"{url}/apps/dash/v1/healthz", timeout=90).status_code == 200
    assert [k for k, _ in launcher.spawned] == ["dash~1@1", "dash~2@1"]


def test_an_instance_elsewhere_needs_what_it_can_reach(remote):
    """Media on the Catchment's own disk can't be reached from another machine. (A state directory can: it moves
    through the data root, test_an_apps_state_follows_it_to_another_machine.)"""
    url, root, app, launcher = remote
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip({
        "pond.toml": _toml().replace('state = "none"\n', 'state = "none"\nmedia = true\n'), "main.py": _APP_PY}))},
        data={"name": "dash", "version": "1.0.0", "type": "pond"}, timeout=60)
    assert r.status_code == 200, r.text
    r = httpx.get(f"{url}/apps/dash/v1/healthz", timeout=30)
    assert r.status_code == 503 and "Media" in r.text, r.text
    assert not launcher.spawned


_RECORDS_APP_PY = '''from fastapi import FastAPI

from duckstring import app as ds_app

api = FastAPI()


@api.get("/healthz")
def healthz():
    return {"ok": True}


@api.post("/add/{n}")
def add(n: int):
    with ds_app.records() as con:
        con.execute("CREATE TABLE IF NOT EXISTS item (n int)")
        con.execute("INSERT INTO item VALUES (%s)", (n,))
        ssl = con.execute("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()").fetchone()[0]
    return {"ssl": ssl, "url": ds_app.records_url().split("@", 1)[1]}


@api.get("/total")
def total():
    with ds_app.records() as con:
        return {"total": con.execute("SELECT sum(n) FROM item").fetchone()[0]}
'''


def test_an_instance_elsewhere_reaches_records_directly_over_verified_tls(remote):
    from duckstring.install import find_postgres

    if find_postgres() is None:
        pytest.skip("no PostgreSQL here (duckstring install postgres)")
    url, root, app, launcher = remote
    r = httpx.put(f"{url}/api/catchment/records", json={"listen": "0.0.0.0", "host": "127.0.0.1"}, timeout=30)
    assert r.status_code == 200, r.text
    toml = _toml("records = true\n").replace('[sources]\nsales = "1.0.0"\n\n', "")
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip({"pond.toml": toml, "main.py": _RECORDS_APP_PY}))},
                   data={"name": "dash", "version": "1.0.0", "type": "pond"}, timeout=60)
    assert r.status_code == 200, r.text
    got = httpx.post(f"{url}/apps/dash/v1/add/4", timeout=120)
    assert got.status_code == 200, got.text
    assert got.json()["ssl"] is True
    assert "sslmode=verify-full" in got.json()["url"] and "sslrootcert=" in got.json()["url"]
    assert got.json()["url"].startswith("127.0.0.1:")  # the reachable address, not this machine's loopback default
    httpx.post(f"{url}/apps/dash/v1/add/5", timeout=30)
    assert httpx.get(f"{url}/apps/dash/v1/total", timeout=30).json() == {"total": 9}
    assert app.state.driver.records.psql("SELECT sum(n) FROM dash_v1.item").strip() == "9"  # the same Records


def test_an_instance_elsewhere_outlives_a_catchment_crash(tmp_path, monkeypatch):
    """A Catchment process that dies without shutting down leaves its instances running; the next one adopts them
    when their agents dial in again, and serves through them without starting another."""
    from duckstring.catchment.app_supervisor import AppSupervisor

    monkeypatch.setenv("DUCKSTRING_DATA_ROOT", str(tmp_path / "data-root"))
    monkeypatch.setenv("DUCKSTRING_APP_ORPHAN_MINUTES", "0.15")  # 9 s: longer than the restart, short for the test
    (tmp_path / "data-root").mkdir()
    root = tmp_path / "catchment"
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("DUCKSTRING_CATCHMENT_URL", url)
    server, thread = _serve(root, port)
    app = server.config.app
    first = FakeRemoteLauncher(url, app.state.duck_token, tmp_path / "machines", str(tmp_path / "data-root"))
    app.state.driver.launcher = first
    toml = _toml().replace('[sources]\nsales = "1.0.0"\n\n', "")
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip({"pond.toml": toml, "main.py": _APP_PY}))},
                   data={"name": "dash", "version": "1.0.0", "type": "pond"}, timeout=60)
    assert r.status_code == 200, r.text
    assert httpx.get(f"{url}/apps/dash/v1/healthz", timeout=90).status_code == 200
    monkeypatch.setattr(AppSupervisor, "shutdown", lambda self: None)  # a crash: nothing is stopped
    server.should_exit = True
    thread.join(timeout=20)
    monkeypatch.undo()
    monkeypatch.setenv("DUCKSTRING_APP_ORPHAN_MINUTES", "0.15")
    monkeypatch.setenv("DUCKSTRING_DATA_ROOT", str(tmp_path / "data-root"))
    monkeypatch.setenv("DUCKSTRING_CATCHMENT_URL", url)
    # An agent that takes a few seconds to dial back, as over a real network: the warm floor must wait for it.
    adopt = AppSupervisor.adopt

    async def slow_adopt(self, *args, **kwargs):
        await asyncio.sleep(3)
        return await adopt(self, *args, **kwargs)

    monkeypatch.setattr(AppSupervisor, "adopt", slow_adopt)
    # And a tunnel that takes a moment to open: an adoption under way still counts (before, a request or the warm
    # floor started another while it opened).
    from duckstring.catchment.tunnels import TunnelSession

    listen = TunnelSession.listen

    async def slow_listen(self, *args, **kwargs):
        await asyncio.sleep(1)
        return await listen(self, *args, **kwargs)

    monkeypatch.setattr(TunnelSession, "listen", slow_listen)
    try:
        assert first.is_running("dash~1@1")
        server, thread = _serve(root, port)
        app = server.config.app
        second = FakeRemoteLauncher(url, app.state.duck_token, tmp_path / "machines2", str(tmp_path / "data-root"))
        app.state.driver.launcher = second
        # A request while the instance is on its way back waits for it, rather than starting another elsewhere.
        assert httpx.get(f"{url}/apps/dash/v1/healthz", timeout=60).status_code == 200
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not app.state.app_supervisor._of("dash@1"):
            time.sleep(0.2)
        assert app.state.app_supervisor._of("dash@1")[0].adopted
        assert httpx.get(f"{url}/apps/dash/v1/healthz", timeout=30).status_code == 200
        assert not second.spawned  # served by the adopted instance
        # Nor did the warm floor start a replacement while the instance was on its way back: it waits for the
        # instances a previous process left running (before, one extra started and was drained again).
        db = app.state.driver.db
        with locked(db):
            ids = [r[0] for r in db.execute("SELECT id FROM app_instance ORDER BY id").fetchall()]
        assert ids == [1], ids
        server.should_exit = True
        thread.join(timeout=30)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and first.is_running("dash~1@1"):
            time.sleep(0.2)
        assert not first.is_running("dash~1@1")  # without its Catchment it stopped itself
    finally:
        first.shutdown_all()


def test_a_catchment_that_runs_no_apps_starts_a_request_elsewhere(remote, monkeypatch):
    """With ``DUCKSTRING_APPS_ON_CATCHMENT=never`` a request finding nothing ready starts the App on its own compute,
    even with no warm floor (otherwise the Catchment is the fallback)."""
    monkeypatch.setenv("DUCKSTRING_APPS_ON_CATCHMENT", "never")
    url, root, app, launcher = remote
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip({
        "pond.toml": _toml().replace("min_instances = 1\n", "min_instances = 0\n"), "main.py": _APP_PY}))},
        data={"name": "dash", "version": "1.0.0", "type": "pond"}, timeout=60)
    assert r.status_code == 200, r.text
    assert httpx.get(f"{url}/apps/dash/v1/healthz", timeout=90).status_code == 200
    assert [k for k, _ in launcher.spawned] == ["dash~1@1"]  # elsewhere, not here


def test_a_catchment_that_runs_no_apps_refuses_an_app_without_compute(remote, monkeypatch):
    monkeypatch.setenv("DUCKSTRING_APPS_ON_CATCHMENT", "never")
    url, root, app, launcher = remote
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip({
        "pond.toml": _toml().replace('duck = "M"\n', "").replace("min_instances = 1\n", ""), "main.py": _APP_PY}))},
        data={"name": "dash", "version": "1.0.0", "type": "pond"}, timeout=60)
    assert r.status_code == 200, r.text
    r = httpx.get(f"{url}/apps/dash/v1/healthz", timeout=30)
    assert r.status_code == 503 and "DUCKSTRING_APPS_ON_CATCHMENT" in r.text
    assert not launcher.spawned and not app.state.app_supervisor._of("dash@1")


_STATE_APP_PY = '''import os
from pathlib import Path

from fastapi import FastAPI

api = FastAPI()
STATE = Path(os.environ["DUCKSTRING_APP_STATE"])


@api.get("/healthz")
def healthz():
    return {"ok": True}


@api.post("/note/{text}")
def write(text: str):
    (STATE / "note.txt").write_text(text)
    return {"ok": True}


@api.get("/note")
def read():
    p = STATE / "note.txt"
    return {"note": p.read_text() if p.exists() else None, "state": str(STATE),
            "by_download": (STATE / "by-download").exists()}
'''


def _deploy_stateful(url: str, extra: str = "", min_instances: int = 1) -> None:
    toml = (_toml(extra).replace('state = "none"\n', 'state = "local"\n')
            .replace("min_instances = 1\n", f"min_instances = {min_instances}\n")
            .replace('[sources]\nsales = "1.0.0"\n\n', ""))
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip({"pond.toml": toml, "main.py": _STATE_APP_PY}))},
                   data={"name": "dash", "version": "1.0.0", "type": "pond"}, timeout=60)
    assert r.status_code == 200, r.text


def _note(url: str) -> dict:
    r = httpx.get(f"{url}/apps/dash/v1/note", timeout=120)
    assert r.status_code == 200, r.text
    return r.json()


def test_an_apps_state_follows_it_to_another_machine(remote):
    from pathlib import Path

    url, root, app, launcher = remote
    _deploy_stateful(url, 'download = "cp -R $DUCKSTRING_APP_STATE/. $DUCKSTRING_APP_DOWNLOAD/ && '
                          'touch $DUCKSTRING_APP_DOWNLOAD/by-download"\n')
    first = _note(url)
    assert first["note"] is None
    assert httpx.post(f"{url}/apps/dash/v1/note/hello", timeout=30).status_code == 200
    r = httpx.post(f"{url}/api/ponds/dash/app/restart", timeout=30)
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and len(launcher.spawned) < 2:
        time.sleep(0.2)
    second = _note(url)
    assert [k for k, _ in launcher.spawned] == ["dash~1@1", "dash~2@1"]  # another machine
    assert second["state"] != first["state"]
    assert second["note"] == "hello" and second["by_download"]  # restored, as the download command wrote it
    import json
    import os

    saved = json.loads((Path(os.environ["DUCKSTRING_DATA_ROOT"]) / "_apps" / "dash" / "m1" / "state.json").read_text())
    assert saved["generation"] == 0 and saved["file"] == "state-0.tar.gz"  # through the data root


def test_an_apps_state_moves_from_the_catchment_to_its_own_compute(remote):
    url, root, app, launcher = remote
    _deploy_stateful(url, min_instances=0)  # a request starts it here
    assert _note(url)["note"] is None and not launcher.spawned
    assert httpx.post(f"{url}/apps/dash/v1/note/here", timeout=30).status_code == 200
    _deploy_stateful(url, min_instances=1)  # now kept warm on its own compute: the instance here stops and saves
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and not launcher.spawned:
        time.sleep(0.2)
    assert [k for k, _ in launcher.spawned] == ["dash~2@1"]
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and any(not i.remote for i in app.state.app_supervisor._of("dash@1")):
        time.sleep(0.2)
    assert _note(url)["note"] == "here"


def test_a_stateful_app_needs_compute_that_keeps_its_instance(remote, monkeypatch):
    url, root, app, launcher = remote
    monkeypatch.setattr(type(launcher), "max_lifetime", lambda self, duck: 3600.0, raising=False)
    _deploy_stateful(url)
    r = httpx.get(f"{url}/apps/dash/v1/healthz", timeout=30)
    assert r.status_code == 503 and "time limit" in r.text
    assert not launcher.spawned


def test_a_stateful_app_stays_off_spot_capacity(remote, monkeypatch):
    url, root, app, launcher = remote
    monkeypatch.setattr(type(launcher), "spot", lambda self, duck: True, raising=False)
    _deploy_stateful(url)
    r = httpx.get(f"{url}/apps/dash/v1/healthz", timeout=30)
    assert r.status_code == 503 and "Spot" in r.text
    assert not launcher.spawned
