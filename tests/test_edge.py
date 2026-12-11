"""Edges, part 1 (plans/edge-storage.md): an App's static files, code and environment in Edge storage at deploy,
and starting an App from that storage alone."""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import textwrap
import time
import zipfile
from pathlib import Path

import pytest

from duckstring.edge import overlay, publish
from duckstring.edge.boot import Source, prepare, read_manifest

# ─── helpers ───────────────────────────────────────────────────────────────────

_SITE_TOML = '[pond]\nname = "site"\nversion = "1.0.0"\ntype = "app"\n\n[app]\nstatic = "out"\n'


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def _deploy(client, name: str, files: dict[str, str], version: str = "1.0.0", **data):
    return client.post("/api/deploy", files={"pond": ("pond.zip", _zip(files), "application/zip")},
                       data={"name": name, "version": version, "type": "pond", **data})


def _site(index: str = "<h1>hi</h1>", toml: str = _SITE_TOML) -> dict[str, str]:
    return {"pond.toml": toml, "out/index.html": index, "out/docs/index.html": "docs", "out/app.js": "x"}


def _add_edge(client, edge_dir: Path, name: str = "cdn"):
    r = client.post("/api/catchment/edges", json={"name": name, "storage": str(edge_dir)})
    assert r.status_code == 200, r.text
    return r.json()


def _pointer(edge_dir: Path, name: str = "site", major: int = 1) -> dict:
    return json.loads((edge_dir / "apps" / name / f"m{major}" / "current.json").read_text())


def _app_edges(client, name: str = "site") -> list[dict]:
    status = client.get("/api/status").json()
    return next(p for p in status["ponds"] if p["name"] == name)["app"]["edges"]


# ─── the files ─────────────────────────────────────────────────────────────────


def test_a_tarball_names_its_contents(tmp_path):
    src = tmp_path / "src"
    (src / "pkg" / "__pycache__").mkdir(parents=True)
    (src / "pkg" / "a.py").write_text("A = 1\n")
    (src / "pkg" / "__pycache__" / "a.cpython-313.pyc").write_bytes(b"\0")
    first = publish.write_tarball(src, tmp_path / "1.tar.gz", skip={"__pycache__"})
    os.utime(src / "pkg" / "a.py", (1, 1))  # a different time changes nothing
    (src / "pkg" / "__pycache__" / "b.pyc").write_bytes(b"\1")  # nor does bytecode
    assert publish.write_tarball(src, tmp_path / "2.tar.gz", skip={"__pycache__"}) == first
    with tarfile.open(tmp_path / "1.tar.gz") as tar:
        assert tar.getnames() == ["pkg", "pkg/a.py"]
    (src / "pkg" / "a.py").write_text("A = 2\n")
    assert publish.write_tarball(src, tmp_path / "3.tar.gz", skip={"__pycache__"}) != first


def test_the_static_index_has_what_an_edge_answers_with(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "index.html").write_text("<h1>hi</h1>")
    (tmp_path / "docs" / "app.js").write_text("x")
    index = publish.static_index(tmp_path)
    assert sorted(index) == ["docs/app.js", "index.html"]
    assert index["index.html"]["type"] == "text/html" and index["index.html"]["size"] == 11
    assert len(index["docs/app.js"]["sha256"]) == 64


def _dist(target: Path, name: str, version: str, files: dict[str, str], tag: str = "py3-none-any") -> None:
    info = target / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\nbody\n")
    (info / "WHEEL").write_text(f"Wheel-Version: 1.0\nTag: {tag}\n")
    record = []
    for rel, text in files.items():
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        (target / rel).write_text(text)
        record.append(f"{rel},,")
    record.append(f"{info.name}/METADATA,,")
    (info / "RECORD").write_text("\n".join(record) + "\n")


def test_the_overlay_leaves_out_what_the_image_has(tmp_path):
    _dist(tmp_path, "Shared-Pkg", "1.0", {"shared_pkg/__init__.py": "", "bin/shared": "#!/x/python\n"})
    _dist(tmp_path, "pinned", "2.0", {"pinned/__init__.py": ""})
    _dist(tmp_path, "own", "0.1", {"own.py": ""})
    provided = overlay.parse_packages("# the image\nshared_pkg==1.0\npinned==1.9\nduckstring @ file:///x.whl\n")
    assert provided == {"shared-pkg": "1.0", "pinned": "1.9"}
    assert overlay.remove_provided(tmp_path, provided) == ["Shared-Pkg"]
    assert not (tmp_path / "shared_pkg").exists() and not (tmp_path / "bin").exists()
    assert (tmp_path / "pinned" / "__init__.py").exists() and (tmp_path / "own.py").exists()  # a different version stays


