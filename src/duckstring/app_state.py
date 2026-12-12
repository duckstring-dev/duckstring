"""An App's state directory kept in the data root (lean-catchment part 4).

An App with ``[app] state = "local"`` and compute of its own (``[pond] duck``) runs one instance, on that compute or on
the Catchment, so its state can't stay on one machine's disk. Whichever instance stops saves it to
``{data_root}/_apps/{name}/m{major}/``, and whichever starts restores it first. ``[app] download``, when declared, says
what a restore needs (it already does for ``catchment download``); otherwise the directory is copied whole, which is
consistent because the App has stopped.

Each save is a generation: ``state-{generation}.tar.gz`` and then ``state.json`` naming it (the commit), older archives
removed after. A machine remembers the generation its directory holds beside it (``{state}.gen``), so an instance
restores only a newer one: a Catchment instance that crashed before saving keeps what it wrote since.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

META = "state.json"
SAVE_TIMEOUT_S = 600.0  # a download command's limit, as for catchment download


class StateError(Exception):
    """Saving or restoring an App's state failed."""


def state_store(data_root: str, name: str, major: int):
    """Where ``name@major``'s state is kept in the data root."""
    from .storage import get_storage

    return get_storage(data_root).child("_apps", name, f"m{major}")


def _marker(state_dir: Path) -> Path:
    return state_dir.parent / f"{state_dir.name}.gen"


def local_generation(state_dir: Path) -> int:
    """The generation ``state_dir`` holds (``-1``: none restored or saved here)."""
    try:
        return int(_marker(state_dir).read_text().strip())
    except (OSError, ValueError):
        return -1


def stored_generation(store) -> tuple[int, str | None]:
    """The newest saved generation and its archive's name, or ``(-1, None)``."""
    text = store.read_text(META)
    if not text:
        return -1, None
    meta = json.loads(text)
    return int(meta["generation"]), meta["file"]


def restore(store, state_dir: Path) -> int | None:
    """Replace ``state_dir`` with the saved state when it is newer than what the directory holds. Returns the
    generation restored, or ``None`` when there was nothing newer."""
    generation, file = stored_generation(store)
    if file is None or generation <= local_generation(state_dir):
        return None
    state_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = state_dir.with_name(f"{state_dir.name}.restoring")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    with tempfile.TemporaryDirectory() as tmp:
        archive = store.fetch(Path(tmp) / file, file)
        with tarfile.open(archive, "r:gz") as tf:
            try:
                tf.extractall(staging, filter="data")  # nothing outside the directory, no devices or links out
            except TypeError:  # pragma: no cover - a Python without extraction filters
                for member in tf.getmembers():
                    target = (staging / member.name).resolve()
                    if not str(target).startswith(str(staging.resolve())) or not (member.isfile() or member.isdir()):
                        raise StateError(f"the saved state holds {member.name!r}, which isn't a plain file") from None
                tf.extractall(staging)
    shutil.rmtree(state_dir, ignore_errors=True)
    staging.rename(state_dir)
    _marker(state_dir).write_text(str(generation))
    return generation


def save(store, state_dir: Path, *, download: str | None = None, cwd: Path | None = None,
         env: dict[str, str] | None = None, timeout: float = SAVE_TIMEOUT_S) -> int:
    """Save ``state_dir`` as the next generation: what ``download`` writes when given (run in ``cwd`` with ``env``,
    ``DUCKSTRING_APP_STATE`` and ``DUCKSTRING_APP_DOWNLOAD`` set), else the directory itself. Returns the
    generation. Raises :class:`StateError`."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        source = state_dir
        if download:
            source = Path(tmp) / "download"
            source.mkdir()
            run_env = dict(env if env is not None else os.environ)
            run_env.update({"DUCKSTRING_APP_STATE": str(state_dir), "DUCKSTRING_APP_DOWNLOAD": str(source)})
            try:
                done = subprocess.run(["/bin/sh", "-c", download], cwd=cwd, env=run_env, capture_output=True,
                                      text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise StateError(f"the App's download command took longer than {timeout:.0f}s") from None
            if done.returncode != 0:
                tail = (done.stdout + done.stderr).strip()[-2000:]
                raise StateError(f"the App's download command exited with code {done.returncode}: {tail}")
        generation = max(stored_generation(store)[0], local_generation(state_dir)) + 1
        file = f"state-{generation}.tar.gz"
        archive = Path(tmp) / file
        with tarfile.open(archive, "w:gz") as tf:
            for path in sorted(source.rglob("*")):
                if path.is_file() or (path.is_dir() and not any(path.iterdir())):
                    tf.add(path, arcname=str(path.relative_to(source)), recursive=False)
        store.put_file(archive, file)
    store.write_text(json.dumps({"generation": generation, "file": file,
                                 "saved_at": datetime.now(timezone.utc).isoformat()}), META)
    for old in store.names():
        if old.startswith("state-") and old.endswith(".tar.gz") and old != file:
            store.remove(old)
    _marker(state_dir).write_text(str(generation))
    return generation
