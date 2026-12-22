"""`duckstring pond pull` and GET /api/ponds/{name}/source: a deployed Pond's code back, without its data."""

from __future__ import annotations

import io
import zipfile

import httpx

from duckstring.cli import app


def _make_pond(path, name="my_pond", version="1.0.0", body="from duckstring import ripple\n"):
    path.mkdir(parents=True, exist_ok=True)
    (path / "pond.toml").write_text(f'[pond]\nname = "{name}"\nversion = "{version}"\n')
    (path / "src").mkdir(exist_ok=True)
    (path / "src" / "pond.py").write_text(body)
    (path / ".python-version").write_text("3.12\n")
    (path / ".env").write_text("SECRET=1\n")  # never deployed, so never pulled
    (path / "puddles").mkdir(exist_ok=True)
    (path / "puddles" / "data.parquet").write_bytes(b"PAR1")


def _deploy(runner, monkeypatch, path):
    monkeypatch.chdir(path)
    result = runner.invoke(app, ["pond", "deploy", "--yes"])
    assert result.exit_code == 0, result.output


def test_a_pond_is_pulled_as_deployed_without_its_data_or_what_was_written_beside_it(
    runner, tmp_path, monkeypatch, live_catchment, catchment_root,
):
    _make_pond(tmp_path / "proj", version="1.0.0", body="# one\n")
    _deploy(runner, monkeypatch, tmp_path / "proj")
    _make_pond(tmp_path / "proj", version="1.1.0", body="# two\n")
    _deploy(runner, monkeypatch, tmp_path / "proj")
    # Written into the deployed copy since (caches, a runtime's scratch): not the Pond's code.
    deployed = catchment_root / "ponds" / "my_pond" / "1.1.0"
    (deployed / "__pycache__").mkdir()
    (deployed / "__pycache__" / "pond.cpython-312.pyc").write_bytes(b"\0")
    (deployed / ".tmp").mkdir()
    (deployed / ".tmp" / "duckdb_temp_1").write_bytes(b"\0")

    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["pond", "pull", "my_pond"])
    assert result.exit_code == 0, result.output
    assert "Pulled my_pond 1.1.0 into my_pond (3 files)" in result.output
    out = tmp_path / "my_pond"
    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()) == [
        ".python-version", "pond.toml", "src/pond.py"]
    assert (out / "src" / "pond.py").read_text() == "# two\n"

    # An older version still on the Catchment, by --version.
    result = runner.invoke(app, ["pond", "pull", "my_pond@1", "--version", "1.0.0", "--path", "old"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "old" / "src" / "pond.py").read_text() == "# one\n"
    assert 'version = "1.0.0"' in (tmp_path / "old" / "pond.toml").read_text()

    # A folder that isn't empty is refused, unless --force (which keeps the files the Pond doesn't have).
    (out / "notes.md").write_text("mine\n")
    (out / "src" / "pond.py").write_text("# edited\n")
    result = runner.invoke(app, ["pond", "pull", "my_pond"])
    assert result.exit_code == 1 and "isn't empty" in result.output
    result = runner.invoke(app, ["pond", "pull", "my_pond", "--force"])
    assert result.exit_code == 0, result.output
    assert (out / "src" / "pond.py").read_text() == "# two\n" and (out / "notes.md").read_text() == "mine\n"


def test_the_route_answers_a_zip_and_names_what_it_cant_serve(runner, tmp_path, monkeypatch, live_catchment):
    _make_pond(tmp_path / "proj", version="2.0.0")
    _deploy(runner, monkeypatch, tmp_path / "proj")
    r = httpx.get(f"{live_catchment}/api/ponds/my_pond/source")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert r.headers["x-duckstring-version"] == "2.0.0"
    assert "pond.toml" in zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert httpx.get(f"{live_catchment}/api/ponds/nope/source").status_code == 404
    r = httpx.get(f"{live_catchment}/api/ponds/my_pond/source", params={"version": "2.9.9"})
    assert r.status_code == 404 and "No version 2.9.9" in r.json()["detail"]
    r = httpx.get(f"{live_catchment}/api/ponds/my_pond/source", params={"version": "2.0.0", "major": 3})
    assert r.status_code == 422


def test_all_pulls_every_pond_into_its_own_folder(runner, tmp_path, monkeypatch, live_catchment):
    _make_pond(tmp_path / "a", name="alpha", version="1.0.0")
    _deploy(runner, monkeypatch, tmp_path / "a")
    _make_pond(tmp_path / "b", name="beta", version="1.0.0")
    _deploy(runner, monkeypatch, tmp_path / "b")
    _make_pond(tmp_path / "b", name="beta", version="2.0.0")
    _deploy(runner, monkeypatch, tmp_path / "b")
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["pond", "pull", "--all", "--path", "pulled"])
    assert result.exit_code == 0, result.output
    pulled = tmp_path / "pulled"
    assert sorted(p.name for p in pulled.iterdir()) == ["alpha", "beta_v1", "beta_v2"]
    assert 'version = "2.0.0"' in (pulled / "beta_v2" / "pond.toml").read_text()


def test_only_a_full_key_reads_a_ponds_code(tmp_path):
    from fastapi.testclient import TestClient

    from duckstring.catchment import auth
    from duckstring.catchment.app import create_app
    from duckstring.catchment.db import connect, migrate

    con = connect(tmp_path / "duck.db")
    migrate(con)
    keys = auth.generate(con)
    con.close()
    with TestClient(create_app(tmp_path)) as client:
        for level, status in (("read", 403), ("demand", 403), ("full", 404)):  # full reaches the route: no such Pond
            r = client.get("/api/ponds/nope/source", headers={"Authorization": f"Bearer {keys[level]}"})
            assert r.status_code == status, level
