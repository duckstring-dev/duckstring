"""Read-only data access for Outlets, served from each Pond's **exported** Parquet snapshot
(``ponds/{pond}/data/{table}.parquet``) — the published, consistent output of a successful run — via
an in-memory DuckDB connection. It never opens the live ``registry.duckdb`` a Duck is writing to, so a
data query never contends with (or blocks) a running Pond."""

from __future__ import annotations

import io
import tempfile
import threading
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import duckdb
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from ...trickle_io import first_row
from .. import auth
from ..db import locked

router = APIRouter()


def _require_serviceable(request: Request, pond: str, major: int, table: Optional[str], full: bool) -> None:
    """Governance for the per-pond browse: a non-full caller may only touch **serviceable** tables (their
    base exposed). A Trickle companion (``X__changelog``/``__band``/``__droplog``/``__base``) resolves to
    its base table. Full callers see everything. Raises 403 otherwise."""
    if full or not table:
        return
    from ...keys import pond_key
    from ...trickle_io import base_table_name

    driver = getattr(request.app.state, "driver", None)
    if driver is None:
        return  # no engine (exported data outlives a deployment) — nothing to gate against
    try:
        serviceable = driver.serviceable(pond_key(pond, major))
    except Exception:
        serviceable = set()
    if base_table_name(table) not in serviceable:
        raise HTTPException(status_code=403, detail=f"table {table!r} is not serviceable")


def _resolve_major(request: Request, pond_name: str, major: Optional[int], version: Optional[str]) -> int:
    """The major line whose exported data to read: explicit ``major``, the ``version``'s major, or
    the highest deployed major of the Pond (falling back to the highest ``m*`` dir on disk — exported
    data outlives a deployment). Data is per major line, not per version."""
    if major is not None:
        return major
    if version is not None:
        return int(version.split(".")[0])
    db = request.app.state.db
    with locked(db):
        row = first_row(db.execute(
            "SELECT MAX(p.major) FROM pond p JOIN pond_name pn ON pn.id = p.pond_name_id WHERE pn.name = ?",
            (pond_name,),
        ))
    if row is not None and row[0] is not None:
        return row[0]
    on_disk = sorted(
        int(d.name[1:])
        for d in (Path(request.app.state.root) / "ponds" / pond_name).glob("m*")
        if d.is_dir() and d.name[1:].isdigit()
    )
    if on_disk:
        return on_disk[-1]
    raise HTTPException(status_code=404, detail=f"Pond '{pond_name}' not found")


def _data_dir(request: Request, pond_name: str, major: int):
    # Local-first read (plans/persist.md): a line publishing on this Pool is read from the local layout
    # (fast, and fresher than the async persist); only a remote-published line reads the data root.
    from ..registry import resolve_data_dir

    data_root = getattr(request.app.state, "data_root", None)
    # expected_f = what the engine says this line published, so a stale local publish (a line that MOVED
    # to a remote Pool) can't answer a query with old data.
    driver = getattr(request.app.state, "driver", None)
    expected_f = driver.published_f(pond_name, major) if driver is not None else None
    return resolve_data_dir(Path(request.app.state.root), pond_name, major, data_root, expected_f=expected_f)


def _tune_read_con(con) -> None:
    """Configure an in-memory read connection so a large reconstruction (a big merge main over S3) **spills
    to disk instead of OOM-crashing** the worker into an opaque 500, and so repeated S3 reads don't re-fetch
    Parquet metadata. In-memory DuckDB has no ``temp_directory`` by default, so it *cannot* spill — one
    unbounded window/aggregate over a multi-GB changelog would abort the process; pointing it at a temp dir
    (with a bounded memory limit) turns that into a slow-but-correct query. ``enable_object_cache`` keeps
    Parquet footers warm across the many small scans a reconstruction issues."""
    try:
        con.execute(f"SET temp_directory='{tempfile.gettempdir()}'")
        con.execute("SET enable_object_cache=true")
    except Exception:
        pass  # tuning is best-effort — never fail a read because a PRAGMA was rejected


def _queryable(dp, data_dir) -> list[str]:
    """The tables a query can name: the published ones, and the Run reports (read by name, never listed)."""
    from ...reports import REPORTS_TABLE
    from ...trickle.io import load_sidecar, sidecar_tables

    tables = dp.list_tables(data_dir)
    if REPORTS_TABLE in sidecar_tables(load_sidecar(data_dir)):
        tables.append(REPORTS_TABLE)
    return tables


def _open_pond(request: Request, pond_name: str, major: int):
    """An in-memory DuckDB connection with the Pond's exported tables registered as views — under a
    schema named after the Pond, and in ``main`` — so queries can name them ``"pond"."table"`` or
    bare. Reads the Parquet snapshot, not the live registry, so there is no cross-process lock."""
    import duckdb

    from ...dataplane import get_data_plane

    dp = get_data_plane()
    data_dir = _data_dir(request, pond_name, major)
    con = duckdb.connect()  # in-memory: no file, no lock, no contention
    con.execute("SET TimeZone='UTC'")  # Trickle freshness is UTC; read/compare/render consistently
    _tune_read_con(con)  # spill instead of OOM (a big merge reconstruction) + cache Parquet footers over S3
    data_dir.duckdb_setup(con)  # object store → httpfs + credentials (no-op for local)
    con.execute(f'CREATE SCHEMA IF NOT EXISTS "{pond_name}"')
    for table in _queryable(dp, data_dir):
        select = dp.read_select(data_dir, table)
        con.execute(f'CREATE VIEW "{pond_name}"."{table}" AS {select}')
        con.execute(f'CREATE OR REPLACE VIEW "{table}" AS {select}')
    return con


@router.get("/ponds/{name}/versions/{version}", dependencies=[auth.read])
def get_pond_version(name: str, version: str, request: Request):
    db = request.app.state.db
    with locked(db):
        row = first_row(db.execute(
            """SELECT pv.id FROM pond_version pv
               JOIN pond_name pn ON pn.id = pv.pond_name_id
               WHERE pn.name = ? AND pv.version = ?""",
            (name, version),
        ))
        # "active" = this version is the one the pond pointer currently selects.
        selected = row and first_row(db.execute("SELECT 1 FROM pond WHERE pond_version_id = ?", (row[0],)))
    if row is None:
        raise HTTPException(status_code=404, detail=f"No version {version} of pond '{name}'")
    return {"name": name, "version": version, "is_active": bool(selected)}