def test_a_package_built_for_another_platform_fails_the_overlay(tmp_path):
    _dist(tmp_path, "fine", "1.0", {}, tag="cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64")
    _dist(tmp_path, "pure", "1.0", {})
    overlay.check_platform(tmp_path, "x86_64-manylinux_2_28")
    _dist(tmp_path, "local", "1.0", {}, tag="cp313-cp313-macosx_14_0_arm64")
    with pytest.raises(overlay.EnvError, match="local-1.0"):
        overlay.check_platform(tmp_path, "x86_64-manylinux_2_28")
    assert not overlay._fits("cp313-cp313-manylinux_2_17_aarch64", "x86_64-manylinux_2_28")


# ─── Edges on the Catchment ────────────────────────────────────────────────────


def test_edges_are_defined_listed_and_removed(catchment_client, tmp_path):
    edge = _add_edge(catchment_client, tmp_path / "edge")
    assert edge["python"] == "3.13" and edge["platform"] == "x86_64-manylinux_2_28" and edge["apps"] == []
    assert not list((tmp_path / "edge").iterdir())  # the probe cleaned up after itself
    (tmp_path / "file").write_text("")
    r = catchment_client.post("/api/catchment/edges", json={"name": "bad", "storage": str(tmp_path / "file" / "x")})
    assert r.status_code == 422 and "can't be used" in r.json()["detail"]
    r = catchment_client.post("/api/catchment/edges", json={"name": "rel", "storage": "relative/dir"})
    assert r.status_code == 422
    assert [e["name"] for e in catchment_client.get("/api/catchment/edges").json()["edges"]] == ["cdn"]
    assert catchment_client.delete("/api/catchment/edges/cdn").status_code == 200
    assert catchment_client.delete("/api/catchment/edges/cdn").status_code == 404


def test_storage_credentials_are_never_shown():
    from duckstring.catchment.edges import redact_storage

    uri = "s3://b/p?endpoint=https://h&key_id=${secret:K}&secret=literal&region=auto"
    shown = redact_storage(uri)
    assert "literal" not in shown and "${secret:K}" in shown and "endpoint=https://h" in shown


def test_an_app_never_names_an_edge():
    from duckstring.app import app_config

    with pytest.raises(ValueError, match="doesn't choose its Edge"):
        app_config({"pond": {"type": "app"}, "app": {"command": "x", "edge": "cdn"}})


def test_only_one_edge_has_compute(catchment_client, tmp_path):
    catchment_client.post("/api/secrets", json={"name": "EDGE_TOKEN", "value": "t"})
    body = {"storage": str(tmp_path / "a"), "compute": "https://a.example", "token": "${secret:EDGE_TOKEN}"}
    (tmp_path / "a").mkdir()
    assert catchment_client.post("/api/catchment/edges", json={"name": "a", **body}).status_code == 200
    assert catchment_client.post("/api/catchment/edges", json={"name": "a", **body}).status_code == 200  # redefined
    r = catchment_client.post("/api/catchment/edges", json={"name": "b", **body})
    assert r.status_code == 422 and "one Edge has compute" in r.json()["detail"]


# ─── deploy ────────────────────────────────────────────────────────────────────


def test_a_deploy_puts_the_apps_build_on_its_edge(catchment_client, tmp_path):
    edge_dir = tmp_path / "edge"
    _add_edge(catchment_client, edge_dir)
    r = _deploy(catchment_client, "site", _site())
    assert r.status_code == 200, r.text
    pointer = _pointer(edge_dir)
    build = pointer["build"]
    assert r.json()["edges"] == {"cdn": build} and build.startswith("1.0.0-")
    b = edge_dir / "apps" / "site" / "m1" / "builds" / build
    assert (b / "static" / "docs" / "index.html").read_text() == "docs"
    assert json.loads((b / "static.json").read_text())["index.html"]["type"] == "text/html"
    manifest = json.loads((b / "manifest.json").read_text())
    assert pointer == {**manifest, "deployed_at": pointer["deployed_at"]} and pointer["deployed_at"]
    assert manifest["static"] == f"apps/site/m1/builds/{build}/static" and manifest["env"] is None
    assert manifest["path"] == "/apps/site/v1" and manifest["app"]["strip_path"] is True
    with tarfile.open(b / "code.tar.gz") as tar:
        assert "pond.toml" in tar.getnames()
    entry = _app_edges(catchment_client)
    assert entry == [{"edge": "cdn", "build": build, "published_at": manifest["published_at"],
                      "current": True, "error": None}]
    assert catchment_client.get("/api/catchment/edges").json()["edges"][0]["apps"] == ["site@1"]
    # The Catchment still serves the App itself until Edge compute exists.
    assert catchment_client.get("/apps/site/v1/").text == "<h1>hi</h1>"


