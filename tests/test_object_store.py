"""The object-store data plane, against a REAL S3 server.

Everything about S3 has been proved by hand on a live AWS box, one session at a time — which is how a
missing region default, an unsigned write, and a placement bug all shipped. A local S3-compatible server
(moto) makes the same paths a normal test: publish to a bucket, read back through the data plane, mirror
via the Persist, and query it.

By default it runs against **moto** — pure Python, no Docker, starts in a second. Set ``DUCKSTRING_TEST_S3``
to point the same tests at a stricter server instead (CI uses MinIO); the fixture then skips starting one.

**What this does and does not prove.** It covers the object-store code paths: the endpoint override for
both fsspec and DuckDB, the published layout, sidecars, the parquet round trip, and Duck subprocesses
reaching the bucket. It does NOT prove anything about credentials — moto accepts unsigned requests
(measured, not assumed), so the production bug where a worker wrote UNSIGNED would still have passed
here. MinIO rejects anonymous writes, which is why CI runs against it; against moto, treat a pass as
"the paths work", not "the auth works".
"""

from __future__ import annotations

import os
import socket
import threading
import time

import httpx
import pytest
from trickle.io import first_row

pytestmark = pytest.mark.timeout(120)

if not os.environ.get("DUCKSTRING_TEST_S3"):
    pytest.importorskip("moto.server", reason="needs moto[server] (dev extra) or DUCKSTRING_TEST_S3")
pytest.importorskip("boto3")

_BUCKET = "duckstring-test"
# MinIO in CI is started with these; moto accepts anything.
_KEY = os.environ.get("DUCKSTRING_TEST_S3_KEY", "duckstringtest")
_SECRET = os.environ.get("DUCKSTRING_TEST_S3_SECRET", "duckstringtest")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def s3_server():
    """A real S3 API on localhost: an external one via ``DUCKSTRING_TEST_S3`` (CI points this at MinIO,
    which enforces signing), else an in-process moto."""
    import boto3

    external = os.environ.get("DUCKSTRING_TEST_S3")
    server = None
    if external:
        endpoint = external.rstrip("/")
    else:
        from moto.server import ThreadedMotoServer

        port = _free_port()
        server = ThreadedMotoServer(port=port, verbose=False)
        server.start()
        endpoint = f"http://127.0.0.1:{port}"

    s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                      aws_access_key_id=_KEY, aws_secret_access_key=_SECRET)
    try:
        s3.create_bucket(Bucket=_BUCKET)
    except s3.exceptions.BucketAlreadyOwnedByYou:
        pass
    yield endpoint, s3
    if server is not None:
        server.stop()


@pytest.fixture
def s3_env(s3_server, monkeypatch):
    """Point the whole process (and any Duck it spawns) at the local S3."""
    endpoint, client = s3_server
    monkeypatch.setenv("DUCKSTRING_S3_ENDPOINT", endpoint)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    return endpoint, client


def _keys(client, prefix: str = "") -> list[str]:
    out = client.list_objects_v2(Bucket=_BUCKET, Prefix=prefix)
    return [o["Key"] for o in out.get("Contents", [])]


# ─── the storage layer itself ────────────────────────────────────────────────────


def test_storage_round_trips_through_a_real_s3(s3_env, tmp_path):
    """Write, read, list and delete over the S3 API — the fsspec half of the data plane."""
    from duckstring.storage import get_storage

    endpoint, client = s3_env
    store = get_storage(f"s3://{_BUCKET}/roundtrip")
    store.write_bytes(b"hello", "a.txt")

    assert store.exists("a.txt")
    assert store.read_bytes("a.txt") == b"hello"
    assert "roundtrip/a.txt" in _keys(client, "roundtrip/")
    store.remove("a.txt")
    assert not store.exists("a.txt")


