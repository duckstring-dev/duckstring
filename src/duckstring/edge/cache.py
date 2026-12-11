"""A disk cache under an App instance's reads at an Edge (plans/edge-apps.md).

DuckDB reads a Parquet file in an object store with many small range requests, and some stores bill per request, so
an instance at an Edge fetches each published file it reads once, whole, to its own disk, and DuckDB reads the local
copy. Published files are never rewritten under the same name, except by a replayed Run, which changes the file's
size, and the size is part of the cache entry's name: a size is trusted for :data:`SIZE_TTL_S`, then asked again.
The cache keeps at most ``max_bytes``, dropping the least recently read files first.

:class:`CachedStorage` wraps a :class:`~duckstring.storage.Storage`: listings and small files go to the store as
before; only :meth:`uri` of a Parquet file answers with a local path.

:func:`prefetch` runs in the Edge boot, before the App starts: one listing of the line's Source copies, then every
sidecar and Parquet file fetched in parallel, and a snapshot of the listing and the sidecars written beside the cache.
For :data:`SNAPSHOT_TTL_S` after that listing, the handle answers listings, sizes and sidecars from the snapshot, so
a cold start's first requests read local files without a request to the store. The Edge copy writes a Source's
sidecar last and keeps a replaced file for a grace period (copy.py), so a snapshot that old still reads a whole,
present version of each Source.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from ..storage import Storage

DEFAULT_MAX_BYTES = 2 * 10**9
SIZE_TTL_S = 10.0  # how long a file's size, as a listing or a HEAD reported it, is trusted
SNAPSHOT_TTL_S = 60.0  # how long the boot's snapshot is trusted: it covers the App's own start and first requests
SNAPSHOT = ".snapshot.json"
TEXT_MAX_BYTES = 1 << 20  # sidecars and other small JSON kept in the snapshot
PREFETCH_WORKERS = 16
_lock = threading.Lock()


class _Cache:
    def __init__(self, directory: Path, max_bytes: int):
        self.dir = Path(directory)
        self.max_bytes = max_bytes
        self.sizes: dict[str, tuple[int, float]] = {}  # (size, when seen), by the store's address of the file
        self.dir.mkdir(parents=True, exist_ok=True)
        self.snapshot: dict | None = None
        try:
            self.snapshot = json.loads((self.dir / SNAPSHOT).read_text())
        except (OSError, ValueError):
            pass

    def snap(self) -> dict | None:
        """The boot's snapshot while it is trusted, else None (and it is dropped)."""
        s = self.snapshot
        if s is None:
            return None
        if time.time() - s.get("at", 0) >= SNAPSHOT_TTL_S:
            self.snapshot = None
            return None
        return s

    def fill(self, store, rel: tuple[str, ...], size: int) -> Path:
        """The cached copy of the file at ``rel`` under ``store`` (fetched now when it isn't here)."""
        local = self.path_for(store.uri(*rel), rel[-1], size)
        if local.is_file():
            os.utime(local)  # recently read: kept longest
            return local
        tmp = local.with_name(f".{local.name}.{os.getpid()}.{threading.get_ident()}")
        if store.is_local:
            shutil.copyfile(store.fetch(tmp, *rel), tmp)
        else:
            store.fetch(tmp, *rel)
        os.replace(tmp, local)
        return local

    def path_for(self, address: str, name: str, size: int | None) -> Path:
        digest = hashlib.sha256(address.encode()).hexdigest()[:20]
        return self.dir / f"{digest}-{size if size is not None else 'x'}-{name}"

    def evict(self) -> None:
        with _lock:
            entries = []
            total = 0
            for e in os.scandir(self.dir):
                if e.is_file() and not e.name.startswith("."):
                    st = e.stat()
                    entries.append((st.st_atime, st.st_size, e.path))
                    total += st.st_size
            for _, size, path in sorted(entries):
                if total <= self.max_bytes:
                    break
                try:
                    os.unlink(path)
                    total -= size
                except OSError:
                    pass