def test_a_redeploy_in_place_makes_a_new_build_and_keeps_the_one_before(catchment_client, tmp_path):
    edge_dir = tmp_path / "edge"
    _add_edge(catchment_client, edge_dir)
    builds = edge_dir / "apps" / "site" / "m1" / "builds"
    assert _deploy(catchment_client, "site", _site()).status_code == 200
    first = _pointer(edge_dir)["build"]
    assert _deploy(catchment_client, "site", _site()).status_code == 200
    assert _pointer(edge_dir)["build"] == first  # the same contents: the same build, nothing uploaded again
    for i in range(3):
        assert _deploy(catchment_client, "site", _site(f"<h1>v{i}</h1>")).status_code == 200
    assert _pointer(edge_dir)["build"] != first
    assert len(list(builds.iterdir())) == 4  # all within the grace

    from duckstring.edge.publish import KEEP_FOR, _now, prune
    from duckstring.storage import get_storage

    current = _pointer(edge_dir)["build"]
    removed = prune(get_storage(str(edge_dir)), "site", 1, now=_now() + KEEP_FOR * 2)
    assert len(removed) == 2 and current not in removed
    assert len(list(builds.iterdir())) == 2  # the current one and the one before it


def test_an_app_deployed_before_an_edge_is_published_once_it_is_added(catchment_client, tmp_path):
    r = _deploy(catchment_client, "site", _site())
    assert r.status_code == 200, r.text
    assert r.json()["edges"] == {} and _app_edges(catchment_client) == []
    _add_edge(catchment_client, tmp_path / "edge")  # wakes the worker, which may publish it first
    catchment_client.app.state.driver.reconcile_edges()
    assert _pointer(tmp_path / "edge")["name"] == "site"
    assert _app_edges(catchment_client)[0]["current"] is True
    assert catchment_client.app.state.driver.reconcile_edges() == 0  # nothing left to do


def test_a_failed_upload_fails_the_deploy_unless_it_asks_to_retry(catchment_client, tmp_path, monkeypatch):
    edge_dir = tmp_path / "edge"
    _add_edge(catchment_client, edge_dir)
    real = publish.publish_build

    def refuse(*args, **kwargs):
        raise OSError("the bucket said no")

    monkeypatch.setattr(publish, "publish_build", refuse)
    r = _deploy(catchment_client, "site", _site())
    assert r.status_code == 502 and "the bucket said no" in r.json()["detail"] and "--edge-retry" in r.json()["detail"]
    assert "site@1" not in catchment_client.app.state.driver.meta  # nothing replaced
    assert not (tmp_path / "x").exists()

    r = _deploy(catchment_client, "site", _site(), edge_retry="true")
    assert r.status_code == 200 and r.json()["edges"]["cdn"].startswith("retrying: the bucket said no")
    entry = _app_edges(catchment_client)[0]
    assert entry["current"] is False and "the bucket said no" in entry["error"]
    assert catchment_client.app.state.driver._edge_deploying == set()

    monkeypatch.setattr(publish, "publish_build", real)
    catchment_client.app.state.driver.reconcile_edges()
    assert _app_edges(catchment_client)[0]["current"] is True and _pointer(edge_dir)["name"] == "site"


def test_a_failed_pointer_is_retried(catchment_client, tmp_path, monkeypatch):
    edge_dir = tmp_path / "edge"
    _add_edge(catchment_client, edge_dir)
    real = publish.point
    monkeypatch.setattr(publish, "point", lambda *a, **k: (_ for _ in ()).throw(OSError("pointer refused")))
    r = _deploy(catchment_client, "site", _site())
    assert r.status_code == 200 and r.json()["edges"]["cdn"] == "retrying: pointer refused"
    assert not (edge_dir / "apps" / "site" / "m1" / "current.json").exists()
    monkeypatch.setattr(publish, "point", real)
    catchment_client.app.state.driver.reconcile_edges()
    assert _pointer(edge_dir)["name"] == "site"


def test_removing_the_app_takes_it_off_the_edge(catchment_client, tmp_path):
    edge_dir = tmp_path / "edge"
    _add_edge(catchment_client, edge_dir)
    assert _deploy(catchment_client, "site", _site()).status_code == 200
    assert catchment_client.post("/api/ponds/site/sleep").status_code == 200  # an App's standing Wake
    r = catchment_client.delete("/api/ponds/site", params={"major": 1})
    assert r.status_code == 200, r.text
    assert not (edge_dir / "apps" / "site" / "m1").exists()
    assert catchment_client.delete("/api/catchment/edges/cdn").status_code == 200