class QueryRequest(BaseModel):
    pond: Optional[str] = None  # required, except with a Tap's key (which implies the Pond)
    major: Optional[int] = None
    version: Optional[str] = None
    ripple: Optional[str] = None
    sql: Optional[str] = None
    format: Optional[str] = None
    at: Optional[str] = None  # read every table as it stood at this freshness (ISO 8601)
    since: Optional[str] = None  # with at: the result's change from since to at, weighted in _duckstring_d
    limit: Optional[int] = None  # a table shown (ripple, no sql): its first rows, 10 by default, 0 for every row


def _preview(source: str, limit: Optional[int]) -> str:
    """The query showing a table: its first ``limit`` rows (10 when not given; 0 for all of them). Before, every
    table shown was cut at 10 rows, a file written from one too, which the CLI's ``--limit`` help says is written
    in full."""
    n = 10 if limit is None else max(int(limit), 0)
    return f"SELECT * FROM {source}" + (f" LIMIT {n}" if n else "")


@router.get("/ponds/{outlet}/ripples/{ripple_name}", dependencies=[auth.read])
def get_ripple(
    outlet: str, ripple_name: str, request: Request,
    major: Optional[int] = None, version: Optional[str] = None,
):
    # Serve the published file directly — no DuckDB needed. A wholesale table is one file; an append-only
    # Trickle table is a directory of per-run parts, zipped under "{ripple_name}/".
    from ...dataplane import get_data_plane

    m = _resolve_major(request, outlet, major, version)
    data_dir = _data_dir(request, outlet, m)
    entries = get_data_plane().files_for(data_dir, ripple_name)
    if not entries:
        raise HTTPException(status_code=404, detail=f"No data for {outlet}.{ripple_name} (major {m})")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for storage_parts, arcname in entries:
            zf.writestr(arcname, data_dir.read_bytes(*storage_parts))
    return Response(content=buf.getvalue(), media_type="application/zip")


# ─── Trickle-aware browsing helpers ──────────────────────────────────────────

_F = "_duckstring_f"  # Trickle freshness stamp
_D = "_duckstring_d"  # Z-set weight (+1 present / -1 retraction) on a merge changelog


def _qi(ident: str) -> str:
    """Quote a SQL identifier."""
    return '"' + ident.replace('"', '""') + '"'


def _ts_lit(iso: str) -> str:
    """A validated TIMESTAMPTZ literal from a client-supplied freshness/datetime (guards injection)."""
    from datetime import datetime

    return f"TIMESTAMPTZ '{datetime.fromisoformat(iso).isoformat()}'"


def _sidecar(request: Request, name: str, major: int) -> dict:
    from ...trickle_io import load_sidecar

    return load_sidecar(_data_dir(request, name, major))


def _trickle_base_sql(
    pond: str, table: str, mode: str, pk: list, f_lo, f_hi, *, f_base=None, main_ref=None, clog_ref=None
) -> str:
    """The browse query for a Trickle, windowed to ``[f_lo, f_hi]`` (inclusive, either bound optional):

    - **append** — the history table itself, filtered by ``_duckstring_f``.
    - **merge** — the reconstructed *main* (current state), which already carries each row's last-write
      ``_duckstring_f``, joined to its consolidated changelog only for the **update count** and to surface
      the records the changelog retired. Each row carries ``_duckstring_f``, ``_duckstring_active`` (``+1``
      present / ``-1`` deleted — its last image is shown), and ``_duckstring_updates`` (count of ``+1``
      changelog events). With a window set, only records changed inside it are shown (inner join); with
      none, every current row is (left join).
      The result is emitted **unordered**, and the pager (:func:`query_page`) leaves it that way by default so
      the ``LIMIT/OFFSET`` pushes down to the Parquet scan — a page reads only its own rows (row groups skipped
      by count) and the changelog join touches only those, instead of scanning the whole base. A column sort is
      **opt-in** (the user clicking a header): only then does the pager add an ``ORDER BY`` and pay the
      full-scan Top-N. This matches the append view, which is likewise scan-ordered.

    ``main_ref``/``clog_ref`` override the source identifiers for the main / changelog. The merge main is
    **log-structured** (base + changelog, reconstructed on read) and **expensive to scan** at scale, so this
    query references it **exactly once** (``_active``): the current rows come straight from the reconstructed
    main, while the deleted records and the update counts are derived from the changelog alone. A record is
    *deleted* iff its latest changelog event (by freshness, retractions last) is a retraction ``d < 0``; the
    reconstruct has already dropped exactly those PKs from the main, so surfacing them needs no second pass.

    ``f_base`` is the cold-base watermark: the changelog ``<= f_base`` is already folded into the base, so the
    changelog read is filtered to ``> f_base`` (mirroring the reconstruct). Without this a large, *checkpointed*
    main re-scans its whole **retained** changelog history (still on disk inside the retention window) for the
    update count / delete detection, when only the post-base slice matters — so the counts and delete tombstones
    are *since the last checkpoint*. ``None`` (not-yet-checkpointed) reads the changelog in full (it is the main).
    With a base, a record it holds (no changelog event since, or one whose first event retracts it) counts the
    base image as one write, and a row whose last write falls in the window counts as changed in it: a
    bootstrap is written straight to the base, so its creates are in no changelog.
    """
    from ...trickle_io import changelog_name

    sch = _qi(pond)
    fcol, dcol = _qi(_F), _qi(_D)
    conds = []
    if f_lo:
        conds.append(f"{fcol} >= {_ts_lit(f_lo)}")
    if f_hi:
        conds.append(f"{fcol} <= {_ts_lit(f_hi)}")
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    windowed = bool(conds)  # a *user* freshness window (drives inner vs left join) — f_base is not one
    if mode == "append":
        return f"SELECT * FROM {main_ref or f'{sch}.{_qi(table)}'}{where}"
    main = main_ref or f"{sch}.{_qi(table)}"  # reconstructed merge main — already carries _duckstring_f per row
    clog = clog_ref or f"{sch}.{_qi(changelog_name(table))}"
    # Read only the changelog above the cold base — the rest is retained history already folded into it.
    clw_conds = list(conds)
    if f_base:
        clw_conds.append(f"{fcol} > {_ts_lit(f_base)}")
    clw_where = (" WHERE " + " AND ".join(clw_conds)) if clw_conds else ""
    pkq = [_qi(c) for c in pk]
    part = ", ".join(pkq)
    on_ma = " AND ".join(f"_m.{c} IS NOT DISTINCT FROM _a.{c}" for c in pkq)
    on_da = " AND ".join(f"_dl.{c} IS NOT DISTINCT FROM _a.{c}" for c in pkq)
    # The base image is one write, when the base's write is in the window (a record the base held: no
    # changelog event since, or a first event that retracts it).
    def _at(iso):
        from datetime import datetime

        return datetime.fromisoformat(iso.replace("Z", "+00:00"))

    in_window = bool(f_base) and (not f_lo or _at(f_base) >= _at(f_lo)) and (not f_hi or _at(f_base) <= _at(f_hi))
    held = "(_a._ds_fmin IS NULL OR _a._ds_fneg = _a._ds_fmin)"
    base_write = f"(CASE WHEN {held} THEN 1 ELSE 0 END)" if in_window else "0"
    # Windowed → only records changed in the window: a changelog event in it, or a last write in it.
    last_in = " AND ".join(c.replace(fcol, f"_m.{fcol}") for c in conds)
    window_filter = f" WHERE _a.{pkq[0]} IS NOT NULL OR ({last_in})" if windowed and pkq else ""
    return (
        f"WITH _clw AS (SELECT * FROM {clog}{clw_where}), "
        f"_a AS (SELECT {part}, max({fcol}) AS _ds_fmax, min({fcol}) AS _ds_fmin, "
        f"min({fcol}) FILTER (WHERE {dcol} < 0) AS _ds_fneg, "
        f"sum(CASE WHEN {dcol} > 0 THEN 1 ELSE 0 END) AS _ds_upd FROM _clw GROUP BY {part}), "
        f"_dl AS (SELECT *, row_number() OVER (PARTITION BY {part} "
        f"ORDER BY {fcol} DESC, {dcol} DESC) AS _ds_rn FROM _clw), "
        # The main carries _duckstring_f; the changelog join only supplies the update count now.
        f"_active AS (SELECT _m.*, 1 AS \"_duckstring_active\", "
        f"coalesce(_a._ds_upd, 0) + {base_write} AS \"_duckstring_updates\" "
        f"FROM {main} _m LEFT JOIN _a ON {on_ma}{window_filter}), "
        f"_deleted AS (SELECT _dl.* EXCLUDE ({dcol}, {fcol}, _ds_rn), _a._ds_fmax AS {fcol}, "
        f"-1 AS \"_duckstring_active\", _a._ds_upd + {base_write} AS \"_duckstring_updates\" "
        f"FROM _dl JOIN _a ON {on_da} WHERE _dl._ds_rn = 1 AND _dl.{dcol} < 0) "
        f"SELECT * FROM _active UNION ALL BY NAME SELECT * FROM _deleted"
    )


