"""Start an App instance from Edge storage alone (plans/edge-storage.md)::

    python -m duckstring.edge.boot STORAGE NAME@MAJOR [--build BUILD] [--dir DIR] [--port PORT] [--status-port PORT]
                                   [--catchment URL --edge NAME] [--follow [SECONDS]]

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

On an Edge its operator runs (``edge add --compute external``), nothing sends the instance its line's state, so the
boot fetches it: with ``--catchment`` and ``--edge`` (the Edge's token in ``DUCKSTRING_EDGE_TOKEN``) it reads
``GET /api/edges/{edge}/state`` and starts the build the Catchment names, with the line's ``env``. With ``--follow``
the boot stays as the App's parent instead of replacing itself: every ``SECONDS`` (default 30) it checks for another
build (or a restart, or a Kill, from the Catchment's state; else ``current.json``), unpacks it beside the running one,
then stops the App and starts the new build. It ends when the App does, with its exit code.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from . import MANIFEST, POINTER, build_dir, line_dir, parts

TOKEN_ENV = "DUCKSTRING_EDGE_TOKEN"  # the Edge's token, for its state at the Catchment; never an argument
FOLLOW_EVERY_S = 30.0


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


def fetch_line(catchment: str, edge: str, token: str, name: str, major: int) -> dict:
    """The line's entry in the Edge's state at the Catchment (``GET /api/edges/{edge}/state``): its build, manifest,
    ``env``, ``state``, ``restart`` and ``error``. **Never log its ``env``.**"""
    url = f"{catchment.rstrip('/')}/api/edges/{quote(edge, safe='')}/state"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as r:
            state = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace").strip()[:300]
        raise BootError(f"the Catchment answered {e.code} for Edge {edge}'s state: {detail}") from None
    except urllib.error.URLError as e:
        raise BootError(f"couldn't reach the Catchment at {catchment}: {e.reason}") from None
    line = next((ln for ln in state.get("lines") or [] if ln.get("name") == name and ln.get("major") == major), None)
    if line is None:
        raise BootError(f"{name}@{major} isn't one of Edge {edge}'s Apps: it isn't deployed, or isn't published "
                        "to the Edge yet")
    if line.get("error"):
        raise BootError(f"{name}@{major} can't be served at the Edge: {line['error']}")
    return line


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


def prepare(source: Source, manifest: dict, work: Path, *, port: int, extra_env: dict[str, str] | None = None,
            build_root: Path | None = None) -> tuple[Path, dict[str, str]]:
    """Unpack the line's build under ``build_root`` (default ``work``) and return the directory to run in and the
    App's environment, with ``extra_env`` (the line's ``env`` from the Edge's state) over the boot's own. The cache,
    state and runtime directories are ``work``'s, shared by every build the boot starts."""
    command = (manifest.get("app") or {}).get("command")
    if not command:
        raise BootError(f"{manifest['name']}@{manifest['major']} has no [app] command: an Edge serves its static "
                        "files without an instance")
    root = build_root or work
    code, env_dir, runtime = root / "code", root / "env", work / "runtime"
    for d in (code, env_dir):
        shutil.rmtree(d, ignore_errors=True)
    source.unpack(manifest["code"], code)
    env = {k: v for k, v in os.environ.items() if k not in ("DUCKSTRING_API_KEY", TOKEN_ENV)}
    env.update(extra_env or {})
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


class _Wanted:
    """What the boot should be running: a build's manifest, the line's ``env``, a marker that changes when the
    instance should be replaced (another build, a redeploy, a restart) and whether the App is killed."""

    def __init__(self, manifest: dict, env: dict[str, str], marker: tuple, stopped: bool = False):
        self.manifest, self.env, self.marker, self.stopped = manifest, env, marker, stopped


def _wanted(source: Source, name: str, major: int, build: str | None, remote: tuple[str, str, str] | None) -> _Wanted:
    if remote is not None:
        line = fetch_line(*remote, name, major)
        return _Wanted(line["manifest"], line.get("env") or {}, (line["build"], line.get("restart") or 0),
                       line.get("state") == "stopped")
    manifest = read_manifest(source, name, major, build)
    return _Wanted(manifest, {}, (manifest["build"], manifest.get("deployed_at")))


def _log(message: str) -> None:
    print(f"duckstring.edge.boot: {message}", file=sys.stderr, flush=True)


class _Child:
    """The App, run by the boot when it follows the line."""

    def __init__(self, proc: subprocess.Popen, root: Path, grace_s: float):
        self.proc, self.root, self.grace_s = proc, root, grace_s

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(self.grace_s)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
            except ProcessLookupError:
                pass
        shutil.rmtree(self.root, ignore_errors=True)


