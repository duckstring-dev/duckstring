"""Start an App instance from Edge storage alone (plans/edge-storage.md)::

    python -m duckstring.edge.boot STORAGE NAME@MAJOR [--build BUILD] [--dir DIR] [--port PORT] [--status-port PORT]

``STORAGE`` is the Edge storage's root: an object-store URI (credentials as its query, as a data root takes them), a
local directory, or an ``https://`` base URL (a public bucket, or an endpoint the Edge serves its storage from).
The boot reads the line's manifest (``current.json``, or a named build's), fetches and unpacks the App's code and its
environment overlay, points the overlay's scripts at this machine's Python, sets the environment an App gets on the
Catchment (``PORT``, ``DUCKSTRING_APP_PATH``, ``DUCKSTRING_APP``) and replaces itself with ``[app] command`` in the
code's directory. It needs no Catchment: it runs on the Edge's image, which carries Duckstring.

While it unpacks, it fetches the line's Source copies into the instance's cache (``edge.cache.prefetch``), so the
App's port opens with its data on disk. With ``--status-port`` it answers ``GET /`` there until it starts the App,
with how far it has got: ``{"code": bool, "data": {"done": bytes, "total": bytes} | null}`` (``data`` null until the
listing is in, or for a line with no Sources); a loading page shows it.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import MANIFEST, POINTER, build_dir, line_dir, parts


class BootError(RuntimeError):
    """The line can't be started from this storage: no manifest, or nothing to run."""


class Source:
    """Reads files from Edge storage by their path under its root."""

    def __init__(self, location: str):
        self.location = location
        self.http = location.startswith(("http://", "https://"))
        if not self.http:
            from ..storage import get_storage

            self.storage = get_storage(location)

    def _url(self, path: str) -> str:
        u = urlsplit(self.location)
        return urlunsplit((u.scheme, u.netloc, u.path.rstrip("/") + "/" + path, u.query, ""))

    def read_text(self, path: str) -> str | None:
        if self.http:
            try:
                with urllib.request.urlopen(self._url(path), timeout=30) as r:
                    return r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                raise
        return self.storage.read_text(*parts(path))

    def unpack(self, path: str, dest: Path) -> None:
        """Extract the gzipped tar at ``path`` into ``dest``, streamed from an HTTP source."""
        dest.mkdir(parents=True, exist_ok=True)
        if self.http:
            with urllib.request.urlopen(self._url(path), timeout=60) as r:
                with tarfile.open(fileobj=r, mode="r|gz") as tar:
                    _extract(tar, dest)
            return
        with tempfile.TemporaryDirectory(prefix=".fetch-", dir=dest.parent) as tmp:
            local = self.storage.fetch(Path(tmp) / "file.tar.gz", *parts(path))
            with tarfile.open(local, mode="r:gz") as tar:
                _extract(tar, dest)


def _extract(tar: tarfile.TarFile, dest: Path) -> None:
    if hasattr(tarfile, "data_filter"):
        tar.extractall(dest, filter="data")
        return
    root = dest.resolve()  # pragma: no cover - Pythons without extraction filters
    for member in tar:
        target = (root / member.name).resolve()
        if target != root and root not in target.parents:
            raise BootError(f"archive member escapes its directory: {member.name}")
        tar.extract(member, dest)


def read_manifest(source: Source, name: str, major: int, build: str | None = None) -> dict:
    path = f"{build_dir(name, major, build)}/{MANIFEST}" if build else f"{line_dir(name, major)}/{POINTER}"
    text = source.read_text(path)
    if not text:
        raise BootError(f"no {name}@{major}{f' build {build}' if build else ''} in {source.location}")
    return json.loads(text)


def repoint_scripts(bin_dir: Path, python: str) -> None:
    """Scripts in an overlay name the Python of the machine that built it on their ``#!`` line; point them at this
    one, which runs them with the overlay on ``PYTHONPATH``."""
    if not bin_dir.is_dir():
        return
    for path in bin_dir.iterdir():
        if not path.is_file():
            continue
        data = path.read_bytes()
        if not data.startswith(b"#!"):
            continue
        first, _, rest = data.partition(b"\n")
        if b"python" not in first:
            continue
        path.write_bytes(f"#!{python}".encode() + b"\n" + rest)
        path.chmod(0o755)


class Progress:
    """How far the boot has got, for its status port."""

    def __init__(self):
        self.code = False
        self.data: dict | None = None
        self._lock = threading.Lock()

    def bytes(self, done: int, total: int) -> None:
        with self._lock:
            self.data = {"done": done, "total": total}

    def view(self) -> dict:
        with self._lock:
            return {"code": self.code, "data": dict(self.data) if self.data else None}