def test_removing_an_edge_takes_its_apps_off_it(catchment_client, tmp_path):
    edge_dir = tmp_path / "edge"
    _add_edge(catchment_client, edge_dir)
    assert _deploy(catchment_client, "site", _site()).status_code == 200
    assert _pointer(edge_dir)["name"] == "site"
    assert catchment_client.delete("/api/catchment/edges/cdn").status_code == 200
    assert not (edge_dir / "apps" / "site" / "m1" / "current.json").exists()
    assert _app_edges(catchment_client) == []


# ─── the environment overlay, and starting from storage ───────────────────────

_SERVE_PY = '''
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
import extra_mod

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        hello = os.path.join(os.environ["PYTHONPATH"].split(os.pathsep)[0], "bin", "hello")
        body = json.dumps({"path": os.environ["DUCKSTRING_APP_PATH"], "extra": extra_mod.VALUE,
                           "app": json.loads(os.environ["DUCKSTRING_APP"]), "cwd": os.getcwd(),
                           "shebang": open(hello).readline().strip(), "python": sys.executable}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a):
        pass

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
'''

_PY_TOML = ('[pond]\nname = "py"\nversion = "1.0.0"\ntype = "app"\n\n[sources]\nsales = "1.0.0?"\n\n'
            '[app]\ncommand = "python serve.py"\n')


def _fake_overlay(calls: list):
    def build(source_dir, target, *, python, platform, base):
        calls.append((python, platform, base))
        target.mkdir(parents=True)
        (target / "extra_mod.py").write_text("VALUE = 'from the overlay'\n")
        (target / "bin").mkdir()
        (target / "bin" / "hello").write_text("#!/the/building/machine/python\nprint('hi')\n")
    return build


@pytest.fixture
def no_local_env(monkeypatch):
    """Deploy builds the App's environment for the Catchment too; that needs the package index, so stand it in."""
    import duckstring.environments as envs

    monkeypatch.setattr(envs, "ensure_env", lambda *a, **k: Path(sys.executable))


def _py_app(lock: str = "lock 1") -> dict[str, str]:
    return {"pond.toml": _PY_TOML, "serve.py": _SERVE_PY, "uv.lock": lock,
            "pyproject.toml": '[project]\nname = "py"\nversion = "1.0.0"\n'}


def test_an_apps_overlay_is_shared_and_built_once(catchment_client, tmp_path, monkeypatch, no_local_env):
    calls: list = []
    monkeypatch.setattr(overlay, "build_overlay", _fake_overlay(calls))
    edge_dir = tmp_path / "edge"
    _add_edge(catchment_client, edge_dir)
    (edge_dir / "images" / "0.0.0-test").mkdir(parents=True)
    from duckstring import __version__

    (edge_dir / "images" / __version__).mkdir(parents=True, exist_ok=True)
    (edge_dir / "images" / __version__ / "packages.txt").write_text("duckdb==2.0.1\n")
    r = _deploy(catchment_client, "py", _py_app())
    assert r.status_code == 200, r.text
    manifest = _pointer(edge_dir, "py")
    assert manifest["env"].startswith("envs/") and (edge_dir / manifest["env"]).is_file()
    assert calls == [("3.13", "x86_64-manylinux_2_28", "duckdb==2.0.1\n")]
    assert manifest["sources"] == {"sales": 1} and manifest["app"]["command"] == "python serve.py"
    # A second App with the same lock, and a redeploy, reuse it.
    r = _deploy(catchment_client, "py", _py_app(), version="1.0.1")
    assert r.status_code == 200 and len(calls) == 1 and _pointer(edge_dir, "py")["env"] == manifest["env"]
    r = _deploy(catchment_client, "py", _py_app("lock 2"), version="1.0.2")
    assert r.status_code == 200 and len(calls) == 2 and _pointer(edge_dir, "py")["env"] != manifest["env"]


def test_a_python_pin_the_edge_doesnt_run_fails_the_deploy(catchment_client, tmp_path, no_local_env):
    _add_edge(catchment_client, tmp_path / "edge")
    r = _deploy(catchment_client, "py", {**_py_app(), ".python-version": "3.11\n"})
    assert r.status_code == 502 and "3.11" in r.json()["detail"]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.timeout(60)
