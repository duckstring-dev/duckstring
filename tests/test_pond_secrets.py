"""``[pond] secrets``: the names a Pond declares, resolved on the Catchment (store, else its environment) and handed to
its Duck on each begin_run job, or to an App instance's environment. The end to end Run is
``test_runtime.test_a_pond_reads_the_secrets_it_declares``."""

from __future__ import annotations

import os

import pytest

from duckstring.catchment.routes.deploy import _secrets
from duckstring.egress import credentials

pytestmark = pytest.mark.timeout(10)


def test_the_declaration_is_a_list_of_secret_names():
    assert _secrets(None) is None
    assert _secrets(["A", "B_2", "A"]) == ["A", "B_2"]
    for bad, match in ((["has space"], "isn't a secret name"), (["1X"], "isn't a secret name"), ("A", "a list"),
                       (["DUCKSTRING_API_KEY"], "Duckstring's own")):
        with pytest.raises(ValueError, match=match):
            _secrets(bad)


def _driver(tmp_path, secrets, app=None):
    from duckstring.catchment.db import connect, migrate
    from duckstring.catchment.driver import Driver
    from duckstring.catchment.launcher import NoopLauncher
    from duckstring.catchment.routes.deploy import _register

    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "p", "1.0.0", "outlet" if app else "inlet", "ponds/p/1.0.0",
              {"sources": {}, "immediate_retries": 0, "source_retries": 0, "kind": "inlet", "secrets": secrets,
               "app": app},
              [{"func": "serve", "name": "serve", "parents": []}] if app else
              [{"func": "f", "name": "r", "parents": []}])
    return Driver(db, tmp_path, "http://x", NoopLauncher())


def test_the_job_carries_each_secret_from_the_store_else_the_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(credentials, "_secret_provider", {"IN_STORE": "s", "BOTH": "store wins"}.get)
    monkeypatch.setenv("IN_ENV", "e")
    monkeypatch.setenv("BOTH", "env")
    monkeypatch.delenv("NOWHERE", raising=False)
    driver = _driver(tmp_path, ["IN_STORE", "IN_ENV", "BOTH", "NOWHERE"])
    driver.refresh_now("p@1")
    job = next(j for j in driver.jobs["p@1"] if j["kind"] == "begin_run")
    assert job["secrets"] == {"IN_STORE": "s", "IN_ENV": "e", "BOTH": "store wins"}
    assert driver.secrets_missing("p@1") == ["NOWHERE"]
    assert next(p for p in driver.status()["ponds"] if p["name"] == "p")["secrets_missing"] == ["NOWHERE"]


def test_a_pond_declaring_none_gets_none(tmp_path, monkeypatch):
    monkeypatch.setenv("SOMETHING", "x")
    driver = _driver(tmp_path, None)
    driver.refresh_now("p@1")
    assert next(j for j in driver.jobs["p@1"] if j["kind"] == "begin_run")["secrets"] == {}


def test_an_app_instance_gets_them_in_its_environment(tmp_path, monkeypatch):
    from duckstring.catchment.app_supervisor import AppSupervisor

    monkeypatch.setattr(credentials, "_secret_provider", {"API_TOKEN": "t"}.get)
    app = {"command": "true", "static": None, "strip_path": True, "health": None, "idle_timeout_s": 60,
           "state": "none"}
    driver = _driver(tmp_path, ["API_TOKEN"], app=app)
    supervisor = AppSupervisor.__new__(AppSupervisor)
    supervisor.driver = driver
    assert supervisor._app_data_env({"key": "p@1", "name": "p", "major": 1, "app": app}) == {"API_TOKEN": "t"}