def test_duckdb_reads_parquet_from_a_real_s3(s3_env, tmp_path):
    """The OTHER half: DuckDB's own httpfs path, which needs the endpoint in its secret rather than in
    fsspec's client kwargs. Without it DuckDB addresses bucket.host and silently resolves nowhere."""
    import duckdb

    from duckstring.storage import get_storage

    endpoint, _client = s3_env
    store = get_storage(f"s3://{_BUCKET}/duckread")
    con = duckdb.connect()
    store.duckdb_setup(con)
    con.execute(f"COPY (SELECT 1 AS id, 'x' AS name) TO '{store.uri('t.parquet')}' (FORMAT PARQUET)")
    assert first_row(con.sql(f"SELECT id, name FROM read_parquet('{store.uri('t.parquet')}')")) == (1, "x")


def test_versioned_overwrite_on_a_real_s3(s3_env, tmp_path):
    """Overwrite versions on a bucket (plans/versioned-overwrite.md): each publish is a new object, a
    pinned read selects its version, and retention deletes the superseded one."""
    from datetime import datetime, timedelta, timezone

    import duckdb

    from duckstring.dataplane import ParquetDataPlane
    from duckstring.storage import get_storage
    from duckstring.trickle.io import part_name

    _endpoint, client = s3_env
    store = get_storage(f"s3://{_BUCKET}/versions")
    dp = ParquetDataPlane()
    f1 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    f2 = f1 + timedelta(hours=1)
    for f, value, retain in ((f1, 1, None), (f2, 2, f1)):
        con = duckdb.connect()
        con.execute(f"CREATE TABLE a AS SELECT {value} AS v")
        dp.export(con, store, f=f, retain_from=retain)
        con.close()
    assert sorted(_keys(client, "versions/a__v/")) == [
        f"versions/a__v/{part_name(f1)}", f"versions/a__v/{part_name(f2)}"]

    con = duckdb.connect()
    store.duckdb_setup(con)
    assert con.sql(dp.read_select(store, "a", pin=f1)).fetchall() == [(1,)]
    assert con.sql(dp.read_select(store, "a")).fetchall() == [(2,)]

    from duckstring.dataplane import prune_versions

    prune_versions(store, None)
    assert _keys(client, "versions/a__v/") == [f"versions/a__v/{part_name(f2)}"]


def test_change_detection_on_a_real_s3(s3_env, tmp_path):
    """Change detection with the data plane on a bucket (plans/change-detection.md): an unchanged table is
    held (no new version object, its sidecar ``f`` kept), and a Sink's ``changed`` reads the held table's
    version and a Trickle's part footers over httpfs."""
    from datetime import datetime, timedelta, timezone

    import duckdb

    from duckstring.changes import ChangeLedger
    from duckstring.core import Pond
    from duckstring.dataplane import ParquetDataPlane
    from duckstring.storage import get_storage
    from duckstring.trickle.io import load_sidecar, part_name

    _endpoint, client = s3_env
    data_root = f"s3://{_BUCKET}/changes"
    store = get_storage(data_root).child("src", "m1", "data")
    con = duckdb.connect(str(tmp_path / "src.duckdb"))
    store.duckdb_setup(con)
    ledger = ChangeLedger()
    f1 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    f2 = f1 + timedelta(hours=1)
    for f, events in ((f1, "SELECT 1 AS id"), (f2, "SELECT 2 AS id WHERE false")):
        p = Pond("src", "1.0.0", con, tmp_path, f=f, own_data_dir=store, change_sink=ledger.begin(f, "r"))
        p.write_table("t", con.sql("SELECT 1 AS v"), if_changed=True)
        p.append_table("e", con.sql(events))
        ParquetDataPlane().export(con, store, f=f, held=ledger.held(f))
    assert _keys(client, "changes/src/m1/data/t__v/") == [f"changes/src/m1/data/t__v/{part_name(f1)}"]
    assert load_sidecar(store)["t"]["f"] == f1.isoformat()

    sink = Pond("snk", "1.0.0", duckdb.connect(), tmp_path / "snk", source_majors={"src": 1}, f=f2,
                previous_f=f1, data_root=data_root, read_positions={"src": f2.isoformat()})
    assert not sink.changed("src.t") and not sink.changed("src.e")
    first = Pond("snk", "1.0.0", duckdb.connect(), tmp_path / "snk", source_majors={"src": 1}, f=f1,
                 previous_f=f1 - timedelta(hours=1), data_root=data_root, read_positions={"src": f1.isoformat()})
    assert first.changed("src.t") and first.changed("src.e")