def test_an_app_starts_from_edge_storage_alone(catchment_client, tmp_path, monkeypatch, no_local_env):
    import httpx

    monkeypatch.setattr(overlay, "build_overlay", _fake_overlay([]))
    edge_dir = tmp_path / "edge"
    _add_edge(catchment_client, edge_dir)
    assert _deploy(catchment_client, "py", _py_app()).status_code == 200

    # The pieces, in process.
    source = Source(str(edge_dir))
    manifest = read_manifest(source, "py", 1)
    cwd, env = prepare(source, manifest, tmp_path / "work", port=1234)
    assert (cwd / "serve.py").is_file() and env["PORT"] == "1234" and env["DUCKSTRING_APP_PATH"] == "/apps/py/v1"
    assert (tmp_path / "work" / "env" / "bin" / "hello").read_text().startswith(f"#!{sys.executable}\n")

    # The whole boot, as an Edge's instance runs it: no Catchment involved, only the storage.
    port = _free_port()
    proc = subprocess.Popen([sys.executable, "-m", "duckstring.edge.boot", str(edge_dir), "py@1",
                             "--dir", str(tmp_path / "boot"), "--port", str(port)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        deadline, body = time.monotonic() + 30, None
        while time.monotonic() < deadline and body is None:
            try:
                body = httpx.get(f"http://127.0.0.1:{port}/", timeout=1).json()
            except httpx.HTTPError:
                assert proc.poll() is None, proc.stdout.read().decode()
                time.sleep(0.1)
        assert body is not None
        assert body["path"] == "/apps/py/v1" and body["extra"] == "from the overlay"
        assert body["app"]["name"] == "py" and body["app"]["source_majors"] == {"sales": 1}
        assert Path(body["cwd"]).resolve() == (tmp_path / "boot" / "code").resolve()
        assert body["shebang"] == f"#!{sys.executable}"
    finally:
        proc.terminate()
        proc.wait(10)


def test_a_line_not_on_the_edge_doesnt_boot(tmp_path):
    from duckstring.edge.boot import main

    with pytest.raises(SystemExit) as exc:
        main([str(tmp_path), "nothing@1", "--dir", str(tmp_path / "w")])
    assert exc.value.code == 1


# ─── a real overlay build (uv, and the package index or uv's cache) ────────────

_OFFLINE = ("Failed to fetch", "failed to lookup", "dns error", "Could not connect", "network", "offline")


@pytest.mark.timeout(300)
def test_an_overlay_is_built_for_the_edges_platform(tmp_path, monkeypatch):
    """A vendored path dependency and a binary package, built for x86-64 Linux whatever this machine is. A small
    binary package stands in for Duckstring, which the second step installs."""
    import duckstring.edge.overlay as ov
    from duckstring.environments import EnvError, _run_uv

    app = tmp_path / "app"
    for rel, text in {
        "pyproject.toml": """
            [project]
            name = "edgeapp"
            version = "1.0.0"
            requires-python = ">=3.10"
            dependencies = ["tinylib"]

            [tool.uv.sources]
            tinylib = { path = "vendor/tinylib" }
        """,
        "vendor/tinylib/pyproject.toml": """
            [project]
            name = "tinylib"
            version = "0.1.0"

            [build-system]
            requires = ["uv_build>=0.5"]
            build-backend = "uv_build"

            [tool.uv.build-backend]
            module-root = ""
        """,
        "vendor/tinylib/tinylib/__init__.py": "ANSWER = 42\n",
    }.items():
        (app / rel).parent.mkdir(parents=True, exist_ok=True)
        (app / rel).write_text(textwrap.dedent(text).lstrip())
    try:
        _run_uv(["lock", "--quiet", "--python", sys.executable], cwd=app)
    except EnvError as exc:
        if any(s.lower() in str(exc).lower() for s in _OFFLINE):
            pytest.skip(f"uv can't reach the package index: {exc}")
        raise
    monkeypatch.setattr(ov, "duckstring_requirement", lambda: ["markupsafe==3.0.2"])
    target = tmp_path / "overlay"
    try:
        ov.build_overlay(app, target, python="3.13", platform="x86_64-manylinux_2_28", base=None)
    except EnvError as exc:
        if any(s.lower() in str(exc).lower() for s in _OFFLINE):
            pytest.skip(f"uv can't reach the package index: {exc}")
        raise
    assert (target / "tinylib" / "__init__.py").is_file()
    so = next((target / "markupsafe").glob("*.so"))
    assert so.read_bytes()[:4] == b"\x7fELF"  # Linux, whatever built it
    ov.build_overlay(app, target, python="3.13", platform="x86_64-manylinux_2_28", base="markupsafe==3.0.2\n")
    assert not (target / "markupsafe").exists() and (target / "tinylib").is_dir()