@router.get("/ponds/{name}/tables", dependencies=[auth.read])
def list_pond_tables(
    name: str, request: Request, major: Optional[int] = None, version: Optional[str] = None,
    principal: auth.Principal = Depends(auth.get_principal),
):
    """The tables this Pond's selected major line has published — the data viewer's table picker. Each
    carries its Trickle ``mode`` (``append``/``merge``, else ``None``) and ``pk`` from the sidecar, so the
    viewer can offer the freshness window + consolidated view. A merge changelog (``X__changelog``) is a
    plain table here (not in the sidecar) — it stays raw-navigable, unchanged.

    Governance: a non-full caller sees only the **serviceable** (exposed) tables — the same surface the
    Catalog and the sandboxed query core allow (companions of hidden tables are excluded)."""
    from ...dataplane import get_data_plane

    m = _resolve_major(request, name, major, version)
    try:
        tables = get_data_plane().list_tables(_data_dir(request, name, m))
    except Exception:
        tables = []
    sidecar = _sidecar(request, name, m)
    out = []
    for t in tables:
        meta = sidecar.get(t) or {}
        mode = meta.get("mode")
        out.append({
            "name": t,
            "trickle": mode if mode in ("append", "merge") else None,
            "pk": list(meta.get("pk") or []),
        })
    if principal.level < auth.Level.FULL:
        from ...keys import pond_key

        driver = getattr(request.app.state, "driver", None)
        serviceable = driver.serviceable(pond_key(name, m)) if driver is not None else set()
        out = [o for o in out if o["name"] in serviceable]
    return {"tables": out}


@router.get("/ponds/{name}/changes", dependencies=[auth.read])
def list_pond_changes(
    name: str, request: Request, major: Optional[int] = None, version: Optional[str] = None,
    after: Optional[str] = None, upto: Optional[str] = None,
):
    """The freshnesses at which the line's published tables changed in ``(after, upto]``, oldest first, as far
    back as it keeps: what an as-of reader (a Puddle) steps through. A Run that changed nothing isn't one."""
    from ...dataplane import change_points

    m = _resolve_major(request, name, major, version)
    points = change_points(_data_dir(request, name, m), after=_point(after, "after"), upto=_point(upto, "upto"))
    return {"changes": [p.isoformat() for p in points]}


@router.get("/ponds/{name}/trace", dependencies=[auth.read])
def trace_row(
    name: str, table: str, request: Request, where: Optional[str] = None,
    major: Optional[int] = None, version: Optional[str] = None,
):
    """**Temporal row provenance** (plans/lineage.md Phase 4): which run produced the selected row(s),
    from which input window. Resolves the newest ``_duckstring_f`` among the rows matching ``where``
    (every Trickle row carries its producing run's freshness; a plain overwrite table resolves to its
    last publish), then answers with that run — its version, timings, and the window ``(previous_f, f]``
    each Source was read over. ``where`` is a SQL predicate over the published table (the same trust
    level as ``/api/query`` — read-gated, over the exported snapshot, never the live registry)."""
    import duckdb

    from ...dataplane import get_data_plane

    m = _resolve_major(request, name, major, version)
    data_dir = _data_dir(request, name, m)
    dp = get_data_plane()
    con = duckdb.connect()
    try:
        con.execute("SET TimeZone='UTC'")
        data_dir.duckdb_setup(con)
        try:
            sel = dp.read_select(data_dir, table)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"table {table!r} is not published") from None
        pred = where or "1=1"
        try:
            cols = con.sql(f"SELECT * FROM ({sel}) LIMIT 0").columns
            if "_duckstring_f" in cols:
                row = first_row(con.execute(
                    f'SELECT max("_duckstring_f"), count(*) FROM ({sel}) WHERE {pred}'
                ))
                row_f, matched = (row[0].isoformat() if row[0] else None), row[1]
            else:  # a plain overwrite table — the whole publish is one run
                matched = first_row(con.execute(f"SELECT count(*) FROM ({sel}) WHERE {pred}"))[0]
                row_f = (_sidecar(request, name, m).get(table) or {}).get("f")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"bad predicate: {exc}") from None
    finally:
        con.close()
    if not matched or row_f is None:
        return {"table": table, "matched": int(matched or 0), "row_f": None, "run": None}
    trace = request.app.state.driver.trace_run(name, m, row_f)
    return {"table": table, "matched": int(matched), "row_f": row_f, **trace}


