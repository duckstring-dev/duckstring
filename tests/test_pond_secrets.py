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