def serve_status(port: int, progress: Progress) -> ThreadingHTTPServer:
    """Answer ``GET /`` on ``port`` with ``progress`` until the boot starts the App (its socket isn't inherited)."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps(progress.view()).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def start_prefetch(source: Source, manifest: dict, work: Path, progress: Progress | None = None) -> threading.Thread | None:
    """Fetch the line's Source copies into the instance's cache in a thread (the module's docstring). A failure is
    only reported: the App then reads each file when it first needs it."""
    if not manifest.get("data") or source.http:
        return None
    from ..storage import get_storage
    from .cache import cache_dir, cache_max_bytes, prefetch

    def run():
        try:
            store = get_storage(source.location).child(*parts(manifest["data"]))
            got = prefetch(store, cache_dir(work / "cache"), max_bytes=cache_max_bytes(),
                           progress=progress.bytes if progress else None)
            print(f"duckstring.edge.boot: fetched {got['files']} data files ({got['bytes']} bytes)",
                  file=sys.stderr, flush=True)
        except Exception as e:  # noqa: BLE001 - never stops the App starting
            print(f"duckstring.edge.boot: couldn't fetch the data ahead ({type(e).__name__}: {e}); the App reads it "
                  "as it goes", file=sys.stderr, flush=True)

    thread = threading.Thread(target=run, name="duckstring-prefetch", daemon=True)
    thread.start()
    return thread


def prepare(source: Source, manifest: dict, work: Path, *, port: int) -> tuple[Path, dict[str, str]]:
    """Unpack the line's build under ``work`` and return the directory to run in and the App's environment."""
    command = (manifest.get("app") or {}).get("command")
    if not command:
        raise BootError(f"{manifest['name']}@{manifest['major']} has no [app] command: an Edge serves its static "
                        "files without an instance")
    code, env_dir, runtime = work / "code", work / "env", work / "runtime"
    for d in (code, env_dir):
        shutil.rmtree(d, ignore_errors=True)
    source.unpack(manifest["code"], code)
    env = {k: v for k, v in os.environ.items() if k != "DUCKSTRING_API_KEY"}
    path = [str(Path(sys.executable).parent), env.get("PATH", "")]
    if manifest.get("env"):
        source.unpack(manifest["env"], env_dir)
        repoint_scripts(env_dir / "bin", sys.executable)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(env_dir), env.get("PYTHONPATH")) if p)
        path.insert(0, str(env_dir / "bin"))
    env["PATH"] = os.pathsep.join(p for p in path if p)
    env["PORT"] = str(port)
    env["PYTHONUNBUFFERED"] = "1"
    env["DUCKSTRING_APP_PATH"] = manifest["path"]
    env["DUCKSTRING_EDGE_BUILD"] = manifest["build"]
    runtime.mkdir(parents=True, exist_ok=True)
    from ..app import RECORDS_ENV

    ca = env.pop("DUCKSTRING_RECORDS_CA", None)
    if ca and env.get(RECORDS_ENV):
        # A managed PostgreSQL's self-signed certificate, from the line's environment in the Edge's state: trusted
        # through a file, as an instance elsewhere trusts it (app_agent.py).
        path = runtime / "records-ca.pem"
        path.write_text(ca)
        sep = "&" if "?" in env[RECORDS_ENV] else "?"
        env[RECORDS_ENV] += f"{sep}sslrootcert={path}"
    if (manifest.get("app") or {}).get("state") == "local":
        state = work / "state"
        state.mkdir(parents=True, exist_ok=True)
        env["DUCKSTRING_APP_STATE"] = str(state)
    from ..app import ENV

    sources = manifest.get("sources") or {}
    cfg = {
        "name": manifest["name"], "major": manifest["major"], "version": manifest["version"], "root": str(work),
        "data_root": None, "sources": list(sources), "source_majors": sources, "runtime": str(runtime),
        "memory_limit": None, "spill": str(runtime / "spill"),
    }
    if manifest.get("data") and not source.http:
        # The copy of each Source the Catchment keeps on this Edge (plans/edge-apps.md), read through a disk cache:
        # DuckDB reads Parquet from an https:// root with range requests it can't list, so only a store serves it.
        cfg["edge"] = {"storage": source.location, "data": manifest["data"], "freshness": manifest.get("freshness"),
                       "cache": str(work / "cache")}
    env[ENV] = json.dumps(cfg)
    return code, env


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m duckstring.edge.boot", description=__doc__.split("\n\n")[0])
    parser.add_argument("storage", help="the Edge storage's root: an object-store URI, a directory or an https:// URL")
    parser.add_argument("app", help="the App line, NAME@MAJOR")
    parser.add_argument("--build", help="a build to start instead of the line's current one")
    parser.add_argument("--dir", default=os.environ.get("DUCKSTRING_EDGE_DIR", "/tmp/duckstring-app"),
                        help="where to unpack the App (default /tmp/duckstring-app)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8080),
                        help="the port the App listens on (default $PORT, else 8080)")
    parser.add_argument("--status-port", type=int, default=None,
                        help="a port to report how far the boot has got on, until the App starts")
    args = parser.parse_args(argv)
    name, _, major_text = args.app.rpartition("@")
    if not name or not major_text.isdigit():
        parser.error("name the App's major line: NAME@MAJOR")
    major = int(major_text)
    source = Source(args.storage)
    progress = Progress()
    status = serve_status(args.status_port, progress) if args.status_port else None
    try:
        manifest = read_manifest(source, name, major, args.build)
        work = Path(args.dir)
        work.mkdir(parents=True, exist_ok=True)
        fetching = start_prefetch(source, manifest, work, progress)
        cwd, env = prepare(source, manifest, work, port=args.port)
        progress.code = True
        if fetching is not None:
            fetching.join()
    except BootError as e:
        print(f"duckstring.edge.boot: {e}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
    # The status port closes with the exec (Python's sockets aren't inherited); the App's port opens after it.
    del status
    os.chdir(cwd)
    os.execve("/bin/sh", ["/bin/sh", "-c", "exec " + manifest["app"]["command"]], env)


if __name__ == "__main__":
    main()