class CachedStorage(Storage):
    """A :class:`~duckstring.storage.Storage` whose Parquet files are read from a local cache. Everything else is
    the wrapped store's."""

    def __init__(self, inner, cache: _Cache | None = None, *, directory: Path | None = None,
                 max_bytes: int = DEFAULT_MAX_BYTES, rel: tuple[str, ...] = ()):
        self._inner = inner
        self._rel = rel  # where this is below the store the snapshot lists
        if cache is None:
            cache = _Cache(Path(directory), max_bytes)
            if cache.snapshot is not None and cache.snapshot.get("root") != inner.uri():
                cache.snapshot = None  # another store's
            if cache.snapshot is not None and not inner.is_local:
                # Make the store's client now, beside the App's start, for the reads after the snapshot.
                threading.Thread(target=lambda: inner.fs, daemon=True).start()
        self._cache = cache

    def __getattr__(self, name):
        return getattr(self._inner, name)

    @property
    def is_local(self) -> bool:
        return self._inner.is_local

    @property
    def duckdb_readable(self) -> bool:
        return self._inner.duckdb_readable

    def __repr__(self) -> str:
        return f"CachedStorage({self._inner!r})"

    def child(self, *parts: str) -> "CachedStorage":
        return CachedStorage(self._inner.child(*parts), self._cache, rel=self._rel + parts)

    def _key(self, parts: tuple[str, ...]) -> str:
        return "/".join(self._rel + parts)

    def duckdb_setup(self, con) -> None:
        """Nothing to set up: DuckDB only reads the cache's local copies (:meth:`uri`)."""

    def read_text(self, *parts: str) -> str | None:
        snap = self._cache.snap()
        if snap is not None:
            key = self._key(parts)
            if key in snap["texts"]:
                return snap["texts"][key]
            if key not in snap["files"]:
                return None
        return self._inner.read_text(*parts)

    def size(self, *parts: str) -> int:
        snap = self._cache.snap()
        if snap is not None:
            return int(snap["files"].get(self._key(parts), 0))
        return self._inner.size(*parts)

    def exists(self, *parts: str) -> bool:
        snap = self._cache.snap()
        if snap is not None:
            key = self._key(parts)
            return key in snap["files"] or any(k.startswith(key + "/") for k in snap["files"])
        return self._inner.exists(*parts)

    def parquet_names(self, *parts: str) -> list[str]:
        return sorted(self.parquet_sizes(*parts))

    def parquet_sizes(self, *parts: str) -> dict[str, int]:
        snap = self._cache.snap()
        if snap is not None:
            prefix = self._key(parts) + "/" if self._rel + parts else ""
            return {k[len(prefix):]: int(v) for k, v in snap["files"].items()
                    if k.startswith(prefix) and "/" not in k[len(prefix):] and k.endswith(".parquet")}
        sizes = self._inner.parquet_sizes(*parts)
        now = time.monotonic()
        for n, size in sizes.items():
            self._cache.sizes[self._inner.uri(*parts, n)] = (size, now)
        return sizes

    def uri(self, *parts: str) -> str:
        if not parts or not parts[-1].endswith(".parquet"):
            return self._inner.uri(*parts)
        address = self._inner.uri(*parts)
        seen = self._cache.sizes.get(address)
        snap = self._cache.snap()
        if snap is not None and self._key(parts) in snap["files"]:
            size = int(snap["files"][self._key(parts)])
        elif seen is not None and time.monotonic() - seen[1] < SIZE_TTL_S:
            size = seen[0]
        else:
            size = self._inner.size(*parts)
            if not size:
                # Not there: a local path that isn't either, so DuckDB reports a missing file (it has no access to
                # the store: duckdb_setup).
                return str(self._cache.path_for(address, parts[-1], None)).replace("'", "''")
            self._cache.sizes[address] = (size, time.monotonic())
        fetched = not self._cache.path_for(address, parts[-1], size).is_file()
        local = self._cache.fill(self._inner, parts, size)
        if fetched:
            self._cache.evict()
        return str(local).replace("'", "''")


def cache_dir(default: Path) -> Path:
    return Path(os.environ.get("DUCKSTRING_EDGE_CACHE") or default)


def cache_max_bytes() -> int:
    raw = os.environ.get("DUCKSTRING_EDGE_CACHE_BYTES")
    if not raw:
        return DEFAULT_MAX_BYTES
    from ..core import parse_size

    return parse_size(raw)


def _forward(name):
    def method(self, *args, **kwargs):
        return getattr(self._inner, name)(*args, **kwargs)

    method.__name__ = name
    return method


# Storage's own methods aren't reached through __getattr__: everything CachedStorage doesn't answer itself is the
# wrapped store's.
for _name in ("glob", "is_dir", "names", "subdir_names", "mkdir", "remove", "rmtree", "read_bytes", "write_text",
              "write_bytes", "write_new", "put_file", "copy_to", "copy_dir_to", "move_into", "put_tree", "fetch"):
    setattr(CachedStorage, _name, _forward(_name))


def prefetch(store, directory: Path, *, max_bytes: int = DEFAULT_MAX_BYTES,
             progress: Callable[[int, int], None] | None = None, workers: int = PREFETCH_WORKERS) -> dict:
    """Fetch what an instance at an Edge reads before it starts (the module's docstring): ``store`` is the line's
    Source copies, as the handle's :class:`CachedStorage` wraps them. Parquet files go into the cache in parallel,
    newest names first, up to ``max_bytes``; ``progress(done, total)`` follows their bytes. Writes the snapshot last
    and returns ``{"files", "bytes"}`` fetched."""
    from .copy import files

    cache = _Cache(Path(directory), max_bytes)
    at = time.time()
    listing = files(store)
    texts: dict[str, str | None] = {}
    small = [k for k, size in listing.items() if k.endswith(".json") and size <= TEXT_MAX_BYTES]
    chosen: list[str] = []
    total = 0
    for k in sorted((k for k in listing if k.endswith(".parquet")), key=lambda k: k.rsplit("/", 1)[-1], reverse=True):
        if total + listing[k] <= max_bytes:
            chosen.append(k)
            total += listing[k]
    done = 0
    count = threading.Lock()
    if progress:
        progress(0, total)

    def text(k: str) -> None:
        texts[k] = store.read_text(*k.split("/"))

    def parquet(k: str) -> None:
        nonlocal done
        cache.fill(store, tuple(k.split("/")), listing[k])
        with count:
            done += listing[k]
            if progress:
                progress(done, total)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for f in [pool.submit(text, k) for k in small] + [pool.submit(parquet, k) for k in chosen]:
            f.result()
    snapshot = {"at": at, "root": store.uri(), "files": listing, "texts": texts}
    tmp = cache.dir / f".{SNAPSHOT}.{os.getpid()}"
    tmp.write_text(json.dumps(snapshot))
    os.replace(tmp, cache.dir / SNAPSHOT)
    return {"files": len(chosen), "bytes": total}