def test_shared_secrets_reach_every_pond_and_app_without_a_declaration(tmp_path, monkeypatch):
    from duckstring.catchment.app_supervisor import AppSupervisor
    from duckstring.catchment.db import connect
    from duckstring.catchment.driver import Driver
    from duckstring.catchment.launcher import NoopLauncher

    monkeypatch.setattr(credentials, "_secret_provider", {"DUCKSTRINGAI_API_KEY": "k", "OWN": "o"}.get)
    monkeypatch.setenv("DUCKSTRINGAI_BASE_URL", "https://ai.example/v1")
    monkeypatch.delenv("UNSET_SHARED", raising=False)
    driver = _driver(tmp_path, ["OWN"])
    assert driver.shared_secrets() == []
    for bad in (["has space"], ["DUCKSTRING_X"]):
        with pytest.raises(ValueError):
            driver.set_shared_secrets(bad)
    driver.set_shared_secrets(["DUCKSTRINGAI_BASE_URL", "DUCKSTRINGAI_API_KEY", "OWN", "UNSET_SHARED"])
    assert driver.shared_secrets_missing() == ["UNSET_SHARED"]
    driver.refresh_now("p@1")
    job = next(j for j in driver.jobs["p@1"] if j["kind"] == "begin_run")
    assert job["secrets"] == {"OWN": "o", "DUCKSTRINGAI_BASE_URL": "https://ai.example/v1", "DUCKSTRINGAI_API_KEY": "k"}
    # A shared secret set nowhere is the Catchment's to report, not every Pond's.
    assert driver.secrets_missing("p@1") == []

    # Kept across a restart; an App, declaring nothing, gets them too.
    app = {"command": "true", "static": None, "strip_path": True, "health": None, "idle_timeout_s": 60,
           "state": "none"}
    (tmp_path / "app").mkdir()
    app_driver = _driver(tmp_path / "app", None, app=app)
    app_driver.set_shared_secrets(["DUCKSTRINGAI_API_KEY"])
    again = Driver(connect(tmp_path / "app" / "duck.db"), tmp_path / "app", "http://x", NoopLauncher())
    supervisor = AppSupervisor.__new__(AppSupervisor)
    supervisor.driver = again
    assert supervisor._app_data_env({"key": "p@1", "name": "p", "major": 1, "app": app}) == {"DUCKSTRINGAI_API_KEY": "k"}

    driver.set_shared_secrets([])
    assert driver.shared_secrets() == [] and driver.pond_secrets("p@1") == {"OWN": "o"}


def test_the_settings_routes_set_and_show_them(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from duckstring import __version__
    from duckstring.catchment.app import create_app

    monkeypatch.setenv("DUCKSTRINGAI_API_KEY", "k")  # create_app points ${secret:} at its own store
    monkeypatch.delenv("NOPE", raising=False)
    with TestClient(create_app(tmp_path)) as client:
        assert client.put("/api/catchment/shared-secrets", json={"shared_secrets": ["DUCKSTRING_X"]}).status_code == 422
        got = client.put("/api/catchment/shared-secrets", json={"shared_secrets": ["DUCKSTRINGAI_API_KEY", " NOPE "]})
        assert got.json() == {"shared_secrets": ["DUCKSTRINGAI_API_KEY", "NOPE"], "shared_secrets_missing": ["NOPE"]}
        settings = client.get("/api/catchment/settings").json()
        assert settings["shared_secrets"] == ["DUCKSTRINGAI_API_KEY", "NOPE"]
        assert client.get("/api/status").json()["duckstring_version"] == __version__


def test_the_duck_sets_and_unsets_them():
    from duckstring.duck.__main__ import apply_secrets

    try:
        apply_secrets({"DS_TEST_A": "1", "DS_TEST_B": "2"})
        assert os.environ["DS_TEST_A"] == "1" and os.environ["DS_TEST_B"] == "2"
        apply_secrets({"DS_TEST_A": "3"})  # B removed from the store or the declaration
        assert os.environ["DS_TEST_A"] == "3" and "DS_TEST_B" not in os.environ
    finally:
        apply_secrets({})
    assert "DS_TEST_A" not in os.environ