def _follow(source: Source, name: str, major: int, work: Path, args, remote, first: _Wanted, cwd: Path,
            env: dict[str, str], root: Path, every: float) -> int:
    """Run the App as a child and replace it when the line moves on (the module's docstring). Returns its exit code
    when it ends by itself, else 0 once the boot is told to stop."""
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    def start(wanted: _Wanted, cwd: Path, env: dict[str, str], root: Path) -> _Child:
        proc = subprocess.Popen(["/bin/sh", "-c", "exec " + wanted.manifest["app"]["command"]], cwd=cwd, env=env,
                                start_new_session=True)
        grace = float((wanted.manifest.get("app") or {}).get("stop_grace_s") or 10)
        return _Child(proc, root, grace)

    current = first
    child = None if first.stopped else start(first, cwd, env, root)
    if child is None:
        shutil.rmtree(root, ignore_errors=True)
        _log(f"{name}@{major} is killed on the Catchment: waiting for it to be started again")
    starts, checked = 0, time.monotonic()
    while not stop.wait(0.5):
        if child is not None and child.proc.poll() is not None:
            code = child.proc.returncode
            child.stop()
            _log(f"the App exited ({code})")
            return code or 1
        if time.monotonic() - checked < every:
            continue
        checked = time.monotonic()
        try:
            wanted = _wanted(source, name, major, args.build, remote)
        except (BootError, OSError, ValueError, KeyError) as e:
            _log(f"couldn't check for a new build ({e}); keeping the one running")
            continue
        if wanted.stopped:
            if child is not None:
                _log(f"{name}@{major} was killed on the Catchment: stopping it")
                child.stop()
                child = None
            current = wanted
            continue
        if child is not None and wanted.marker == current.marker:
            continue
        starts += 1
        new_root = work / "builds" / f"{starts}"
        try:
            new_cwd, new_env = prepare(source, wanted.manifest, work, port=args.port, extra_env=wanted.env,
                                       build_root=new_root)
        except (BootError, OSError, ValueError, KeyError) as e:
            _log(f"couldn't unpack build {wanted.manifest.get('build')} ({e}); keeping the one running")
            shutil.rmtree(new_root, ignore_errors=True)
            continue
        _log(f"starting build {wanted.manifest['build']}")
        if child is not None:
            child.stop()
        child, current = start(wanted, new_cwd, new_env, new_root), wanted
    if child is not None:
        child.stop()
    return 0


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
    parser.add_argument("--catchment", help="the Catchment's address, to fetch the line's state from (an Edge added "
                                            "with --compute external); the Edge's token in $DUCKSTRING_EDGE_TOKEN")
    parser.add_argument("--edge", help="the Edge's name on the Catchment, with --catchment")
    parser.add_argument("--follow", type=float, nargs="?", const=FOLLOW_EVERY_S, default=None, metavar="SECONDS",
                        help="stay as the App's parent and start each new build, checking every SECONDS (default 30)")
    args = parser.parse_args(argv)
    name, _, major_text = args.app.rpartition("@")
    if not name or not major_text.isdigit():
        parser.error("name the App's major line: NAME@MAJOR")
    major = int(major_text)
    remote = None
    if args.catchment or args.edge:
        token = os.environ.get(TOKEN_ENV)
        if not (args.catchment and args.edge and token):
            parser.error(f"--catchment and --edge go together, with the Edge's token in ${TOKEN_ENV}")
        if args.build:
            parser.error("--build and --catchment: the Catchment names the build")
        remote = (args.catchment, args.edge, token)
    source = Source(args.storage)
    progress = Progress()
    status = serve_status(args.status_port, progress) if args.status_port else None
    work = Path(args.dir)
    root = work / "builds" / "0" if args.follow else None
    try:
        wanted = _wanted(source, name, major, args.build, remote)
        if wanted.stopped and not args.follow:
            raise BootError(f"{name}@{major} is killed on the Catchment")
        work.mkdir(parents=True, exist_ok=True)
        fetching = start_prefetch(source, wanted.manifest, work, progress)
        cwd, env = prepare(source, wanted.manifest, work, port=args.port, extra_env=wanted.env, build_root=root)
        progress.code = True
        if fetching is not None:
            fetching.join()
    except BootError as e:
        _log(str(e))
        raise SystemExit(1) from None
    if status is not None:
        status.shutdown()
        status.server_close()
    if args.follow:
        raise SystemExit(_follow(source, name, major, work, args, remote, wanted, cwd, env, root, args.follow))
    os.chdir(cwd)
    os.execve("/bin/sh", ["/bin/sh", "-c", "exec " + wanted.manifest["app"]["command"]], env)


if __name__ == "__main__":
    main()