def test_warm_bands_are_read_from_a_real_s3(s3_env, monkeypatch):
    """A merge table's warm bands, published to a bucket, are read there by a fresh registry through a view
    over the band objects, never copied in (plans/s3-resident-state.md)."""
    from datetime import datetime, timedelta, timezone

    import duckdb

    from duckstring import trickle_io as T
    from duckstring.dataplane import ParquetDataPlane, hydrate_registry
    from duckstring.storage import get_storage

    monkeypatch.setenv("DUCKSTRING_COMPACT_THRESHOLD", str(1 << 40))
    _endpoint, client = s3_env
    store = get_storage(f"s3://{_BUCKET}/warm")
    f0 = datetime(2026, 6, 1, tzinfo=timezone.utc)
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    runs = ((1, "(1, 'a'), (2, 'b')"), (2, "(1, 'A'), (2, 'b'), (3, 'c')"), (3, "(1, 'A'), (2, 'b'), (3, 'c'), (4, 'd')"))
    for h, rows in runs:
        T.merge_table(con, "m", con.sql(f"SELECT * FROM (VALUES {rows}) t(id, v)"), f0 + timedelta(hours=h), ("id",))
        ParquetDataPlane().export(con, store, f=f0 + timedelta(hours=h))
    T.fold_warm(con, "m", f0 + timedelta(hours=2))  # the first run is the base; fold the second's changes
    ParquetDataPlane().export(con, store, f=f0 + timedelta(hours=3))
    assert [k for k in _keys(client, "warm/m__band/") if k.endswith(".parquet")]

    fresh = duckdb.connect()
    fresh.execute("SET TimeZone='UTC'")
    hydrate_registry(fresh, store)
    sql = first_row(fresh.execute("SELECT sql FROM duckdb_views() WHERE view_name = 'm__band'"))[0]
    assert "s3://" in sql
    assert sorted(fresh.sql('SELECT id, v FROM "m"').fetchall()) == [(1, "A"), (2, "b"), (3, "c"), (4, "d")]


def test_a_spout_delivers_to_a_real_s3(s3_env, tmp_path):
    """Spout egress to an S3 bucket through the real worker, in both modes: a full snapshot written by
    DuckDB (its own secret, endpoint and signing) and the append-mode mirror of the published layout
    (fsspec). Credentials are ${env:} references, resolved only at delivery."""
    from datetime import datetime, timezone

    import duckdb

    from duckstring import trickle_io as T
    from duckstring.catchment.egress_worker import _egress_spout
    from duckstring.catchment.registry import pond_data_dir
    from duckstring.dataplane import ParquetDataPlane
    from duckstring.storage import get_storage

    _endpoint, client = s3_env
    f = datetime(2026, 6, 1, tzinfo=timezone.utc)
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    con.execute("CREATE TABLE revenue AS SELECT * FROM (VALUES (1, 10), (2, 20)) t(id, amt)")
    T.merge_table(con, "fact", con.sql("SELECT * FROM (VALUES (1, 'a'), (2, 'b')) t(id, v)"), f, ("id",))
    ParquetDataPlane().export(con, pond_data_dir(tmp_path, "sales", 1).root, f=f)

    creds = "key_id=${env:AWS_ACCESS_KEY_ID}&secret=${env:AWS_SECRET_ACCESS_KEY}"
    job = {"pond_name": "sales", "major": 1, "f": f}
    _egress_spout(tmp_path, {**job, "table": "revenue", "mode": "full",
                             "destination": f"s3://{_BUCKET}/spout-full?{creds}"})
    assert "spout-full/revenue.parquet" in _keys(client, "spout-full/")
    reader = duckdb.connect()
    get_storage(f"s3://{_BUCKET}/spout-full").duckdb_setup(reader)
    rows = reader.sql(f"SELECT * FROM read_parquet('s3://{_BUCKET}/spout-full/revenue.parquet') ORDER BY id")
    assert rows.fetchall() == [(1, 10), (2, 20)]

    _egress_spout(tmp_path, {**job, "table": "fact", "mode": "append",
                             "destination": f"s3://{_BUCKET}/spout-mirror?{creds}"})
    mirror = get_storage(f"s3://{_BUCKET}/spout-mirror")
    mirror.duckdb_setup(reader)
    read = ParquetDataPlane().read_select(mirror, "fact")
    assert sorted(reader.sql(f"SELECT id, v FROM ({read})").fetchall()) == [(1, "a"), (2, "b")]


