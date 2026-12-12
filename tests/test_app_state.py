"""An App's state kept in the data root (lean-catchment part 4, app_state.py): generations, restoring only newer
ones, and the download command."""

from __future__ import annotations

import pytest

from duckstring.app_state import StateError, local_generation, restore, save, state_store

pytestmark = pytest.mark.timeout(10)


def test_a_save_restores_on_another_machine_and_only_a_newer_one(tmp_path):
    store = state_store(str(tmp_path / "root"), "dash", 1)
    a, b = tmp_path / "a" / "state", tmp_path / "b" / "state"
    a.mkdir(parents=True)
    (a / "db.txt").write_text("one")
    (a / "sub").mkdir()
    (a / "sub" / "x").write_text("x")
    assert restore(store, a) is None  # nothing saved yet
    assert save(store, a) == 0
    assert restore(store, b) == 0
    assert (b / "db.txt").read_text() == "one" and (b / "sub" / "x").read_text() == "x"
    (b / "db.txt").write_text("two")
    assert save(store, b) == 1
    assert store.names() == ["state-1.tar.gz", "state.json"]  # the older archive went
    assert restore(store, a) == 1 and (a / "db.txt").read_text() == "two"
    # A machine whose instance wrote more without saving (a crash) keeps what it holds.
    (a / "db.txt").write_text("three, unsaved")
    assert restore(store, a) is None and (a / "db.txt").read_text() == "three, unsaved"
    assert local_generation(a) == 1


def test_the_download_command_says_what_is_saved(tmp_path):
    store = state_store(str(tmp_path / "root"), "dash", 1)
    state = tmp_path / "a" / "state"
    state.mkdir(parents=True)
    (state / "keep").write_text("k")
    (state / "cache").write_text("c")
    save(store, state, download="cp $DUCKSTRING_APP_STATE/keep $DUCKSTRING_APP_DOWNLOAD/keep")
    other = tmp_path / "b" / "state"
    restore(store, other)
    assert sorted(p.name for p in other.iterdir()) == ["keep"]
    with pytest.raises(StateError, match="exited with code 3"):
        save(store, state, download="exit 3")
