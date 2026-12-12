"""The **storage seam** — a directory-shaped location the data plane writes its blobs into.

The Catchment runtime splits along two storage classes (see ``plans/storage-decoupling.md``):

- **Hot state** (``duck.db``, the per-Pond ``pond.db`` ledgers, the ``registry.duckdb`` working
  registries, ``config.toml``) needs POSIX semantics — byte-range writes, ``fsync``, advisory locking —
  so it **always** lives on a local POSIX path and never routes through this seam.
- **Data blobs** (overwrite versions, Parquet parts, ``__base/`` chunks, ``__band/`` bands, the
  ``_trickle.json`` sidecars) are write-once / atomic-overwrite objects that only ever
  need an object-level atomic PUT — so they can live in an object store (S3/GCS/ABFS) or a Databricks
  Volume. This seam is what lets ``DUCKSTRING_DATA_ROOT`` be a URI rather than a local path.

Two implementations:

- :class:`LocalStorage` — today's behaviour exactly: a ``Path`` root with ``tmp + os.replace`` atomic
  writes. A Databricks Volume mounted at ``/Volumes/…`` is just a local path here, as is the default (the
  state root's ``ponds/``).
- :class:`VolumeStorage` — a ``/Volumes/…`` path on a machine that doesn't mount Volumes (a Databricks App),
  through the Files API (:mod:`duckstring.volumes`). DuckDB can't reach it (``duckdb_readable`` is false), so
  it only ever holds the durable copy of a publish that is read locally.
- :class:`ObjectStorage` — ``fsspec``-backed (``s3://``, ``gs://``, ``abfss://``, the ``databricks``
  filesystem). An atomic-overwrite is a single-object PUT — object stores make that atomic, so the
  rename dance is unnecessary; ``list`` is a list-prefix and ``delete`` is a delete-object.

Bulk Parquet I/O (``COPY … TO`` / ``read_parquet``) does **not** go byte-by-byte
through this seam — DuckDB reads and writes object storage natively over ``httpfs``. So the seam returns
**URIs** (:meth:`Storage.uri` / :meth:`Storage.glob`) that a DuckDB statement targets directly, and
implements only the filesystem-shaped operations around them (list / exists / size / delete / atomic
single-file commit). :meth:`Storage.duckdb_setup` configures a connection's credentials once.

Single-writer-per-line (the "run exactly ONE app process" invariant) is what makes object-store commits
safe without distributed locks — there is never a competing writer to a given ``name@major`` line.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

log = logging.getLogger(__name__)

# URI schemes that mean "object store / fsspec", as opposed to a local POSIX path. A bare path or a
# ``file://`` URI is local; everything else routes through fsspec + DuckDB httpfs.
_OBJECT_SCHEMES = {"s3", "s3a", "gs", "gcs", "abfs", "abfss", "az", "wasb", "wasbs", "databricks", "dbfs"}


def _split_query(uri: str) -> tuple[str, dict[str, str]]:
    """Split a data-root URI into ``(base_without_query, query_params)``. Credentials and options ride
    the query string (``s3://bucket/p?region=eu-west-1&key_id=${env:K}&secret=${env:S}``); they are
    stripped from the URI DuckDB/fsspec address and resolved separately at runtime."""
    parts = urlsplit(uri)
    params: dict[str, str] = {}
    if parts.query:
        from urllib.parse import parse_qsl

        params = dict(parse_qsl(parts.query, keep_blank_values=True))
    base = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return base, params


def is_object_uri(uri: str) -> bool:
    """Whether ``uri`` addresses an object store (fsspec scheme) rather than a local POSIX path. A bare
    path, ``~``-path, or ``file://`` URI is local; ``s3://`` / ``gs://`` / ``abfss://`` / ``databricks://``
    etc. are object stores."""
    scheme = urlsplit(uri).scheme.lower()
    return scheme in _OBJECT_SCHEMES


def volume_api(location: str | os.PathLike) -> bool:
    """Whether a ``/Volumes/...`` location is reached through the Files API rather than as a local path: where
    ``/Volumes`` isn't mounted (a Databricks App doesn't mount it). ``DUCKSTRING_VOLUMES`` = ``api`` or ``mount``
    decides it instead."""
    text = os.fspath(location)
    if text != "/Volumes" and not text.startswith("/Volumes/"):
        return False
    mode = os.environ.get("DUCKSTRING_VOLUMES", "").lower()
    if mode in ("api", "mount"):
        return mode == "api"
    return not os.path.isdir("/Volumes")


def get_storage(location: str | os.PathLike, params: dict[str, str] | None = None) -> "Storage":
    """The :class:`Storage` for a data-root ``location`` (a local path or an object-store URI). Any
    credential/option query params already split off the URI are passed back in via ``params``."""
    text = os.fspath(location)
    if text.startswith("file://"):
        text = urlsplit(text).path
    if volume_api(text):
        return VolumeStorage(text)
    if is_object_uri(text):
        base, q = _split_query(text)
        merged = {**q, **(params or {})}
        return ObjectStorage(base, merged)
    return LocalStorage(Path(text).expanduser())  # a local path (or a file:// URI's)


class Storage:
    """A directory location the data plane reads and writes blobs in. Address files/subdirs beneath it
    by **POSIX-relative** name parts (``"table"``, ``"part.parquet"``, ``"t__base"``). ``None``/no parts
    addresses the directory itself."""

    is_local: bool = True
    # Whether DuckDB can read and write here (``uri``/``glob``/``copy_to``). False only for a Volume reached
    # through the Files API, which holds durable copies that are always read from a local restore.
    duckdb_readable: bool = True

    # ─── addressing ──────────────────────────────────────────────────────────────

    def child(self, *parts: str) -> "Storage":
        """A :class:`Storage` rooted at a subdirectory of this one."""
        raise NotImplementedError

    def uri(self, *parts: str) -> str:
        """The DuckDB-/fsspec-addressable string for a file (or this dir) — what a ``COPY … TO`` /
        ``read_parquet`` statement targets. Single-quotes are doubled for safe SQL interpolation."""
        raise NotImplementedError

    def glob(self, pattern: str = "*.parquet", *parts: str) -> str:
        """A DuckDB glob string (e.g. ``…/table/*.parquet``) for ``read_parquet``."""
        raise NotImplementedError

    # ─── inspection ──────────────────────────────────────────────────────────────

    def exists(self, *parts: str) -> bool:
        raise NotImplementedError

    def is_dir(self, *parts: str) -> bool:
        raise NotImplementedError

    def size(self, *parts: str) -> int:
        """The byte size of a file, or ``0`` if it does not exist."""
        raise NotImplementedError

    def parquet_names(self, *parts: str) -> list[str]:
        """The ``*.parquet`` file names directly under the addressed dir, sorted."""
        raise NotImplementedError

    def parquet_sizes(self, *parts: str) -> dict[str, int]:
        """``{name: bytes}`` for the ``*.parquet`` files directly under the addressed dir, in one listing where
        the backend allows (a size per file is a request per file on an object store)."""
        return {n: self.size(*parts, n) for n in self.parquet_names(*parts)}

    def names(self, *parts: str) -> list[str]:
        """*All* file names (not just ``*.parquet``) directly under the addressed dir, sorted."""
        raise NotImplementedError

    def subdir_names(self) -> list[str]:
        """The immediate subdirectory names of this dir, sorted."""
        raise NotImplementedError

    # ─── mutation ────────────────────────────────────────────────────────────────

    def mkdir(self, *parts: str) -> None:
        """Ensure the addressed directory exists (a no-op on object stores, which have no real dirs)."""

    def remove(self, *parts: str) -> None:
        """Delete a single file. Missing is not an error."""
        raise NotImplementedError

    def rmtree(self, *parts: str) -> None:
        """Delete a directory and everything under it. Missing is not an error."""
        raise NotImplementedError

    def read_text(self, *parts: str) -> str | None:
        """The file's text, or ``None`` if it does not exist."""
        raise NotImplementedError

    def read_bytes(self, *parts: str) -> bytes:
        raise NotImplementedError

    def write_text(self, text: str, *parts: str) -> None:
        """Atomically write ``text`` to the addressed file."""
        self.write_bytes(text.encode("utf-8"), *parts)

    def write_bytes(self, data: bytes, *parts: str) -> None:
        """Atomically write ``data`` to the addressed file."""
        raise NotImplementedError

    def write_new(self, data: bytes, *parts: str) -> None:
        """Write a file that is written once and never replaced (a change-files manifest). The same as
        :meth:`write_bytes`, except on a Volume, where it skips the shadow an overwrite needs."""
        self.write_bytes(data, *parts)

    def put_file(self, local: Path, *parts: str) -> None:
        """Upload one local file to the addressed location — streaming (never whole-file-in-memory),
        atomic at the destination. The Persist mirror's per-file primitive (plans/persist.md)."""
        raise NotImplementedError

    @contextmanager
    def copy_to(self, *parts: str) -> Iterator[str]:
        """Yield a URI for DuckDB to ``COPY … TO``, committing the result **atomically** to the addressed
        file on clean exit. Local: write a ``.tmp`` then ``os.replace``. Object store: write the object
        directly (a single-object PUT is atomic at the object level)."""
        raise NotImplementedError

    @contextmanager
    def copy_dir_to(self, *parts: str) -> Iterator[str]:
        """Yield a URI for a DuckDB ``COPY … TO '<dir>' (… FILE_SIZE_BYTES …)`` that writes a *directory*
        of size-bounded Parquet files. The staging directory is cleared first and on exit the caller is
        responsible for moving/keeping its produced files (see :meth:`move_into`)."""
        raise NotImplementedError

    def move_into(self, dest: "Storage", src_name: str, dest_name: str) -> None:
        """Move a file from this storage to ``dest`` under a new name (same backend; used to commit a
        staging chunk to its token-named home). Local: ``os.replace``. Object: an fsspec ``mv``."""
        raise NotImplementedError

    def put_tree(self, local: Path, *parts: str) -> None:
        """Publish a local file-or-directory ``local`` to the addressed location, **replacing** whatever
        is there (used to commit an :mod:`~duckstring.objects` Object's payload into ``objects/{name}/``).
        The addressed location mirrors ``local``'s contents. Local: an atomic dir swap; object store: drop
        the old prefix then ``put`` recursively."""
        raise NotImplementedError

    def fetch(self, dest: Path, *parts: str) -> Path:
        """Materialise the addressed file-or-subtree to a **local** path and return it. A local backend
        returns the real path in place (no copy — the result is read-only by contract); an object store
        downloads to ``dest`` (a file path for a single object, a directory for a subtree) and returns it."""
        raise NotImplementedError

    def duckdb_setup(self, con) -> None:
        """Configure ``con`` so DuckDB can read/write this storage (load ``httpfs`` + a credential
        secret for an object store). A no-op for local paths."""



# Serialises ObjectStorage.duckdb_setup (see there).
_DUCKDB_SETUP = threading.Lock()


def _s3_endpoint(params: dict) -> str | None:
    """An S3-compatible endpoint override (MinIO, Ceph, R2, moto), from the URI's ``?endpoint=`` or the
    ``DUCKSTRING_S3_ENDPOINT`` environment. Absent for real AWS, which addresses buckets by region."""
    from .egress import credentials

    raw = params.get("endpoint") or os.environ.get("DUCKSTRING_S3_ENDPOINT")
    return credentials.resolve(raw) if raw else None


def _split_endpoint(endpoint: str) -> tuple[str, bool]:
    """``(host:port, use_ssl)`` — DuckDB wants the host without a scheme plus a USE_SSL flag, where
    fsspec wants a full URL. A bare host defaults to https, as AWS does."""
    if "://" in endpoint:
        scheme, _, rest = endpoint.partition("://")
        return rest.rstrip("/"), scheme.lower() != "http"
    return endpoint.rstrip("/"), True


class LocalStorage(Storage):
    """A local POSIX directory — today's behaviour, byte-for-byte. Atomic writes are ``tmp + os.replace``."""

    is_local = True

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _abs(self, *parts: str) -> Path:
        return self.root.joinpath(*parts) if parts else self.root

    def child(self, *parts: str) -> "LocalStorage":
        return LocalStorage(self._abs(*parts))

    def uri(self, *parts: str) -> str:
        return str(self._abs(*parts)).replace("'", "''")

    def glob(self, pattern: str = "*.parquet", *parts: str) -> str:
        return str(self._abs(*parts, pattern)).replace("'", "''")

    def exists(self, *parts: str) -> bool:
        return self._abs(*parts).exists()

    def is_dir(self, *parts: str) -> bool:
        return self._abs(*parts).is_dir()

    def size(self, *parts: str) -> int:
        p = self._abs(*parts)
        return p.stat().st_size if p.exists() else 0

    def parquet_names(self, *parts: str) -> list[str]:
        d = self._abs(*parts)
        try:
            with os.scandir(d) as it:
                return sorted(e.name for e in it if e.name.endswith(".parquet") and e.is_file())
        except (FileNotFoundError, NotADirectoryError):
            return []

    def parquet_sizes(self, *parts: str) -> dict[str, int]:
        d = self._abs(*parts)
        try:
            with os.scandir(d) as it:
                return {e.name: e.stat().st_size for e in it if e.name.endswith(".parquet") and e.is_file()}
        except (FileNotFoundError, NotADirectoryError):
            return {}

    def names(self, *parts: str) -> list[str]:
        d = self._abs(*parts)
        return sorted(p.name for p in d.iterdir() if p.is_file()) if d.is_dir() else []

    def subdir_names(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if p.is_dir()) if self.root.is_dir() else []

    def mkdir(self, *parts: str) -> None:
        self._abs(*parts).mkdir(parents=True, exist_ok=True)

    def remove(self, *parts: str) -> None:
        self._abs(*parts).unlink(missing_ok=True)

    def rmtree(self, *parts: str) -> None:
        import shutil

        shutil.rmtree(self._abs(*parts), ignore_errors=True)

    def read_text(self, *parts: str) -> str | None:
        p = self._abs(*parts)
        return p.read_text(encoding="utf-8") if p.exists() else None

    def read_bytes(self, *parts: str) -> bytes:
        return self._abs(*parts).read_bytes()

    def write_bytes(self, data: bytes, *parts: str) -> None:
        dest = self._abs(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(dest)

    def put_file(self, local: Path, *parts: str) -> None:
        """Upload one local file to this storage at ``parts`` — streaming (never whole-file-in-memory),
        atomic at the destination. The Persist mirror's per-file primitive (plans/persist.md)."""
        import shutil

        dest = self._abs(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        shutil.copyfile(local, tmp)
        tmp.replace(dest)

    @contextmanager
    def copy_to(self, *parts: str) -> Iterator[str]:
        dest = self._abs(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        yield str(tmp).replace("'", "''")
        tmp.replace(dest)

    @contextmanager
    def copy_dir_to(self, *parts: str) -> Iterator[str]:
        import shutil

        staging = self._abs(*parts)
        if staging.exists():
            shutil.rmtree(staging)
        staging.parent.mkdir(parents=True, exist_ok=True)
        yield str(staging).replace("'", "''")

    def move_into(self, dest: "Storage", src_name: str, dest_name: str) -> None:
        assert isinstance(dest, LocalStorage)
        target = dest._abs(dest_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        self._abs(src_name).replace(target)

    def put_tree(self, local: Path, *parts: str) -> None:
        import shutil

        dest = self._abs(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(local, tmp)  # `local` is always a directory (an Object's staged payload)
        shutil.rmtree(dest, ignore_errors=True)
        tmp.replace(dest)

    def fetch(self, dest: Path, *parts: str) -> Path:
        return self._abs(*parts)  # already local — hand back the real path (read-only by contract)


class ObjectStorage(Storage):
    """An object-store directory addressed by a URI, ``fsspec``-backed. Atomic-overwrite = a single-object
    PUT (no tmp+rename). Credentials/options ride the URI query and were split off into ``params``;
    ``${env:NAME}`` references are resolved at construction (runtime), never persisted.

    Bulk Parquet I/O still runs through DuckDB over ``httpfs`` (see :meth:`duckdb_setup`); ``fsspec`` here
    only does the listing / existence / delete / small-file work."""

    is_local = False

    def __init__(self, base: str, params: dict[str, str] | None = None) -> None:
        self.base = base.rstrip("/")
        self.params = dict(params or {})
        self._fs = None  # lazily created fsspec filesystem
        self._fs_generation = -1  # the fetched credentials it was made with (credentials_url)

    # ─── fsspec ──────────────────────────────────────────────────────────────────

    @property
    def fs(self):
        if self._fs is not None and self.params.get("credentials_url"):
            _fetched_for(self.base, self.params)  # re-fetched when their life runs short
            if self._fs_generation != _token_generation:
                self._fs = None  # the filesystem holds the previous ones
        if self._fs is None:
            import fsspec

            from .egress import credentials

            scheme = urlsplit(self.base).scheme
            protocol = _FSSPEC_PROTOCOL.get(scheme, scheme)
            # NEVER cache directory listings. The Catchment and each Duck are SEPARATE processes writing to
            # the same object store; a Duck publishes a table's parts and the Catchment must see them on the
            # very next read. fsspec's default listings cache serves a stale PARENT listing — so `isdir` of a
            # freshly-written child returns False, `parquet_names` comes back empty, and a merge read raises
            # FileNotFoundError (an opaque 500 on the data viewer). Correctness across processes forbids it.
            opts: dict = {"use_listings_cache": False}
            if protocol == "abfs":
                opts.update(_adlfs_options(self.base, self.params))
            elif protocol == "gcs":
                opts.update(_gcsfs_options(self.params))
            for k, v in ({} if protocol in ("abfs", "gcs") else self.params).items():
                if k == "region":
                    # s3fs/aiobotocore takes the region under client_kwargs.region_name, NOT a bare
                    # ``region=`` kwarg (which raises); other backends derive it, so only pass it to s3.
                    if protocol == "s3":
                        opts.setdefault("client_kwargs", {})["region_name"] = credentials.resolve(v)
                elif k in ("key", "key_id", "secret", "token", "account_name", "account_key", "anon"):
                    opts[_FSSPEC_OPT.get(k, k)] = credentials.resolve(v)
            if self.params.get("credentials_url"):
                fetched = _fetched_for(self.base, self.params)
                if protocol == "s3":
                    opts.update(key=fetched["key_id"], secret=fetched["secret"], token=fetched.get("session_token"))
                elif protocol == "gcs":
                    from google.oauth2.credentials import Credentials

                    opts["token"] = Credentials(fetched["token"])
                elif protocol == "abfs":
                    opts.pop("account_key", None)
                    opts.pop("connection_string", None)
                    opts["sas_token"] = fetched["sas"]
                opts["skip_instance_cache"] = True
                self._fs_generation = _token_generation
            if protocol == "s3":
                endpoint = _s3_endpoint(self.params)
                if endpoint:
                    host, ssl = _split_endpoint(endpoint)
                    opts.setdefault("client_kwargs", {})["endpoint_url"] = f"{'https' if ssl else 'http'}://{host}"
            try:
                if protocol == "gcs" and self.params.get("credentials_url"):
                    # A token scoped to a prefix can't read a bucket's layout, and gcsfs's default filesystem asks
                    # before each operation (an UNKNOWN answer isn't cached), logging a warning each time. A Share
                    # bucket is never hierarchical, so the plain filesystem serves it (measured 2026-12-11).
                    from gcsfs.core import GCSFileSystem

                    self._fs = GCSFileSystem(**opts)
                else:
                    self._fs = fsspec.filesystem(protocol, **opts)
            except ImportError as exc:
                extra = _EXTRA_FOR_PROTOCOL.get(protocol)
                if extra is None:
                    raise
                raise ImportError(f"{scheme}:// storage needs the {extra} extra: duckstring install {extra}"
                                  ) from exc
        return self._fs

    def _key(self, *parts: str) -> str:
        """The fsspec path (scheme stripped of nothing — fsspec accepts the full URL) for the addressed
        file/dir."""
        if not parts:
            return self.base
        return self.base + "/" + str(PurePosixPath(*parts))

    # ─── addressing ──────────────────────────────────────────────────────────────

    def child(self, *parts: str) -> "ObjectStorage":
        return ObjectStorage(self._key(*parts), self.params)

    def uri(self, *parts: str) -> str:
        return self._key(*parts).replace("'", "''")

    def glob(self, pattern: str = "*.parquet", *parts: str) -> str:
        return (self._key(*parts) + "/" + pattern).replace("'", "''")

    # ─── inspection ──────────────────────────────────────────────────────────────

    def exists(self, *parts: str) -> bool:
        return self.fs.exists(self._key(*parts))

    def is_dir(self, *parts: str) -> bool:
        return self.fs.isdir(self._key(*parts))

    def size(self, *parts: str) -> int:
        key = self._key(*parts)
        try:
            return int(self.fs.info(key)["size"])
        except FileNotFoundError:
            return 0

    def _ls(self, key: str) -> list[dict]:
        """``fs.ls(key)`` returning ``[]`` for a missing prefix. Deliberately does NOT pre-check ``isdir``:
        that consults a (now-disabled) cached parent listing and can falsely report a freshly-written child
        absent — the very staleness that surfaced as a 500 on the data viewer. Listing the key directly is
        both correct and one S3 round-trip cheaper."""
        try:
            return self.fs.ls(key, detail=True)
        except FileNotFoundError:
            return []

    def parquet_names(self, *parts: str) -> list[str]:
        return sorted(
            e["name"].rstrip("/").rsplit("/", 1)[-1]
            for e in self._ls(self._key(*parts))
            if e.get("type") == "file" and e["name"].endswith(".parquet")
        )

    def parquet_sizes(self, *parts: str) -> dict[str, int]:
        return {
            e["name"].rstrip("/").rsplit("/", 1)[-1]: int(e.get("size") or 0)
            for e in self._ls(self._key(*parts))
            if e.get("type") == "file" and e["name"].endswith(".parquet")
        }

    def names(self, *parts: str) -> list[str]:
        return sorted(
            e["name"].rstrip("/").rsplit("/", 1)[-1]
            for e in self._ls(self._key(*parts))
            if e.get("type") == "file"
        )

    def subdir_names(self) -> list[str]:
        return sorted(
            e["name"].rstrip("/").rsplit("/", 1)[-1]
            for e in self._ls(self.base)
            if e.get("type") == "directory"
        )

    # ─── mutation ────────────────────────────────────────────────────────────────

    def remove(self, *parts: str) -> None:
        key = self._key(*parts)
        try:
            self.fs.rm_file(key)
        except (FileNotFoundError, AttributeError):
            try:
                self.fs.rm(key)
            except FileNotFoundError:
                pass

    def rmtree(self, *parts: str) -> None:
        key = self._key(*parts)
        try:
            self.fs.rm(key, recursive=True)
        except FileNotFoundError:
            pass

    def read_text(self, *parts: str) -> str | None:
        key = self._key(*parts)
        if not self.fs.exists(key):
            return None
        return self.fs.cat_file(key).decode("utf-8")

    def read_bytes(self, *parts: str) -> bytes:
        return self.fs.cat_file(self._key(*parts))

    def write_bytes(self, data: bytes, *parts: str) -> None:
        self.fs.pipe_file(self._key(*parts), data)  # single-object PUT — atomic

    def put_file(self, local: Path, *parts: str) -> None:
        """Upload one local file — fsspec streams it (multipart for a large object), and a single-object
        PUT is atomic, so no tmp+rename is needed."""
        self.fs.put_file(str(local), self._key(*parts))

    @contextmanager
    def copy_to(self, *parts: str) -> Iterator[str]:
        # A single-object PUT is atomic at the object level → write the final object directly, no tmp.
        yield self._key(*parts).replace("'", "''")

    @contextmanager
    def copy_dir_to(self, *parts: str) -> Iterator[str]:
        key = self._key(*parts)
        try:
            self.fs.rm(key, recursive=True)
        except FileNotFoundError:
            pass
        yield key.replace("'", "''")

    def move_into(self, dest: "Storage", src_name: str, dest_name: str) -> None:
        assert isinstance(dest, ObjectStorage)
        self.fs.mv(self._key(src_name), dest._key(dest_name))

    def put_tree(self, local: Path, *parts: str) -> None:
        key = self._key(*parts)
        try:
            self.fs.rm(key, recursive=True)
        except FileNotFoundError:
            pass
        # `local` is a directory of the Object's payload → its contents land under `key`.
        self.fs.put(str(local), key, recursive=True)

    def fetch(self, dest: Path, *parts: str) -> Path:
        key = self._key(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.fs.isdir(key):
            self.fs.get(key, str(dest), recursive=True)
        else:
            self.fs.get_file(key, str(dest))
        return dest

    # ─── DuckDB credentials ──────────────────────────────────────────────────────

    def credential_generation(self) -> int:
        """A number that changes whenever this store's DuckDB credential does: a Google or Azure access token
        being re-minted (checked here, so a stale one is refreshed). A connection that outlives one ``duckdb_setup``
        (the serving surface's views) keys on it. Always 0 for credentials DuckDB keeps fresh itself."""
        scheme = urlsplit(self.base).scheme.lower()
        if self.params.get("credentials_url"):
            _fetched_for(self.base, self.params)
            return _token_generation
        if scheme in _GCS_SCHEMES and _gcs_uses_google(self.params):
            _google_token(self.params.get("credentials"))
            return _token_generation
        if scheme in _AZURE_SCHEMES and "PROVIDER access_token" in " ".join(
                _azure_secret_body(self.base, {k.lower(): v for k, v in self.params.items()})):
            return _token_generation
        return 0

    def duckdb_setup(self, con) -> None:
        """Load DuckDB's ``httpfs`` (or ``azure``) extension and register a secret so ``COPY``/``read_parquet``
        reach the bucket or container. Mirrors the object-store egress driver. With no explicit key the
        ambient credentials are used (the AWS chain, Google's application default credentials, the Azure
        default chain); the secret-``CREATE`` error is masked so it can never echo a credential value.

        One at a time in a process: a secret belongs to the DuckDB instance, which every cursor of a connection (an
        App's threads) and every connection to one database file (a Duck's Ripples) share, and two creating it at
        once fail with a catalog write-write conflict."""
        with _DUCKDB_SETUP:
            self._duckdb_setup(con)

    def _duckdb_setup(self, con) -> None:
        from .egress import credentials

        scheme = urlsplit(self.base).scheme.lower()
        if scheme in _AZURE_SCHEMES or scheme in _GCS_SCHEMES:
            # Named per bucket or container: a secret's name is unique across types, so one fixed name let a
            # second store on the connection (the Flock's S3 staging prefix) replace the data root's secret.
            import hashlib

            scope = f"{scheme}://{urlsplit(self.base).netloc}"
            name = "duckstring_data_" + hashlib.sha256(scope.encode()).hexdigest()[:12]
            extension, sql = duckdb_secret_sql(self.base, self.params, name=name)
            try:
                load_extension(con, extension)
            except Exception:
                pass
            if sql is None:
                return
            try:
                con.execute(sql)
            except Exception:  # never echo a credential value in the error
                raise RuntimeError(f"failed to configure DuckDB {scheme}:// credentials for the data plane") from None
            return
        try:
            con.execute("INSTALL httpfs")
            con.execute("LOAD httpfs")
        except Exception:
            pass
        duck_type = {"s3": "S3", "s3a": "S3"}.get(scheme)
        if duck_type is None:
            return  # databricks etc. configured via env / fsspec
        bits = [f"TYPE {duck_type}"]
        key = self.params.get("key_id") or self.params.get("key")
        secret = self.params.get("secret")
        # Region: explicit query param, else the ambient AWS region from the environment. DuckDB needs it
        # to address the bucket — without it an S3 read fails with "in region ''".
        region = self.params.get("region") or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        try:
            if self.params.get("credentials_url"):
                fetched = _fetched_s3_credentials(self.params)
                bits += [f"KEY_ID '{fetched['key_id']}'", f"SECRET '{fetched['secret']}'"]
                if fetched.get("session_token"):
                    bits.append(f"SESSION_TOKEN '{fetched['session_token']}'")
            elif key and secret:
                bits.append(f"KEY_ID '{credentials.resolve(key)}'")
                bits.append(f"SECRET '{credentials.resolve(secret)}'")
            else:
                bits.append("PROVIDER credential_chain")
            if region:
                bits.append(f"REGION '{credentials.resolve(region)}'")
            endpoint = _s3_endpoint(self.params) if duck_type == "S3" else None
            if endpoint:
                host, ssl = _split_endpoint(endpoint)
                # Path-style addressing: an S3-compatible server is rarely reachable as
                # bucket.host, and virtual-host style silently resolves nowhere.
                bits += [f"ENDPOINT '{host}'", f"USE_SSL {str(ssl).lower()}", "URL_STYLE 'path'"]
            con.execute(f"CREATE OR REPLACE SECRET duckstring_data ({', '.join(bits)})")
        except Exception:  # never echo a credential value in the error
            raise RuntimeError(f"failed to configure DuckDB {duck_type} credentials for the data plane") from None


# fsspec protocol / option-name remaps for the schemes we accept.
class VolumeStorage(ObjectStorage):
    """A Unity Catalog Volume directory reached through the Files API, on a machine that doesn't mount
    ``/Volumes`` (:func:`volume_api`). The filesystem operations are :class:`ObjectStorage`'s over
    :class:`duckstring.volumes.VolumeFileSystem`; DuckDB can't address it, so a caller that would hand DuckDB a
    path gets an error naming the problem rather than a failed read."""

    duckdb_readable = False

    def __init__(self, base: str, params: dict[str, str] | None = None, fs=None) -> None:
        super().__init__("/" + base.strip("/"), params)
        self._fs = fs

    @property
    def fs(self):
        if self._fs is None:
            try:
                from .volumes import VolumeFileSystem
            except ImportError as exc:
                raise ImportError("a Volume reached through the Files API needs the databricks extra: "
                                  "duckstring install databricks") from exc
            self._fs = VolumeFileSystem()
        return self._fs

    def child(self, *parts: str) -> "VolumeStorage":
        return VolumeStorage(self._key(*parts), self.params, fs=self._fs)

    def _unreadable(self):
        return RuntimeError(f"{self.base} is a Volume reached through the Files API (/Volumes isn't mounted "
                            f"here), which DuckDB can't read or write; it is read from a local restore")

    def uri(self, *parts: str) -> str:
        raise self._unreadable()

    def glob(self, pattern: str = "*.parquet", *parts: str) -> str:
        raise self._unreadable()

    @contextmanager
    def copy_to(self, *parts: str) -> Iterator[str]:
        raise self._unreadable()
        yield ""  # pragma: no cover

    @contextmanager
    def copy_dir_to(self, *parts: str) -> Iterator[str]:
        raise self._unreadable()
        yield ""  # pragma: no cover

    def mkdir(self, *parts: str) -> None:
        self.fs.mkdir(self._key(*parts))

    def write_new(self, data: bytes, *parts: str) -> None:
        self.fs.pipe_file(self._key(*parts), data, shadow=False)

    def duckdb_setup(self, con) -> None:
        return None

    def credential_generation(self) -> int:
        return 0


_FSSPEC_PROTOCOL = {"gs": "gcs", "s3a": "s3", "az": "abfs", "abfss": "abfs", "wasb": "abfs", "wasbs": "abfs",
                    "dbfs": "databricks"}
_FSSPEC_OPT = {"key_id": "key", "account_key": "account_key"}
_EXTRA_FOR_PROTOCOL = {"s3": "aws", "abfs": "azure", "gcs": "gcp"}

# The schemes DuckDB's `azure` extension and adlfs both address (DuckDB's `azure://` has no adlfs twin).
_AZURE_SCHEMES = {"az", "abfs", "abfss"}
_GCS_SCHEMES = {"gs", "gcs"}


def _q(value: str) -> str:
    """A single-quoted SQL string literal (doubling embedded quotes)."""
    return "'" + value.replace("'", "''") + "'"


def _resolved(params: dict, key: str, env: str | None = None) -> str | None:
    """``params[key]`` with its ``${env:}``/``${secret:}`` references resolved, else the ``env`` variable."""
    from .egress import credentials

    value = params.get(key)
    if value:
        return credentials.resolve(value)
    return os.environ.get(env) if env else None


# ─── Azure ───────────────────────────────────────────────────────────────────────
#
# adlfs and DuckDB's `azure` extension must pick the SAME credential, so DuckDB's secret follows adlfs's
# precedence and its environment names: a connection string, then an account key, then a SAS token, then a
# service principal (AZURE_STORAGE_CLIENT_*), else the Azure default chain (environment, workload identity,
# managed identity, CLI), which both libraries run on their own.


def azure_account(base: str, params: dict) -> str | None:
    """The storage account: from ``abfss://container@account.dfs.core.windows.net/…``, ``?account_name=``, or
    ``AZURE_STORAGE_ACCOUNT_NAME``. None when only a connection string names it."""
    host = urlsplit(base).netloc
    if "@" in host:
        return host.split("@", 1)[1].split(".", 1)[0]
    return _resolved(params, "account_name", "AZURE_STORAGE_ACCOUNT_NAME")


def _adlfs_options(base: str, params: dict) -> dict:
    """adlfs keyword arguments. Only explicit parameters: adlfs reads the same environment variables itself,
    with the precedence the DuckDB secret copies."""
    opts: dict = {}
    account = azure_account(base, params)
    if account:
        opts["account_name"] = account
    for k in ("connection_string", "account_key", "sas_token", "tenant_id", "client_id", "client_secret"):
        value = _resolved(params, k)
        if value:
            opts[k] = value
    return opts


def _azure_secret_body(base: str, params: dict) -> list[str]:
    account = azure_account(base, params)
    connection = _resolved(params, "connection_string", "AZURE_STORAGE_CONNECTION_STRING")
    key = _resolved(params, "account_key", "AZURE_STORAGE_ACCOUNT_KEY")
    sas = _resolved(params, "sas_token", "AZURE_STORAGE_SAS_TOKEN")
    principal = [_resolved(params, k, f"AZURE_STORAGE_{k.upper()}") for k in ("tenant_id", "client_id", "client_secret")]
    if connection:
        return ["TYPE AZURE", f"CONNECTION_STRING {_q(connection)}"]
    if key and account:
        return ["TYPE AZURE", "CONNECTION_STRING " + _q(
            f"DefaultEndpointsProtocol=https;AccountName={account};AccountKey={key};EndpointSuffix=core.windows.net")]
    if sas and account:
        # DuckDB refuses a SAS connection string without ``AccountName`` ("invalid connection string", measured
        # 2026-11-09 against ADLS), so a SAS data root never authenticated.
        return ["TYPE AZURE", "CONNECTION_STRING " + _q(
            f"AccountName={account};SharedAccessSignature={sas.lstrip('?')}")]
    bits = ["TYPE AZURE"]
    token = None if all(principal) else _azure_token()
    if all(principal):
        tenant, client, client_secret = principal
        bits += ["PROVIDER service_principal", f"TENANT_ID {_q(tenant)}", f"CLIENT_ID {_q(client)}",
                 f"CLIENT_SECRET {_q(client_secret)}"]
    elif token:
        bits += ["PROVIDER access_token", f"ACCESS_TOKEN {_q(token)}"]
    else:
        bits.append("PROVIDER credential_chain")
    if account:
        bits.append(f"ACCOUNT_NAME {_q(account)}")
    return bits


_AZURE_STORAGE_SCOPE = "https://storage.azure.com/.default"
_azure_lock = threading.Lock()
_azure_state: dict[str, object] = {}


def _azure_token() -> str | None:
    """A storage access token from Azure's default chain, minted in Python (the chain adlfs uses), for DuckDB's
    ``access_token`` provider. DuckDB's own ``credential_chain`` can't use a Container Apps managed identity
    (measured 2026-11-07 in a job execution: Python got a token, every DuckDB chain and its ``managed_identity``
    provider failed), so a remote Duck on Azure could never read its Sources. Cached and re-minted with under
    ``_TOKEN_MIN_LIFE_S`` left, as for Google (DuckDB never refreshes it). None when no credential is found, so
    the caller falls back to DuckDB's chain."""
    global _token_generation
    try:
        from azure.identity import DefaultAzureCredential
    except ImportError:
        return None
    with _azure_lock:
        token = _azure_state.get("token")
        if token is not None and token.expires_on - time.time() >= _TOKEN_MIN_LIFE_S:
            return token.token
        try:
            credential = _azure_state.get("credential") or DefaultAzureCredential()
            token = credential.get_token(_AZURE_STORAGE_SCOPE)
        except Exception:
            log.warning("no Azure credential for DuckDB; falling back to its own credential chain", exc_info=True)
            return None
        _azure_state.update(credential=credential, token=token)
        _token_generation += 1
        return token.token


# ─── Google Cloud Storage ────────────────────────────────────────────────────────
#
# Google credentials on both halves: gcsfs takes them as `token=`, and DuckDB gets an OAuth access token minted
# from the same credentials as a GCS `BEARER_TOKEN` secret (DuckDB's GCS `credential_chain` is the AWS chain
# looking for HMAC keys, so it can't be used). HMAC `key_id`/`secret` still serve the DuckDB half alone.

_GCS_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
# DuckDB never refreshes a bearer secret, so a token is re-minted while this much of its life is left: every
# statement started after a `duckdb_setup` has at least this long to finish.
_TOKEN_MIN_LIFE_S = 40 * 60
_google_lock = threading.Lock()
_google_creds: dict[str, object] = {}
_token_generation = 0


# Credentials fetched from a URL (`credentials_url=`, with `credentials_token=` a reference to its bearer token):
# short-lived ones someone else mints, such as Duckstring Cloud's, scoped to a Share's prefix (plans/shares.md). The
# endpoint answers a POST with the scheme's shape (_FETCHED_SHAPE) plus `expires_at?`; they are fetched again with
# _FETCHED_MIN_LIFE_S of their life left, or every _FETCHED_DEFAULT_LIFE_S without an expiry. One response may
# serve several stores (the cache is keyed by URL and token), which is what lets a server-side copy run between a
# Share's store and a replica with credentials scoped to just those two.
_FETCHED_MIN_LIFE_S = 10 * 60
_FETCHED_DEFAULT_LIFE_S = 15 * 60
_fetched_lock = threading.Lock()
_fetched: dict[tuple[str, str], tuple[dict, float]] = {}


# What each kind of store needs from the endpoint: S3 keys, a Google OAuth access token, an Azure SAS.
_FETCHED_SHAPE = {"s3": ("key_id", "secret"), "gs": ("token",), "az": ("sas",)}


def _fetched_kind(base: str) -> str:
    scheme = urlsplit(base).scheme.lower()
    if scheme in _GCS_SCHEMES:
        return "gs"
    if scheme in _AZURE_SCHEMES:
        return "az"
    return "s3"


def _fetched_for(base: str, params: dict) -> dict:
    """The credentials ``params["credentials_url"]`` hands out for the store at ``base``."""
    return _fetched_credentials(params, _FETCHED_SHAPE[_fetched_kind(base)])


def _fetched_s3_credentials(params: dict) -> dict:
    return _fetched_credentials(params, _FETCHED_SHAPE["s3"])


def _fetched_credentials(params: dict, need: tuple[str, ...]) -> dict:
    """The credentials ``params["credentials_url"]`` hands out (the response, which must carry ``need``), cached
    until little of their life is left. Errors name the URL's host, never the token or a key."""
    global _token_generation
    import httpx

    from .egress import credentials

    url = credentials.resolve(params["credentials_url"]).strip()
    token = credentials.resolve(params["credentials_token"]) if params.get("credentials_token") else ""
    key = (url, token)
    with _fetched_lock:
        held = _fetched.get(key)
        if held and held[1] - time.time() > _FETCHED_MIN_LIFE_S and all(held[0].get(k) for k in need):
            return held[0]
        host = urlsplit(url).netloc or url
        try:
            res = httpx.post(url, headers={"Authorization": f"Bearer {token}"} if token else {}, timeout=30.0)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"couldn't fetch storage credentials from {host}: {type(exc).__name__}") from None
        if res.status_code >= 400:
            detail = ""
            try:
                detail = str(res.json().get("detail") or res.json().get("error") or "")[:200]
            except ValueError:
                pass
            raise RuntimeError(f"{host} refused storage credentials: HTTP {res.status_code}"
                               + (f" ({detail})" if detail else ""))
        try:
            body = res.json()
            fetched = {k: str(v) for k, v in body.items() if k != "expires_at" and v is not None}
        except (ValueError, TypeError, AttributeError):
            body, fetched = {}, {}
        if not all(fetched.get(k) for k in need):
            raise RuntimeError(f"{host} answered without storage credentials ({' and '.join(need)})")
        until = time.time() + _FETCHED_DEFAULT_LIFE_S
        if body.get("expires_at"):
            from datetime import datetime

            try:
                until = datetime.fromisoformat(str(body["expires_at"]).replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        _fetched[key] = (fetched, until)
        _token_generation += 1
        return fetched


def _gcs_uses_google(params: dict) -> bool:
    """Whether the DuckDB half authenticates with Google credentials (no HMAC keys, not anonymous)."""
    hmac = (params.get("key_id") or params.get("key")) and params.get("secret")
    return not hmac and (params.get("credentials") or "").strip() != "anon"


def _service_account_info(spec: str) -> dict:
    """A service-account key from ``credentials=``: the JSON itself (as a ``${secret:}`` holds it) or a file path."""
    import json

    from .egress import credentials

    text = credentials.resolve(spec).strip()
    try:
        if text.startswith("{"):
            return json.loads(text)
        with open(os.path.expanduser(text), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        raise ValueError("credentials= must be a Google service-account key: its JSON, or the path to it") from None


def _google_token(spec: str | None) -> str:
    """A Google access token for ``spec`` (a service-account key, or None for application default credentials),
    cached and re-minted when less than ``_TOKEN_MIN_LIFE_S`` of its life is left."""
    global _token_generation
    from datetime import datetime, timezone

    from .egress import credentials

    try:
        import google.auth
        from google.auth.transport.requests import Request
    except ImportError:
        raise ImportError("gs:// storage needs the gcp extra: duckstring install gcp") from None
    key = credentials.resolve(spec) if spec else ""  # a rotated ${secret:} key gets fresh credentials
    with _google_lock:
        creds = _google_creds.get(key)
        if creds is None:
            if key:
                from google.oauth2 import service_account

                creds = service_account.Credentials.from_service_account_info(
                    _service_account_info(key), scopes=[_GCS_SCOPE])
            else:
                creds, _project = google.auth.default(scopes=[_GCS_SCOPE])
            _google_creds[key] = creds
        expiry = getattr(creds, "expiry", None)  # naive UTC in google-auth
        left = (expiry.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds() if expiry else 0
        if not getattr(creds, "token", None) or left < _TOKEN_MIN_LIFE_S:
            creds.refresh(Request())
            _token_generation += 1
        return creds.token


def _gcsfs_options(params: dict) -> dict:
    """gcsfs keyword arguments: the service-account key, ``anon``, or nothing (application default credentials).
    HMAC keys are DuckDB's alone; gcsfs can't use them."""
    opts: dict = {}
    spec = params.get("credentials")
    if spec and spec.strip() == "anon":
        opts["token"] = "anon"
    elif spec:
        opts["token"] = _service_account_info(spec)
    endpoint = _resolved(params, "endpoint")
    if endpoint:
        opts["endpoint_url"] = endpoint if "://" in endpoint else f"https://{endpoint}"
    return opts


def _gcs_secret_body(params: dict) -> list[str] | None:
    bits = ["TYPE GCS"]
    key, secret = _resolved(params, "key_id") or _resolved(params, "key"), _resolved(params, "secret")
    if params.get("credentials_url"):
        bits.append(f"BEARER_TOKEN {_q(_fetched_credentials(params, _FETCHED_SHAPE['gs'])['token'])}")
    elif key and secret:
        bits += [f"KEY_ID {_q(key)}", f"SECRET {_q(secret)}"]
    elif _gcs_uses_google(params):
        bits.append(f"BEARER_TOKEN {_q(_google_token(params.get('credentials')))}")
    else:
        return None  # anonymous: no secret, DuckDB sends unauthenticated requests
    endpoint = _resolved(params, "endpoint")
    if endpoint:  # an emulator, or a test standing in for Google
        host, ssl = _split_endpoint(endpoint)
        bits += [f"ENDPOINT {_q(host)}", f"USE_SSL {str(ssl).lower()}", "URL_STYLE 'path'"]
    return bits


def warm_imports(*locations: str | None) -> None:
    """Import, on the calling thread, what object-store I/O for these locations imports later: asyncio, the
    location's fsspec filesystem (adlfs, s3fs, gcsfs, which import their async stacks), and Azure's credential
    library. Call it before starting threads. Two threads importing these at once can leave a package
    half-imported for good: a remote Duck on Azure (2026-11-07) failed every persist with ``NameError: name
    'base_events' is not defined`` (asyncio's package import failed while another thread finished
    ``asyncio.base_events``, which then never attaches to the re-imported package), so its Sinks waited forever."""
    import asyncio  # noqa: F401

    for location in locations:
        if location and volume_api(location):
            try:
                from . import volumes  # noqa: F401  (fsspec and the Files API client)
            except ImportError:
                pass  # the databricks extra is missing: the first use says so
            continue
        if not location or not is_object_uri(location):
            continue
        scheme = urlsplit(location).scheme.lower()
        try:
            import fsspec

            fsspec.get_filesystem_class(_FSSPEC_PROTOCOL.get(scheme, scheme))
            if scheme in _AZURE_SCHEMES:
                import azure.identity  # noqa: F401
                import azure.identity.aio  # noqa: F401
        except ImportError:
            pass  # a missing extra fails later, with its install hint


def load_extension(con, extension: str) -> None:
    """Install and load the extension a DuckDB secret from :func:`duckdb_secret_sql` needs. On Linux the azure
    extension uses curl: its default transport looks for CA certificates where Debian's image doesn't keep them
    ("Problem with the SSL CA cert", measured 2026-11-07 in a Container Apps job on the python:3.13-slim image;
    the curl transport read the same file)."""
    con.execute(f"INSTALL {extension}")
    con.execute(f"LOAD {extension}")
    if extension == "azure" and sys.platform.startswith("linux"):
        con.execute("SET GLOBAL azure_transport_option_type = 'curl'")  # session scope missed the serving cursors


def duckdb_secret_sql(uri: str, params: dict, *, name: str) -> tuple[str, str | None]:
    """``(extension, CREATE SECRET statement or None)`` for an Azure or GCS location: what DuckDB needs to read
    and write it, from the URI's parameters (``${env:}``/``${secret:}`` resolved) and the environment. The
    secret is scoped to the bucket or container, so a data root and a Spout in different accounts each keep
    their own. The statement carries resolved credentials: callers mask its errors."""
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    params = {k.lower(): v for k, v in params.items()}
    if scheme in _AZURE_SCHEMES and params.get("credentials_url"):
        sas = _fetched_for(uri, params)["sas"].lstrip("?")
        extension, body = "azure", ["TYPE AZURE", "CONNECTION_STRING " + _q(
            f"AccountName={azure_account(uri, params)};SharedAccessSignature={sas}")]
    elif scheme in _AZURE_SCHEMES:
        extension, body = "azure", _azure_secret_body(uri, params)
    elif scheme in _GCS_SCHEMES:
        extension, body = "httpfs", _gcs_secret_body(params)
    else:
        raise ValueError(f"no shared DuckDB secret for {scheme}://")
    if body is None:
        return extension, None
    scopes = [f"{scheme}://{parts.netloc}"]
    if scheme in _AZURE_SCHEMES and "@" in parts.netloc:
        # DuckDB's azure extension names the files a glob expands to `abfss://account.dfs.core.windows.net/
        # container/…`, so a scope in the `container@account` form alone left every glob read unauthenticated.
        container, host = parts.netloc.split("@", 1)
        scopes.append(f"{scheme}://{host}/{container}")
    scope = _q(scopes[0]) if len(scopes) == 1 else "[" + ", ".join(_q(s) for s in scopes) + "]"
    return extension, f"CREATE OR REPLACE SECRET {name} ({', '.join(body)}, SCOPE {scope})"


def credential_generation(location: str | None) -> int:
    """:meth:`ObjectStorage.credential_generation` for a data root (0 for a local one or None)."""
    if not location or not is_object_uri(location):
        return 0
    store = get_storage(location)
    return store.credential_generation() if isinstance(store, ObjectStorage) else 0


# ─── cross-store tree copy (data-plane migration) ────────────────────────────────

def same_filesystem(a: "Storage", b: "Storage") -> bool:
    """Whether one store's filesystem can copy between ``a`` and ``b`` itself: both object stores of one scheme
    with the same credentials (the same fsspec filesystem, or the same options, ``credentials_url`` included)."""
    if not (isinstance(a, ObjectStorage) and isinstance(b, ObjectStorage)):
        return False
    if isinstance(a, VolumeStorage) or isinstance(b, VolumeStorage):
        return a.fs is b.fs
    return a.fs is b.fs or (urlsplit(a.base).scheme.lower() == urlsplit(b.base).scheme.lower()
                            and a.params == b.params)


def copy_object(src: "Storage", dst: "Storage", *parts: str) -> None:
    """Copy one file ``src/parts`` → ``dst/parts``. **Server-side** when one filesystem reaches both
    (:func:`same_filesystem`: an S3 ``CopyObject``, a GCS rewrite, an Azure copy; no bytes through this process,
    and across regions too); from a local file by upload; read then written otherwise (cross-provider)."""
    if same_filesystem(src, dst):
        dst.fs.copy(src._key(*parts), dst._key(*parts))
    elif src.is_local:
        dst.put_file(src._abs(*parts), *parts)
    else:
        dst.write_bytes(src.read_bytes(*parts), *parts)


def _copy_file(src: "Storage", dst: "Storage", name: str) -> None:
    """Copy one file src/name → dst/name (:func:`copy_object`)."""
    copy_object(src, dst, name)


def tree_size(src: "Storage") -> "tuple[int, int]":
    """``(file_count, byte_count)`` under ``src`` (recursive) — a metadata-only pass to seed a migration
    progress total. Missing/empty → ``(0, 0)``."""
    if not src.exists() or not src.is_dir():
        return (0, 0)
    files, nbytes = 0, 0
    for name in src.names():
        files += 1
        nbytes += src.size(name)
    for sub in src.subdir_names():
        f, b = tree_size(src.child(sub))
        files += f
        nbytes += b
    return (files, nbytes)


def copy_tree(src: "Storage", dst: "Storage", *, on_file=None) -> int:
    """Recursively copy every file under ``src`` into ``dst``, returning the file count. ``on_file(nbytes)``
    is called after each file (for progress). Uses :func:`_copy_file`, so it is server-side for same-provider object
    stores. A missing/empty source is a no-op."""
    if not src.exists() or not src.is_dir():
        return 0
    count = 0
    for name in src.names():
        nbytes = src.size(name) if on_file else 0
        _copy_file(src, dst, name)
        count += 1
        if on_file:
            on_file(nbytes)
    for sub in src.subdir_names():
        count += copy_tree(src.child(sub), dst.child(sub), on_file=on_file)
    return count