# ─── the full runtime, publishing to S3 ──────────────────────────────────────────


def _serve(root, port):
    import uvicorn

    from duckstring.catchment.app import create_app

    server = uvicorn.Server(uvicorn.Config(create_app(root), host="127.0.0.1", port=port,
                                           log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            httpx.get(f"{url}/api/health", timeout=1.0)
            break
        except Exception:
            time.sleep(0.05)
    else:
        raise RuntimeError("Catchment did not start")
    return server, thread, url


def test_a_chain_publishes_and_persists_to_s3(s3_env, tmp_path_factory, monkeypatch):
    """The whole runtime with a bucket as its data plane, on real Duck subprocesses: the chain runs, the
    local-first publish mirrors to S3 (the Persist), and the watermark advances. This is the shape that
    only a live AWS box could exercise before — including that the Ducks, which are separate PROCESSES,
    inherit enough environment to sign their own requests."""
    from test_runtime import _deploy, _pond_status, _wait

    endpoint, client = s3_env
    root = tmp_path_factory.mktemp("s3_runtime")
    port = _free_port()
    monkeypatch.delenv("DUCKSTRING_DISABLE_DUCKS", raising=False)   # real Duck subprocesses
    monkeypatch.setenv("DUCKSTRING_CATCHMENT_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("DUCKSTRING_DEMO_PRODUCTS", "500")           # keep the fixture small
    monkeypatch.setenv("DUCKSTRING_DEMO_ORDERS", "500")

    server, thread, url = _serve(root, port)
    try:
        r = httpx.put(f"{url}/api/catchment/settings",
                      json={"data_root": f"s3://{_BUCKET}/plane", "mode": "empty"}, timeout=15.0)
        assert r.status_code == 200, r.text

        _deploy(url, ("orders", "catalog"))
        httpx.post(f"{url}/api/ponds/catalog/refresh", timeout=10.0)
        assert _wait(lambda: (_pond_status(url, "catalog") or {}).get("end_f") is not None, timeout=90.0), \
            "catalog never became fresh against an S3 data plane"

        # The Persist mirrors the local publish into the bucket and advances the watermark.
        assert _wait(lambda: (_pond_status(url, "catalog") or {}).get("persisted_f") is not None,
                     timeout=60.0), "the Persist never landed in S3"
        keys = _keys(client, "plane/catalog/")
        assert any(k.endswith("_trickle.json") for k in keys), f"no sidecar in the bucket: {keys[:5]}"
        assert any(k.endswith(".parquet") for k in keys), f"no data in the bucket: {keys[:5]}"

        # And it is readable back THROUGH the Catchment (the data plane's read path over S3).
        q = httpx.post(f"{url}/api/query", json={"pond": "catalog", "sql": "SELECT count(*) AS n FROM product"},
                       timeout=60.0)
        assert q.status_code == 200, q.text
        assert q.json()[0]["n"] > 0
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_a_live_puddle_reads_a_source_on_s3_through_its_catchment(s3_env, tmp_path, monkeypatch):
    """``pond hydrate --live`` with a filter over ``p.read_source``, for a Source a Catchment publishes to an S3 data
    root: the local run reads it through the Catchment's query API (the filter runs there, as of each read
    position), never from the bucket, and an incremental run filters the next window."""
    import textwrap
    from datetime import datetime, timedelta, timezone

    import duckdb

    from duckstring.cli.config import register_catchment, set_default_catchment
    from duckstring.core import Pond
    from duckstring.dataplane import ParquetDataPlane
    from duckstring.local import hydrate, load_project, run_pond
    from duckstring.storage import get_storage

    data_root = f"s3://{_BUCKET}/live-puddles"
    root = tmp_path / "prod"
    root.mkdir()
    server, thread, url = _serve(root, _free_port())
    try:
        r = httpx.put(f"{url}/api/catchment/settings", json={"data_root": data_root, "mode": "empty"}, timeout=15.0)
        assert r.status_code == 200, r.text
        store = get_storage(data_root).child("tx", "m1", "data")
        reg = tmp_path / "prod-registry.duckdb"
        t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
        for hours, ids in ((1, [1, 2, 3, 4]), (2, [5, 6, 8])):
            f = t0 + timedelta(hours=hours)
            con = duckdb.connect(str(reg))
            pond = Pond("tx", "1.0.0", con, root=tmp_path, f=f, sources=[], own_data_dir=tmp_path / "prod-local")
            rows = ", ".join(f"({i})" for i in ids)
            pond.append_table("event", con.sql(f"SELECT * FROM (VALUES {rows}) v(id)"), pk="id")
            ParquetDataPlane().export(con, store, f=f)
            con.close()

        register_catchment("prod", url=url, kind="remote")
        set_default_catchment("prod")
        project_dir = tmp_path / "counter"
        (project_dir / "src").mkdir(parents=True)
        (project_dir / "pond.toml").write_text(
            '[pond]\nname = "counter"\nversion = "0.1.0"\n\n[sources]\ntx = "1.0.0"\n')
        (project_dir / "src" / "pond.py").write_text(textwrap.dedent("""
            from duckstring import ripple

            @ripple
            def count(pond):
                pond.read_table("tx.event")
                pond.write_table("seen", pond.con.sql("SELECT count(*) AS n FROM event"))
        """))
        (project_dir / "src" / "puddles.py").write_text(textwrap.dedent("""
            from duckstring import puddle

            @puddle("tx.event")
            def evens(p):
                return p.read_source().filter("id % 2 = 0")
        """))
        project = load_project(project_dir)
        results, _ = hydrate(project, live=True, as_at=t0 + timedelta(hours=1, minutes=30))
        assert [r.status for r in results] == ["ok"], results

        def seen():
            dp = ParquetDataPlane()
            return duckdb.sql(dp.read_select(project.out_dir, "seen")).fetchall()[0][0]

        assert run_pond(project).ok and seen() == 2
        assert run_pond(project, incremental=True).ok and seen() == 4
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_a_copied_puddle_on_a_catchment_with_an_s3_data_root(s3_env, tmp_path, monkeypatch):
    """A copied Puddle on a dev Catchment whose data root is a bucket (catchment/puddles.py): its data lands there,
    where a Draw would, the Pond reading it runs on a real Duck from the baseline, a step past it is mirrored too,
    and a rewind drops the step's output from the bucket."""
    import io
    import json
    import textwrap
    import zipfile

    endpoint, client = s3_env
    root = tmp_path / "dev"
    root.mkdir()
    project = tmp_path / "counter"
    (project / "src").mkdir(parents=True)
    (project / "pond.toml").write_text('[pond]\nname = "counter"\nversion = "0.1.0"\n\n[sources]\ntx = "1.0.0"\n')
    (project / "src" / "pond.py").write_text(textwrap.dedent("""
        from duckstring import ripple

        @ripple
        def count(pond):
            pond.read_table("tx.event")
            pond.write_table("seen", pond.con.sql("SELECT count(*) AS n FROM event"))
    """))
    (project / "src" / "puddles.py").write_text(textwrap.dedent("""
        from duckstring import puddle

        @puddle("tx.event")
        def base(p):
            p.append_table(p.con.sql("SELECT range AS id FROM range(2)"), pk="id")

        @puddle.step("tx.event")
        def more(p):
            p.append_table(p.con.sql(f"SELECT {p.step} * 100 + range AS id FROM range(3)"), pk="id")
    """))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for f in project.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(project))
    bundle = buf.getvalue()

    port = _free_port()
    monkeypatch.delenv("DUCKSTRING_DISABLE_DUCKS", raising=False)
    monkeypatch.setenv("DUCKSTRING_CATCHMENT_URL", f"http://127.0.0.1:{port}")
    server, thread, url = _serve(root, port)

    def seen(after: str | None) -> int:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            st = next((p for p in httpx.get(f"{url}/api/status", timeout=5.0).json()["ponds"]
                       if p["name"] == "counter"), {})
            assert not st.get("is_failed"), st.get("error")
            if st.get("end_f") and st["status"] == "idle" and (after is None or st["end_f"] > after):
                q = httpx.post(f"{url}/api/query", json={"pond": "counter", "sql": "SELECT n FROM seen"},
                               timeout=30.0)
                assert q.status_code == 200, q.text
                return q.json()[0]["n"]
            time.sleep(0.2)
        raise AssertionError("counter never settled")

    try:
        r = httpx.put(f"{url}/api/catchment/settings",
                      json={"data_root": f"s3://{_BUCKET}/dev-plane", "mode": "empty"}, timeout=15.0)
        assert r.status_code == 200, r.text
        r = httpx.post(f"{url}/api/puddles", files={"bundle": ("pond.zip", bundle, "application/zip")},
                       data={"spec": json.dumps({})}, timeout=120.0)
        assert r.status_code == 200, r.text
        assert [d["mode"] for d in r.json()["deployed"]] == ["copied"]
        assert any(k.endswith("_trickle.json") for k in _keys(client, "dev-plane/tx/")), \
            _keys(client, "dev-plane/")
        assert not (root / "ponds" / "tx" / "m1" / "data" / "_trickle.json").exists()  # landed in the bucket only
        r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", bundle, "application/zip")},
                       data={"name": "counter", "version": "0.1.0"}, timeout=120.0)
        assert r.status_code == 200, r.text

        assert httpx.post(f"{url}/api/ponds/counter/puddles/rewind", timeout=60.0).status_code == 200
        assert seen(None) == 2
        base = next(p for p in httpx.get(f"{url}/api/status", timeout=5.0).json()["ponds"]
                    if p["name"] == "counter")["end_f"]
        before = set(_keys(client, "dev-plane/tx/"))
        r = httpx.post(f"{url}/api/ponds/counter/puddles/refresh", json={"target": "next-change"}, timeout=120.0)
        assert r.status_code == 200, r.text
        assert seen(base) == 5
        stepped = set(_keys(client, "dev-plane/tx/")) - before
        assert any(k.endswith(".parquet") for k in stepped), stepped

        assert httpx.post(f"{url}/api/ponds/counter/puddles/rewind", timeout=60.0).status_code == 200
        time.sleep(0.5)
        assert seen(None) == 2
        assert not (set(_keys(client, "dev-plane/tx/")) & {k for k in stepped if k.endswith(".parquet")})
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_storage_with_credentials_fetched_from_a_url(s3_env, monkeypatch):
    """`credentials_url=`: short-lived keys someone else mints (Cloud's Edge Shares). Both halves use them, they are
    fetched once while they last, again as they run short, and an error names neither the token nor a key."""
    from datetime import datetime, timedelta, timezone
    from urllib.parse import quote

    import duckdb
    import httpx

    from duckstring import storage
    from duckstring.storage import get_storage

    endpoint, client = s3_env
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name)  # nothing ambient: only what the URL hands out
    monkeypatch.setenv("SHARE_TOKEN", "tok-123")
    monkeypatch.setattr(storage, "_fetched", {})
    calls: list[str] = []
    life = {"s": 3600}

    def post(url, headers=None, timeout=None):
        calls.append(headers.get("Authorization"))
        until = datetime.now(timezone.utc) + timedelta(seconds=life["s"])
        return httpx.Response(200, json={"key_id": _KEY, "secret": _SECRET, "expires_at": until.isoformat()},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    client.put_object(Bucket=_BUCKET, Key="fetched/a.txt", Body=b"hello")
    uri = (f"s3://{_BUCKET}/fetched?credentials_url={quote('https://site.example/creds')}"
           "&credentials_token=${env:SHARE_TOKEN}")
    store = get_storage(uri)
    assert store.read_bytes("a.txt") == b"hello"
    assert store.child("a.txt").exists() and get_storage(uri).exists("a.txt")
    assert calls == ["Bearer tok-123"]  # once, for every filesystem made while they last

    con = duckdb.connect()
    store.duckdb_setup(con)
    con.execute(f"COPY (SELECT 1 AS id) TO '{store.uri('t.parquet')}' (FORMAT PARQUET)")
    assert con.sql(f"SELECT id FROM read_parquet('{store.uri('t.parquet')}')").fetchall() == [(1,)]
    assert len(calls) == 1

    storage._fetched.clear()
    life["s"] = 60  # short-lived: fetched again on each use
    gen = store.credential_generation()
    assert store.exists("a.txt") and store.credential_generation() > gen
    assert len(calls) >= 3

    def refuse(url, headers=None, timeout=None):
        return httpx.Response(403, json={"detail": "This Share's grant has ended."}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", refuse)
    storage._fetched.clear()
    with pytest.raises(RuntimeError) as err:
        get_storage(uri).exists("a.txt")
    assert "site.example" in str(err.value) and "grant has ended" in str(err.value)
    assert "tok-123" not in str(err.value) and _SECRET not in str(err.value)


def test_a_copy_between_stores_with_one_credential_stays_on_the_server(s3_env, monkeypatch):
    """A Share's store and a replica in another bucket, reached with one fetched credential: the copy is an S3
    CopyObject (no bytes through this process); stores with different credentials go through it."""
    from urllib.parse import quote

    import httpx

    from duckstring import storage
    from duckstring.storage import copy_object, get_storage, same_filesystem

    endpoint, client = s3_env
    try:
        client.create_bucket(Bucket="replicas")
    except client.exceptions.BucketAlreadyOwnedByYou:
        pass
    monkeypatch.setattr(storage, "_fetched", {})
    calls: list[str] = []

    def post(url, headers=None, timeout=None):
        calls.append(url)
        return httpx.Response(200, json={"key_id": _KEY, "secret": _SECRET}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    creds = f"?credentials_url={quote('https://site.example/creds')}&credentials_token=t"
    store = get_storage(f"s3://{_BUCKET}/shares/s{creds}")
    replica = get_storage(f"s3://replicas/shares/s{creds}")
    store.write_bytes(b"part", "p", "m1", "data", "t.parquet")
    assert same_filesystem(store, replica)

    def no_bytes(*a, **k):
        raise AssertionError("the copy read the file through this process")

    cls, read = type(store), type(store).read_bytes
    cls.read_bytes = no_bytes
    try:
        copy_object(store, replica, "p", "m1", "data", "t.parquet")
    finally:
        cls.read_bytes = read
    assert client.get_object(Bucket="replicas", Key="shares/s/p/m1/data/t.parquet")["Body"].read() == b"part"
    assert len(set(calls)) == 1  # one credential reached both stores

    other = get_storage(f"s3://replicas/elsewhere?endpoint={quote(endpoint)}")
    assert not same_filesystem(store, other)