@router.get("/ponds/{name}/objects", dependencies=[auth.read])
def list_pond_objects(
    name: str, request: Request, major: Optional[int] = None, version: Optional[str] = None,
):
    """The non-tabular Objects this Pond's selected major line has published (name, byte size, last
    freshness, file-vs-directory) — the Data Viewer's Objects list. See ``plans/objects.md``."""
    from ...objects import list_objects

    m = _resolve_major(request, name, major, version)
    try:
        objs = list_objects(_data_dir(request, name, m))
    except Exception:
        objs = {}
    out = [
        {"name": n, "size": e.get("size"), "f": e.get("f"), "is_dir": bool(e.get("is_dir")), "ext": e.get("ext", "")}
        for n, e in sorted(objs.items())
    ]
    return {"objects": out}


@router.get("/ponds/{name}/objects/{obj}", dependencies=[auth.read])
def get_pond_object(
    name: str, obj: str, request: Request, major: Optional[int] = None, version: Optional[str] = None,
):
    """Download one Object — a single file inline, a directory Object zipped."""
    from ...objects import OBJECTS_DIR, list_objects, object_path

    m = _resolve_major(request, name, major, version)
    data_dir = _data_dir(request, name, m)
    entry = list_objects(data_dir).get(obj)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"No object '{obj}' for {name} (major {m})")
    if entry["is_dir"]:
        scratch = Path(tempfile.mkdtemp(prefix="duckstring-obj-dl-"))
        try:
            local = object_path(data_dir, obj, scratch)  # real path (local) or a download (object store)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in sorted(local.rglob("*")):
                    if f.is_file():
                        zf.writestr(str(f.relative_to(local)), f.read_bytes())
            body = buf.getvalue()
        finally:
            import shutil

            shutil.rmtree(scratch, ignore_errors=True)
        return Response(
            content=body, media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{obj}.zip"'},
        )
    data = data_dir.read_bytes(OBJECTS_DIR, obj, f"data{entry['ext']}")
    return Response(
        content=data, media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{obj}{entry["ext"]}"'},
    )


@router.delete("/ponds/{name}/objects/{obj}", dependencies=[auth.full])
def delete_pond_object(
    name: str, obj: str, request: Request, major: Optional[int] = None, version: Optional[str] = None,
):
    """Delete one non-tabular Object from a Pond — its payload + sidecar entry (no registry, no run).
    Gated on the Pond being idle so it can't race a run's commit_objects re-adding the entry (409)."""
    from ...objects import delete_object

    m = _resolve_major(request, name, major, version)
    driver = getattr(request.app.state, "driver", None)
    if driver is not None:
        try:
            key = driver.resolve(name, major, version)
            if driver.is_pond_running(key):
                raise HTTPException(status_code=409, detail="the Pond is running — delete an Object when it is idle")
        except HTTPException:
            raise
        except Exception:
            pass  # not a live engine Pond (exported data outlives a deployment) — allow the delete
    delete_object(_data_dir(request, name, m), obj)
    return {"ok": True}


@router.get("/ponds/{name}/freshness", dependencies=[auth.read_or_tap])
def pond_freshness(
    name: str, request: Request, major: Optional[int] = None, version: Optional[str] = None,
    principal: auth.Principal = Depends(auth.get_principal),
):
    """How fresh a Pond's data is: ``freshness``, the point in time its data reflects; ``changed``, when its
    output last changed; ``refreshing``, whether a refresh is under way; and when each published table and Object
    last changed. A read-level key sees the exposed tables only; a Tap's key may ask about its own Pond only (and
    its tables), so an app can tell how current the data it reads is."""
    from ...objects import list_objects

    driver = request.app.state.driver
    tap = principal.tap
    if tap is not None:
        meta = driver.meta.get(tap.pond) or {}
        if meta.get("name") != name or (major is not None and major != meta.get("major")):
            raise HTTPException(status_code=403, detail=f"this key belongs to a Tap on '{meta.get('name')}'")
        key, m = tap.pond, meta["major"]
    else:
        from .orchestrate import _resolve

        key = _resolve(request, name, major, version)
        m = driver.meta[key]["major"]
    out = {"pond": name, "major": m, **driver.pond_freshness(key)}
    full = principal.level is not None and principal.level >= auth.Level.FULL
    allowed = None if full else (driver.tap_tables(tap) if tap is not None else driver.serviceable(key))
    from ...trickle.io import sidecar_tables

    try:
        tables = {t: e.get("f") for t, e in sidecar_tables(_sidecar(request, name, m)).items()
                  if not t.startswith("_duckstring_")}  # the Run reports aren't a table of the Pond's
    except Exception:
        tables = {}
    out["tables"] = {t: f for t, f in sorted(tables.items()) if allowed is None or t in allowed}
    if tap is None:
        try:
            out["objects"] = {n: e.get("f") for n, e in sorted(list_objects(_data_dir(request, name, m)).items())}
        except Exception:
            out["objects"] = {}
    return out


@router.get("/ponds/{name}/tables/{table}/runs", dependencies=[auth.read])
def table_runs(
    name: str, table: str, request: Request,
    major: Optional[int] = None, version: Optional[str] = None,
    principal: auth.Principal = Depends(auth.get_principal),
):
    """The distinct run freshnesses (newest first, ≤100) of a Trickle table — the window selector's
    options. Read from the append history or, for a merge, its changelog plus the run that wrote its base
    (``f_base``: a bootstrap is written straight to the base). ``floor`` is the coverage watermark below which
    history isn't retained."""
    from ...trickle_io import changelog_name

    m = _resolve_major(request, name, major, version)
    _require_serviceable(request, name, m, table, principal.level >= auth.Level.FULL)
    meta = _sidecar(request, name, m).get(table) or {}
    mode = meta.get("mode")
    if mode not in ("append", "merge"):
        return {"freshness": [], "floor": None}
    src = table if mode == "append" else changelog_name(table)
    con = _open_pond(request, name, m)
    fcol = _qi(_F)
    try:
        rows = con.execute(
            f"SELECT DISTINCT {fcol} AS f FROM {_qi(name)}.{_qi(src)} "
            f"WHERE {fcol} IS NOT NULL ORDER BY f DESC LIMIT 100"
        ).fetchall()
        fr = [r[0].isoformat() if hasattr(r[0], "isoformat") else str(r[0]) for r in rows]
        if mode == "merge" and meta.get("f_base"):
            from datetime import datetime

            fs = {datetime.fromisoformat(x) for x in fr} | {datetime.fromisoformat(meta["f_base"])}
            fr = [x.isoformat() for x in sorted(fs, reverse=True)[:100]]
        return {"freshness": fr, "floor": meta.get("floor")}
    except Exception:
        return {"freshness": [], "floor": meta.get("floor")}
    finally:
        con.close()


