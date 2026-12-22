---
title: Trickle I/O
description: Writing and reading incremental tables directly.
---

# Trickle I/O

These [Pond handle](pond.md) methods write and read [Trickles](../../concepts/trickles.md) directly. Most incremental Ripples are easier to write with the [Trickle Builder](trickle_builder.md), which calls these for you; use them directly for simple append or merge tables, or for hand-written incremental logic.

A Trickle stores two system columns alongside your own:

| Column | Description |
|---|---|
| `_duckstring_f` | The freshness of the run that wrote the row. Stamped on every history and change-log row. |
| `_duckstring_d` | The row's weight in a change: `+1` for added, `-1` for removed. Present on change-log rows and on the `.zset` of a [`Delta`](#delta). |

`read_table` strips both, so a consumer reading a Trickle in full sees an ordinary table.

## Writing

All three write methods stamp rows with `pond.f`, are safe to repeat at the same `f` (a retry or crash replay replaces that run's rows), and return whether anything changed, for use with [`pond.skip()`](pond.md#skip).

### `append_table`

```python
pond.append_table(name, relation, *, pk=None, on_conflict="skip_check", log_drops=True, retain_t=None,
                  retain_n=None) -> bool
```

Appends the rows of `relation` to the append Trickle `name`, creating it on first use. Rows are only ever added. By default nothing is compared with the rows already in the table.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | | Table name. |
| `relation` | `duckdb.DuckDBPyRelation` | | The new rows. |
| `pk` | `str` or list of `str` | `None` | The table's primary key. Recorded for downstream consumers and the data viewer, and used by `on_conflict`. Without one, `on_conflict` treats the whole row as the key. |
| `on_conflict` | `str` | `"skip_check"` | What happens to a row whose key is already in the table. `"skip_check"` reads nothing and appends every row; a declared `pk` is your promise that it's unique. `"keep_prior"` drops the row. `"fail"` raises before writing if its values differ. |
| `log_drops` | `bool` | `True` | Under `"keep_prior"`, record dropped rows whose values differ from the table's in a published `{name}__droplog` table (your columns plus `_duckstring_d` and `_duckstring_f`). |
| `retain_t` | `timedelta` | `None` | Drop history rows stamped earlier than `f - retain_t`. |
| `retain_n` | `int` | `None` | Keep only the rows from the newest `retain_n` runs. |

**Returns** `True` if any rows were appended. An empty relation, or a replay of rows already written at this `f`, returns `False`.

Under `"keep_prior"` and `"fail"`, a row identical to one already in the table is skipped, identical rows within `relation` are written once, and two rows in `relation` with the same key and different values raise. Both read the table's history on every run.

**Raises** `DeltaError` on a conflict under `"fail"`, on a key with different values within `relation` under `"keep_prior"` or `"fail"`, or if a `pk` column is missing from `relation`.

Retention bounds how far back a consumer can read changes. A consumer that falls behind the retained history reads the whole table instead, so retention never affects correctness.

```python
@ripple
def ingest(pond):
    batch = pond.con.sql("SELECT ... AS order_id, ... FROM ...")
    pond.append_table("order_line", batch, pk="order_id")
```

### `merge_table`

```python
pond.merge_table(name, relation, *, pk, retain_t=None, retain_n=None, compact_threshold=None,
                 cluster_by=None, interleave=True, cluster_bits=None) -> bool
```

Merges the complete current state of a table into the merge Trickle `name`. Duckstring compares `relation` with the table's state before this run and records the difference (inserts, updates and deletes) in its change log. Pass the whole table every time; rows missing from `relation` are recorded as deleted.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | | Table name. |
| `relation` | `duckdb.DuckDBPyRelation` | | The table's complete current state. |
| `pk` | `str` or list of `str` | required | The primary key. Must be unique in `relation`. |
| `retain_t` | `timedelta` | `None` | Drop change-log rows stamped earlier than `f - retain_t`. The current state is never trimmed. |
| `retain_n` | `int` | `None` | Keep only the change-log rows from the newest `retain_n` runs. |
| `compact_threshold` | `int` (bytes) | `None` | Override the size the change log must reach before it is folded into the table's base. Defaults to `DUCKSTRING_COMPACT_THRESHOLD` (256 MiB). |
| `cluster_by` | `str` or list of `str` | `None` | Columns to order the compacted base by, so reads filtering on them skip most of it. `None` orders it by `pk` from the first compaction (a first load keeps the order its rows arrive in). A declared order applies when the base is next written: the first load, or a compaction. See [Clustering a merge table](../../guides/append_and_merge.md#clustering-a-merge-table). |
| `interleave` | `bool` | `True` | With two or more `cluster_by` columns, interleave them in a rank-Hilbert order so each is clustered. `False` sorts by them in order instead. |
| `cluster_bits` | `int` | `None` | The interleaved order splits the data into `2**cluster_bits` cells, from one bit per column up to 63, rounded up to a multiple of the column count. `None` chooses it at each compaction so a cell is a little under one row group. Only with two or more interleaved columns. |

**Returns** `True` if the state changed.

**Raises** `DeltaError` if `pk` is empty or a `pk` column is missing from `relation`, or for an invalid clustering (an unknown column, `cluster_bits` without interleaving, or out of range).

Within the Pond, `name` is a view over the table's current state, without system columns, so later Ripples can query it in SQL. The compacted base is stored as `{name}__base`. Don't write the same name with `write_table`.

```python
@ripple
def ingest(pond):
    state = pond.con.sql("SELECT product_id, name, category, unit_price FROM ...")
    pond.merge_table("product", state, pk="product_id")
```

### `apply_zset`

```python
pond.apply_zset(name, zset, *, pk, retain_t=None, retain_n=None, compact_threshold=None,
                cluster_by=None, interleave=True, cluster_bits=None) -> bool
```

Appends an already-computed change to the merge Trickle `name`, without comparing it with the existing state. This is the low-level write the builder uses for incremental results. The change is consolidated first: weights of identical rows are summed and rows that sum to zero are dropped.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | | Table name. |
| `zset` | `duckdb.DuckDBPyRelation` | | The change: your columns plus `_duckstring_d`. An update is a `-1` row with the old values and a `+1` row with the new. |
| `pk` | `str` or list of `str` | required | The primary key. |
| `retain_t`, `retain_n`, `compact_threshold`, `cluster_by`, `interleave`, `cluster_bits` | | | As for `merge_table`. |

**Returns** `True` if the consolidated change is non-empty.

**Raises** `DeltaError` if `pk` is empty.

Only use this when you have computed the change correctly yourself. A wrong weight corrupts the table's state for every consumer.

## Reading

### `read_delta`

```python
pond.read_delta(ref) -> Delta
```

Returns the changes to a table since the previous run: a Source's, or one of this Pond's own that a parent Ripple writes. For a Source, that is what it published after what the previous run read of it, up to what it had published when this run started. For one of this Pond's own tables, it is the window `(pond.previous_f, pond.f]`.

| Parameter | Type | Description |
|---|---|---|
| `ref` | `str` | `"source.table"`, or `"table"` for one of this Pond's own tables. Changes to one of this Pond's own tables are read from the Pond's working database, including those the writing Ripple made this run. |

What the delta contains depends on the Source table:

| Source table | Result |
|---|---|
| Append Trickle | The rows appended in the window, all weighted `+1`. |
| Merge Trickle | The change-log rows in the window, consolidated: weights of identical rows are summed and zero-weight rows dropped, so several changes to one row collapse to the net change. A window that only inserted new keys has nothing to consolidate and is read as it is (`insert_only=True`). |
| Plain table (`write_table`) | If the version this run reads is newer than the one the previous run read, the whole table weighted `+1` with `is_full=True`. Otherwise an empty delta. A Source run that found the table unchanged with `if_changed=True` publishes no new version, so the delta stays empty (see [Change detection](pond.md#change-detection)). |
| Any table, on this Pond's first run or when the previous run's read is older than the Source's retained history | The whole table weighted `+1`, with `is_full=True`. |

**Raises** `MissingSourceAsset` if a Source table isn't published, and `RippleOrderError` for one of this Pond's own tables whose writer isn't among this Ripple's parents (as for [`read_table`](pond.md#read_table)) or that hasn't been written yet. One of this Pond's own plain tables reads as the whole table, with `is_full=True`.

### `is_new`

```python
pond.is_new(name) -> bool
```

Returns whether one of this Pond's own tables holds nothing written before this run: it doesn't exist, or this run is a retry of the run that first wrote it.

| Parameter | Type | Description |
|---|---|---|
| `name` | `str` | One of this Pond's own tables. |

| Table | New when |
|---|---|
| Merge Trickle | It doesn't exist, or holds only its first write, made at this run's freshness. |
| Append Trickle | It doesn't exist, or holds no rows stamped before this run's freshness. |
| Plain table | It doesn't exist. |

A window of changes holds only the latest ones. When an output is new (a Ripple added to a Pond that has already run, or a table deleted to refill it), code that applies changes by hand should fill it from its Sources' full state, as it does for a full read. The builder makes this check for its own output.

**Raises** `ValueError` for a Source's table.

## `Delta`

```python
from duckstring.trickle.io import Delta
```

The result of `read_delta`.

| Member | Type | Description |
|---|---|---|
| `zset` | `duckdb.DuckDBPyRelation` | The changes: the Source's columns plus `_duckstring_d`. |
| `is_full` | `bool` | `True` when this is a full read rather than a window of changes. A consumer must then recompute its whole output from it instead of applying it as an increment. |
| `insert_only` | `bool` | `True` when the window holds only added rows, weighted `+1`: always for an append Trickle, and for a merge Trickle whose window inserted new keys and changed none. Nothing in it cancels. |
| `pk` | `tuple[str, ...]` | The Source table's primary key, if it declared one. |
| `upserts` | `duckdb.DuckDBPyRelation` | Rows present after the change (net weight above zero), without system columns. |
| `deletes` | `duckdb.DuckDBPyRelation` | Primary key values that were removed and not re-added. Empty when the Source has no primary key. |
| `is_empty()` | `bool` | Whether there are no changes. |
| `keys_count()` | `int` | The number of changed rows. |

```python
@ripple
def restock(pond):
    delta = pond.read_delta("orders.order_line")
    if delta.is_full or pond.is_new("restock"):
        ...                             # rebuild everything from pond.read_table("orders.order_line")
    elif not delta.is_empty():
        ...                             # apply delta.upserts and delta.deletes
```

## Errors

| Exception | Import from | Raised when |
|---|---|---|
| `DeltaError` | `duckstring.trickle.io` | A Trickle write is used incorrectly: a missing or conflicting primary key, or a write outside a run with no `pond.f`. A subclass of `ValueError`. |
| `MissingSourceAsset` | `duckstring.core` | A Source table isn't published. The Pond waits for the Source instead of failing. A subclass of `FileNotFoundError`. |