@router.get("/ponds/{name}/reports", dependencies=[auth.read])
def pond_reports(
    name: str, request: Request, f: Optional[str] = None, limit: int = 50,
    major: Optional[int] = None, version: Optional[str] = None,
):
    """A Pond's Run reports (``pond.report()``). Without ``f``: its own reports, newest Run first (at most ``limit``,
    up to 1000), as ``{reports: [{f, reports}]}``. With ``f``: that Run's own report and the upstream ones it read,
    as ``{f, reports, upstream: [{pond, f, reports}]}``. A Pond that never reported has none."""
    import json
    from datetime import datetime

    from ...reports import REPORTS_TABLE
    from ...trickle.io import sidecar_tables

    m = _resolve_major(request, name, major, version)
    own = f"{name}@{m}"
    if REPORTS_TABLE not in sidecar_tables(_sidecar(request, name, m)):
        return {"reports": []} if f is None else {"f": f, "reports": None, "upstream": []}
    con = _open_pond(request, name, m)
    try:
        table = f"{_qi(name)}.{_qi(REPORTS_TABLE)}"
        if f is None:
            rows = con.execute(f"SELECT run_f, reports FROM {table} WHERE pond = ? ORDER BY run_f DESC LIMIT ?",
                               [own, max(1, min(limit, 1000))]).fetchall()
            return {"reports": [{"f": rf.isoformat(), "reports": json.loads(r)} for rf, r in rows]}
        at = datetime.fromisoformat(f.replace("Z", "+00:00"))
        mine = con.execute(f"SELECT reports FROM {table} WHERE pond = ? AND run_f = ?", [own, at]).fetchall()
        # The upstream reports a Run read are the ones it carried: stamped with its freshness.
        up = con.execute(f"SELECT pond, run_f, reports FROM {table} WHERE pond <> ? AND {_qi(_F)} = ? "
                         "ORDER BY pond, run_f", [own, at]).fetchall()
        return {"f": f, "reports": json.loads(mine[0][0]) if mine else None,
                "upstream": [{"pond": k, "f": rf.isoformat(), "reports": json.loads(r)} for k, rf, r in up]}
    finally:
        con.close()


# ── cancelling a running query ──────────────────────────────────────────────────────────────────────────────
#
# The data viewer names each count and page request (``query_id``, the same for the count and pages of one query) so
# a person can stop a long one: ``POST /query/cancel`` interrupts the DuckDB connections running it. A cancel that
# arrives before the query starts (the count and the page race it) is remembered, briefly, and refuses it.

_running: dict[str, list] = {}
_cancelled: dict[str, float] = {}
_running_lock = threading.Lock()
_CANCEL_KEEP_S = 60.0
CANCELLED = "Query cancelled"


@contextmanager
def _tracked(query_id: Optional[str], con):
    """Run a query on ``con`` under ``query_id`` (``None``: untracked), so a cancel can interrupt it."""
    import time

    if not query_id:
        yield
        return
    with _running_lock:
        now = time.monotonic()
        for qid in [q for q, at in _cancelled.items() if now - at > _CANCEL_KEEP_S]:
            del _cancelled[qid]
        if query_id in _cancelled:
            raise HTTPException(status_code=400, detail=CANCELLED)
        _running.setdefault(query_id, []).append(con)
    try:
        yield
    except duckdb.InterruptException as exc:
        raise HTTPException(status_code=400, detail=CANCELLED) from exc
    finally:
        with _running_lock:
            cons = _running.get(query_id, [])
            if con in cons:
                cons.remove(con)
            if not cons:
                _running.pop(query_id, None)


class CancelRequest(BaseModel):
    query_id: str


@router.post("/query/cancel", dependencies=[auth.read])
def cancel_query(body: CancelRequest):
    """Stop the data viewer's query ``query_id``: interrupt it where it runs, and refuse it if it hasn't started.
    ``cancelled`` says whether anything was running."""
    import time

    with _running_lock:
        cons = list(_running.get(body.query_id, []))
        _cancelled[body.query_id] = time.monotonic()
    for con in cons:
        try:
            con.interrupt()
        except Exception:  # noqa: BLE001 — it finished as the cancel arrived
            pass
    return {"cancelled": bool(cons)}


class CountRequest(BaseModel):
    pond: str
    major: Optional[int] = None
    version: Optional[str] = None
    table: Optional[str] = None
    sql: Optional[str] = None
    # Trickle browse: build the (windowed, consolidated) base query server-side instead of `sql`/`table`.
    trickle: Optional[str] = None  # 'append' | 'merge'
    pk: Optional[list] = None
    f_lo: Optional[str] = None  # inclusive lower freshness bound (ISO), or None = unbounded
    f_hi: Optional[str] = None  # inclusive upper freshness bound (ISO), or None = unbounded
    query_id: Optional[str] = None  # names the query so it can be cancelled (``/query/cancel``)


def _merge_f_base(request: Request, body, major: int):
    """The cold-base watermark ``f_base`` of a merge Trickle main — the freshness up to which the changelog
    is already folded into the clean base. The browse only needs changelog rows **newer** than this; the
    retained history ``<= f_base`` is redundant (it lives in the base) and re-reading it is what made a large,
    *checkpointed* table's browse scan its whole retained log. ``None`` for non-merge or a not-yet-checkpointed
    main (then the changelog is the whole main and is read in full)."""
    if body.trickle != "merge":
        return None
    return (_sidecar(request, body.pond, major).get(body.table) or {}).get("f_base")


def _log(request: Request, body, major: int):
    """The data viewer's paged view of a Trickle table (:mod:`..browse`): an append table newest Run first (within
    a freshness window when set), a merge table's log when no window is set. ``None`` for the other views."""
    from datetime import datetime

    from ..browse import append_log, merge_log

    if body.trickle == "append":
        at = lambda iso: datetime.fromisoformat(iso.replace("Z", "+00:00")) if iso else None  # noqa: E731
        return append_log(_data_dir(request, body.pond, major), body.table, _sidecar(request, body.pond, major),
                          at(body.f_lo), at(body.f_hi))
    if body.trickle != "merge" or not body.pk or body.f_lo or body.f_hi:
        return None
    return merge_log(_data_dir(request, body.pond, major), body.table, _sidecar(request, body.pond, major), body.pk)


def _base_sql(body, *, f_base=None) -> str:
    """The query a count/page operates on: a Trickle's windowed view (its changelog read clamped to ``> f_base``),
    a custom ``sql``, or a plain ``SELECT *`` of a table."""
    if body.trickle in ("append", "merge"):
        return _trickle_base_sql(
            body.pond, body.table, body.trickle, body.pk or [], body.f_lo, body.f_hi, f_base=f_base
        )
    if body.sql:
        return body.sql
    if body.table:
        return f"SELECT * FROM {_qi(body.pond)}.{_qi(body.table)}"
    return f"SELECT * FROM {_qi(body.pond)}"


@router.post("/query/count", dependencies=[auth.read])
def query_count(body: CountRequest, request: Request,
                principal: auth.Principal = Depends(auth.get_principal)):
    """Total rows of the (default, custom, or Trickle) query — sizes the data viewer's virtual scroll. A
    bare ``COUNT(*)`` over a Parquet table is metadata-fast (no scan).

    A custom ``sql`` runs through the **catchment-wide serving core** (cross-pond joins; sandboxed to the
    serviceable surface unless the caller is full) — the same brain the ``/serve/query`` + wire front doors
    use. A per-pond ``table``/``trickle`` browse stays on the Pond's own exported snapshot (and is
    serviceable-gated for non-full callers).

    A merge table's default view (its log, :mod:`..browse`) is counted without scanning the base: the base's rows
    (metadata) plus the change images above it (a scan of the weight column), so the scrollbar sizes near-instantly
    at hundreds of millions of rows. A *windowed* merge count falls through to the windowed changelog query."""
    full = principal.level >= auth.Level.FULL
    if body.sql:
        from ..serving import serving_count

        try:
            return {"count": serving_count(request.app.state.driver, body.sql, sandboxed=not full,
                                           track=lambda cur: _tracked(body.query_id, cur))}
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    m = _resolve_major(request, body.pond, body.major, body.version)
    _require_serviceable(request, body.pond, m, body.table, full)
    con = _open_pond(request, body.pond, m)
    try:
        with _tracked(body.query_id, con):
            log = _log(request, body, m)
            if log is not None:  # its files' row counts: footers, and a count where a file is filtered
                return {"count": log.count(con)}
            base = _base_sql(body, f_base=_merge_f_base(request, body, m))
            (count,) = first_row(con.execute(f"SELECT COUNT(*) FROM ({base}) AS _ds_count"))
            return {"count": count}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        con.close()


class PageRequest(BaseModel):
    pond: str
    major: Optional[int] = None
    version: Optional[str] = None
    table: Optional[str] = None  # the table to browse (default query) — ignored when `sql` is set
    sql: Optional[str] = None  # a custom query; overrides the default `SELECT * FROM table`
    trickle: Optional[str] = None  # 'append' | 'merge' — server-built windowed/consolidated base query
    pk: Optional[list] = None
    f_lo: Optional[str] = None
    f_hi: Optional[str] = None
    order_by: Optional[str] = None  # opt-in sort column (default = the base order: PK / scan, no sort cost)
    order_desc: bool = False
    limit: int = 200
    offset: int = 0
    query_id: Optional[str] = None  # names the query so it can be cancelled (``/query/cancel``)


def _json_safe(v):
    """Coerce a DuckDB cell to something JSON can carry: primitives pass through, everything else
    (datetimes, Decimals, blobs, lists, structs) is stringified for display in the grid."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


@router.post("/query/page", dependencies=[auth.read])
def query_page(body: PageRequest, request: Request,
               principal: auth.Principal = Depends(auth.get_principal)):
    """A paged read for the data viewer: runs the (default or custom) query as a subquery with
    ``LIMIT/OFFSET`` and returns ordered columns + row arrays + a ``has_more`` flag. Wrapping means a
    user's own ``LIMIT`` still caps the result while the grid pages within it. One row beyond the page
    is fetched to detect ``has_more`` without a separate count.

    A custom ``sql`` runs through the **catchment-wide serving core** (cross-pond joins — schemas are
    ``{pond}`` for the served major, ``{pond}_v{major}`` for a pin; sandboxed to the serviceable surface
    unless full). A per-pond ``table``/``trickle`` browse stays on the Pond's exported snapshot (freshness
    windows, history), serviceable-gated for non-full callers."""
    full = principal.level >= auth.Level.FULL
    limit = max(1, min(body.limit, 5000))
    offset = max(0, body.offset)
    if body.sql:
        from ..serving import serving_page

        try:
            return serving_page(request.app.state.driver, body.sql, sandboxed=not full,
                                limit=limit, offset=offset, order_by=body.order_by, order_desc=body.order_desc,
                                track=lambda cur: _tracked(body.query_id, cur))
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    m = _resolve_major(request, body.pond, body.major, body.version)
    _require_serviceable(request, body.pond, m, body.table, full)
    order = f" ORDER BY {_qi(body.order_by)} {'DESC' if body.order_desc else 'ASC'}" if body.order_by else ""

    def _page(rel):
        cols = [d[0] for d in rel.description] if rel.description else []
        fetched = rel.fetchall()
        return {"columns": cols, "rows": [[_json_safe(c) for c in row] for row in fetched[:limit]],
                "has_more": len(fetched) > limit}

    # The whole read is wrapped: opening the pond (views over the data plane), building the
    # base query, and executing it can all fail — over S3 a listing/credentials/scan error must surface its
    # MESSAGE to the caller (a 400), never a bare, opaque 500. The connection spills to disk (`_tune_read_con`)
    # so a large merge reconstruction is slow, not fatal.
    #
    # A merge table's default view is its log (newest changes, then the base), paged region by region with its
    # page's keys looked up for their status, so it never consolidates the change log. A windowed view of a merge
    # table is the records changed in the window. With no ORDER BY the LIMIT/OFFSET pushes to the Parquet scan
    # (O(page)); an explicit column sort pays the Top-N it needs.
    con = None
    try:
        con = _open_pond(request, body.pond, m)
        with _tracked(body.query_id, con):
            log = _log(request, body, m)
            if log is not None:
                return _page(log.page(con, offset, limit + 1, order_by=body.order_by, desc=body.order_desc))
            base = _base_sql(body, f_base=_merge_f_base(request, body, m))
            return _page(con.execute(f"SELECT * FROM ({base}) AS _ds_page{order} LIMIT {limit + 1} OFFSET {offset}"))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if con is not None:
            con.close()


class HistoryRequest(BaseModel):
    pond: str
    major: Optional[int] = None
    version: Optional[str] = None
    table: str
    pk: dict  # {pk_column: value} identifying the record


@router.post("/query/history", dependencies=[auth.read])
def query_history(body: HistoryRequest, request: Request,
                  principal: auth.Principal = Depends(auth.get_principal)):
    """The changelog history of one record (merge Trickle), **newest freshness first**, one row per run
    it changed in, labelled with a ``_duckstring_event``: ``create`` (a ``+1`` only), ``update`` (a
    ``-1`` of the old image and a ``+1`` of the new in the same run), or ``delete`` (a ``-1`` only). The
    representative image is the surviving ``+1`` (create/update) or the retracted ``-1`` (delete).

    When the oldest recorded run retracts the record (an *update* or a *delete*), its ``-1`` holds the
    **original** image, which the base holds rather than the changelog (a bootstrap is written straight to
    the base), so it's surfaced as a synthetic ``create`` at the ``floor`` freshness, sorted to the bottom.
    A record with no changelog event at all is shown from the base as a ``create`` at its own freshness.
    PK values are bound as parameters (never interpolated)."""
    from ...trickle_io import changelog_name

    m = _resolve_major(request, body.pond, body.major, body.version)
    _require_serviceable(request, body.pond, m, body.table, principal.level >= auth.Level.FULL)
    con = _open_pond(request, body.pond, m)
    clog = f"{_qi(body.pond)}.{_qi(changelog_name(body.table))}"
    fcol, dcol = _qi(_F), _qi(_D)
    floor = (_sidecar(request, body.pond, m).get(body.table) or {}).get("floor")
    floor_lit = _ts_lit(floor) if floor else "NULL"
    conds, params = [], []
    for col, val in body.pk.items():
        conds.append(f"{_qi(col)} IS NOT DISTINCT FROM ?")
        params.append(val)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    # Materialise the record's changelog rows into a temp table first: the collapse below references them
    # several times (GROUP BY + windowed self-join + the original-image lookup), so the changelog is
    # scanned once rather than once per reference.
    analytic = (
        f"WITH _g AS (SELECT {fcol} AS _ds_f, bool_or({dcol} > 0) AS _ds_pos, bool_or({dcol} < 0) AS _ds_neg "
        f"FROM _ds_hist GROUP BY {fcol}), "
        f"_r AS (SELECT *, row_number() OVER (PARTITION BY {fcol} ORDER BY {dcol} DESC) AS _ds_rn FROM _ds_hist), "
        f"_events AS (SELECT _r.* EXCLUDE ({dcol}, _ds_rn), "
        f"CASE WHEN _g._ds_pos AND _g._ds_neg THEN 'update' "
        f"WHEN _g._ds_pos THEN 'create' ELSE 'delete' END AS \"_duckstring_event\" "
        f"FROM _r JOIN _g ON _r.{fcol} = _g._ds_f WHERE _r._ds_rn = 1), "
        # The original image: the retraction at the oldest run, but only when that run is an update
        # (it also has a +1) — re-stamped as a create at the floor freshness.
        f"_orig AS (SELECT _h.* EXCLUDE ({dcol}, {fcol}), {floor_lit} AS {fcol}, 'create' AS \"_duckstring_event\" "
        f"FROM _ds_hist _h WHERE _h.{fcol} = (SELECT min({fcol}) FROM _ds_hist) AND _h.{dcol} < 0 LIMIT 1) "
        f"SELECT * FROM (SELECT * FROM _events UNION ALL BY NAME SELECT * FROM _orig) "
        f"ORDER BY {fcol} DESC NULLS LAST LIMIT 2000"
    )
    try:
        con.execute(f"CREATE OR REPLACE TEMP TABLE _ds_hist AS SELECT * FROM {clog}{where}", params)
        if first_row(con.execute("SELECT count(*) FROM _ds_hist"))[0] == 0:
            # No changelog event: the record, if it exists, is as the base holds it.
            rel = con.execute(
                f"SELECT *, 'create' AS \"_duckstring_event\" FROM {_qi(body.pond)}.{_qi(body.table)}{where} "
                f"LIMIT 1", params)
        else:
            rel = con.execute(analytic)
        cols = [d[0] for d in rel.description] if rel.description else []
        rows = [[_json_safe(c) for c in row] for row in rel.fetchall()]
        return {"columns": cols, "rows": rows}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        con.close()


@router.post("/query", dependencies=[auth.read_or_tap])
async def query(body: QueryRequest, request: Request, principal: auth.Principal = Depends(auth.get_principal)):
    """Run SQL against one Pond's tables (or show a table's first rows). With a Tap's key the query runs on the
    Tap's own sandboxed connection, after the Tap's policy has had its say (plans/taps.md); ``pond`` may then
    be left out, since the key implies it."""
    from starlette.concurrency import run_in_threadpool

    from .tap import tap_gate

    if principal.tap is not None:
        tap = principal.tap
        name = request.app.state.driver.meta.get(tap.pond, {}).get("name")
        if body.pond and body.pond != name:
            raise HTTPException(status_code=403, detail=f"this key belongs to a Tap on '{name}'")
        if body.at or body.since:
            raise HTTPException(status_code=422, detail="a Tap reads the newest data only: at and since need a key")
        tap_gate(request, tap)
        return await run_in_threadpool(_tap_query, request, tap, body)
    if not body.pond:
        raise HTTPException(status_code=422, detail="name the Pond to query")
    return await run_in_threadpool(_pond_query, request, body)


_FORMATS = {"csv": ("text/csv", ".csv"), "json": ("application/json", ".json"),
            "parquet": ("application/octet-stream", ".parquet")}


def _rows(rel) -> list[dict]:
    if rel.description is None:
        return []
    cols = [d[0] for d in rel.description]
    return [dict(zip(cols, row, strict=False)) for row in rel.fetchall()]


def _tap_query(request: Request, tap, body: QueryRequest):
    """A query through a Tap, on its sandboxed connection (no file access, so a file format is written from
    the Arrow result on a separate in-memory connection)."""
    from ..serving import _cache

    sql = body.sql or (_preview(_qi(body.ripple), body.limit) if body.ripple else None)
    if not sql:
        raise HTTPException(status_code=422, detail="give SQL, or a table to show")
    driver = request.app.state.driver
    fmt = (body.format or "").lower()
    try:
        cur = _cache(driver).connection(driver, sandboxed=True, tap=tap).cursor()
        if not fmt:
            return _rows(cur.execute(sql))
        result = cur.execute(sql).to_arrow_table()
        out = duckdb.connect()
        try:
            out.register("_ds_result", result)
            return Response(content=_copy_bytes(out, "SELECT * FROM _ds_result", fmt),
                            media_type=_FORMATS.get(fmt, ("application/octet-stream",))[0])
        finally:
            out.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _copy_bytes(con, sql: str, fmt: str) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=_FORMATS.get(fmt, ("", ".bin"))[1], delete=False) as f:
        tmp_path = f.name
    try:
        con.execute(f"COPY ({sql}) TO '{tmp_path}' (FORMAT {fmt.upper()})")
        return Path(tmp_path).read_bytes()
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def _pond_query(request: Request, body: QueryRequest):
    at, since = _point(body.at, "at"), _point(body.since, "since")
    if since is not None and at is None:
        raise HTTPException(status_code=422, detail="since needs at: the change is from since to at")
    if since is not None and since > at:
        raise HTTPException(status_code=422, detail="since must be at or before at")
    major = _resolve_major(request, body.pond, body.major, body.version)
    sql = body.sql
    if not sql:
        if body.ripple:
            sql = _preview(f'"{body.pond}"."{body.ripple}"', body.limit)
        else:
            sql = _preview(f'"{body.pond}"', body.limit)
    if at is not None:
        return _as_of_query(request, body, major, sql, at, since)
    con = _open_pond(request, body.pond, major)

    fmt = (body.format or "").lower()
    try:
        if fmt:
            return Response(content=_copy_bytes(con, sql, fmt),
                            media_type=_FORMATS.get(fmt, ("application/octet-stream",))[0])
        return _rows(con.execute(sql))
    except Exception as exc:
        if not body.sql and body.ripple and isinstance(exc, duckdb.CatalogException):
            raise HTTPException(status_code=400, detail=_missing_table_hint(con, body.pond, body.ripple)) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        con.close()


def _point(value: Optional[str], name: str):
    """An ISO 8601 freshness from a request (UTC when it names no offset)."""
    if not value:
        return None
    from datetime import datetime, timezone

    try:
        point = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{name} must be an ISO 8601 time, not {value!r}") from None
    return point if point.tzinfo else point.replace(tzinfo=timezone.utc)


def _register_as_of(con, catalog: str, data_dir, pond: str, point, warnings: list[str], refused: dict) -> None:
    """Views over every table of the Pond as it stood at ``point``, in ``catalog``: ``"{pond}"."{table}"`` and bare,
    as :func:`_open_pond` names them. A plain table is read at its newest version at or before ``point``, a Trickle
    at its rows up to it. A Trickle that no longer keeps ``point`` (a merge table's base compacted past it, an
    append table's history trimmed past it) gets no view and goes in ``refused`` with the earliest point it keeps;
    a plain table whose version at ``point`` is gone is read at its newest, with a warning. A table with nothing
    published at ``point`` gets no view."""
    from ...dataplane import earliest_readable, get_data_plane

    dp = get_data_plane()
    con.execute(f'CREATE SCHEMA {catalog}."{pond}"')
    for table in _queryable(dp, data_dir):
        earliest, exact = earliest_readable(data_dir, table)
        if earliest is not None and point < earliest:
            if exact:
                refused[table] = earliest
                continue
            warnings.append(f"'{table}' keeps no version at or before {point.isoformat()}: its newest was read")
        try:
            select = dp.read_select(data_dir, table, as_of=point, pin=point)
        except FileNotFoundError:
            continue
        con.execute(f'CREATE VIEW {catalog}."{pond}"."{table}" AS {select}')
        con.execute(f'CREATE VIEW {catalog}.main."{table}" AS {select}')


def _as_of_query(request: Request, body: QueryRequest, major: int, sql: str, at, since):
    """``sql`` over the Pond's tables as they stood at ``at``. With ``since``, the change in its result from
    ``since`` to ``at`` instead: the rows only ``at`` gives, weighted ``+1`` in ``_duckstring_d``, and those only
    ``since`` gives, ``-1`` (multiplicity counted, so a row twice at ``at`` and once at ``since`` is one ``+1``).
    Each point's tables live in their own in-memory catalog, so the same SQL runs against both."""
    from fastapi.responses import JSONResponse

    data_dir = _data_dir(request, body.pond, major)
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    _tune_read_con(con)
    data_dir.duckdb_setup(con)
    warnings: list[str] = []
    refused: dict = {}
    try:
        points = [("ds_at", at)] + ([("ds_since", since)] if since is not None else [])
        for catalog, point in points:
            con.execute(f"ATTACH ':memory:' AS {catalog}")
            _register_as_of(con, catalog, data_dir, body.pond, point, warnings, refused)
        try:
            if since is None:
                con.execute("USE ds_at")
                result = sql
            else:
                con.execute("USE ds_at")
                con.execute(f"CREATE TEMP TABLE _ds_at AS {sql}")
                con.execute("USE ds_since")
                con.execute(f"CREATE TEMP TABLE _ds_since AS {sql}")
                cols = [d[0] for d in con.execute("SELECT * FROM _ds_at LIMIT 0").description]
                if "_duckstring_d" in cols:
                    raise HTTPException(status_code=422, detail=(
                        "the query returns a _duckstring_d column, which a change from since adds: select the "
                        "table's own columns"))
                result = ("SELECT *, CAST(1 AS BIGINT) AS _duckstring_d FROM "
                          "(SELECT * FROM _ds_at EXCEPT ALL SELECT * FROM _ds_since) "
                          "UNION ALL SELECT *, CAST(-1 AS BIGINT) AS _duckstring_d FROM "
                          "(SELECT * FROM _ds_since EXCEPT ALL SELECT * FROM _ds_at)")
            fmt = (body.format or "").lower()
            headers = {"X-Duckstring-Warning": "; ".join(warnings)} if warnings else None
            if fmt:
                return Response(content=_copy_bytes(con, result, fmt), headers=headers,
                                media_type=_FORMATS.get(fmt, ("application/octet-stream",))[0])
            return JSONResponse(content=_jsonable(_rows(con.execute(result))), headers=headers)
        except HTTPException:
            raise
        except Exception as exc:
            named = [t for t in refused if t in str(exc)]
            if named:
                t = named[0]
                raise HTTPException(status_code=422, detail=(
                    f"'{body.pond}.{t}' holds nothing from before {refused[t].isoformat()} (it was created then, or "
                    f"trimmed since), so it can't be read as of {min(p for _, p in points).isoformat()}")) from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        con.close()


def _jsonable(rows: list[dict]) -> list:
    from fastapi.encoders import jsonable_encoder

    return jsonable_encoder(rows)


def _missing_table_hint(con, pond: str, table: str) -> str:
    """For the default query of a table that isn't there: DuckDB's own message suggests unrelated system
    tables, so say what's actually wrong, which for a new Pond is usually that it hasn't run yet."""
    try:
        tables = [r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = ? ORDER BY 1", [pond],
        ).fetchall()]
    except Exception:
        tables = []
    if not tables:
        return (f"'{pond}' hasn't published any tables yet. Run it first, for example with "
                f"`duckstring refresh now {pond}`.")
    return f"'{pond}' has no table '{table}'. Its tables: {', '.join(tables)}."
