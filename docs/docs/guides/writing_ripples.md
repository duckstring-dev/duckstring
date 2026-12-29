---
title: Writing Ripples
description: Build a Pond's transformations in SQL and Python.
---

# Writing Ripples

This guide walks through writing the Ripples of a Pond in Python: reading Sources, writing tables, splitting work into steps, and handling outputs that aren't tables. It assumes you've read [Ponds](../concepts/ponds.md) and [Ripples](../concepts/ripples.md). For Ripples written as plain SQL files, see [SQL Ripples](sql_ripples.md).

## Starting a Pond

Create an empty directory and scaffold a Pond in it:

```bash
mkdir sales && cd sales
duckstring pond init sales
```

This writes `pond.toml`, `src/pond.py` for the Ripples, `src/puddles.py` for [local test data](testing_with_puddles.md), a `.gitignore`, a `.pondignore` listing files that deploying leaves out, and a `README.md`. Declare the Ponds you read from in `pond.toml`:

```toml
[pond]
name = "sales"
version = "0.1.0"

[sources]
transactions = "1.0.0"
products = "1.0.0"
```

## A first Ripple

A Ripple reads, transforms and writes. Here is `daily_sales` from the demo `sales` Pond:

```python
from duckstring import ripple


@ripple
def daily_sales(pond):
    pond.read_table("transactions.transaction")
    agg = pond.con.sql("""
        SELECT product_id,
               created_at    AS sale_date,
               SUM(quantity) AS total_quantity,
               COUNT(*)      AS tx_count
        FROM "transaction"
        WHERE product_id IS NOT NULL AND quantity > 0
        GROUP BY product_id, created_at
    """)
    pond.write_table("daily_sales", agg)
```

`pond.read_table("transactions.transaction")` makes the Source table available to SQL under its own name, `transaction`. (It's quoted here only because `transaction` is a SQL keyword.) `pond.con` is a DuckDB connection to the Pond's own database, and `pond.write_table` replaces the `daily_sales` table with the query result. Nothing is visible to other Ponds until the whole Pond Run succeeds, at which point every table in the Pond's database is published.

:::tip
In SQL, refer to Source tables by the name `read_table` registers, not by a Python variable holding a relation (`FROM rel`). DuckDB resolves Python variables by scanning the call stack, which is unreliable when Ripples run in parallel.
:::

If downstream Ponds or queries filter a large table by a few columns, order it for them as it's written, so DuckDB can skip most of it:

```python
pond.write_table("daily_sales", agg, cluster_by=["product_id", "sale_date"])
```

The table is sorted on every write. [Clustering a merge table](append_and_merge.md#clustering-a-merge-table) explains how the ordering works and when it pays off.

## Splitting work into Ripples

Give each logical step its own Ripple, and declare what it depends on with `parents`:

```python
@ripple
def price_tiers(pond):
    pond.read_table("products.product")
    pond.write_table("price_tiers", pond.con.sql("""
        SELECT id AS product_id, name, category, unit_price,
               CASE WHEN unit_price < 25  THEN 'budget'
                    WHEN unit_price < 150 THEN 'standard'
                    ELSE 'premium' END AS price_tier
        FROM product
    """))


@ripple(parents=[daily_sales, price_tiers])
def join_lines(pond):
    pond.write_table("sale_line", pond.con.sql("""
        SELECT s.sale_date, s.product_id, p.name AS product_name, p.category, p.price_tier,
               s.total_quantity, p.unit_price,
               ROUND(s.total_quantity * p.unit_price, 2) AS revenue, s.tx_count
        FROM daily_sales s
        LEFT JOIN price_tiers p ON s.product_id = p.product_id
    """))
```

`join_lines` queries `daily_sales` and `price_tiers` directly, because they're this Pond's own tables. `daily_sales` and `price_tiers` don't depend on each other, so they run in parallel.

Splitting has practical benefits beyond readability. A failed Ripple can be retried on its own, run history shows the time each step took, and the UI shows where a run is. As a rule of thumb, split where you'd want to see progress or where steps can run side by side, and keep a Ripple together where its steps only make sense as a whole.

A Ripple can write several tables. They're written in the order the code writes them, one after another; split them into separate Ripples if you want them computed in parallel.

## Working in Python

The connection is a normal DuckDB connection, so anything DuckDB's Python API does works here. You can move between SQL, the relation API and DataFrames:

```python
@ripple
def enrich(pond):
    pond.read_table("sales.sale_line")
    df = pond.con.sql("SELECT * FROM sale_line").df()      # a pandas DataFrame
    df["margin_band"] = df["revenue"].apply(classify)       # any Python logic
    pond.write_table("sale_line_banded", pond.con.from_df(df))
```

`write_table` takes a DuckDB relation, so convert a DataFrame with `pond.con.from_df`, or an Arrow table with `pond.con.from_arrow`.

For scratch work inside a Ripple, use temporary tables. Only tables in the Pond database's `main` schema are published, and each Ripple has its own connection, so a `TEMP` table stays private to the Ripple that created it:

```python
pond.con.execute("CREATE TEMP TABLE recent AS SELECT * FROM sale_line WHERE sale_date > current_date - 30")
```

## Inlets: reading from outside

An Inlet has no Sources, so its Ripples fetch data from somewhere else: an API, a database, files in object storage. [Ingesting Data](ingesting_data.md) covers reading from those systems, choosing a table type, incremental pulls and skipping runs when nothing new has arrived.

## Outputs that aren't tables

A trained model, a vectoriser or a rendered report can be published as an Object. An Object is a single file or directory, replaced as a whole on each run:

```python
import pickle


@ripple
def train(pond):
    pond.read_table("sales.sale_line")
    model = fit_model(pond.con.sql("SELECT * FROM sale_line").df())
    pond.write_object("demand_model", pickle.dumps(model))


@ripple(parents=[train])
def forecast(pond):
    model = pickle.loads(pond.read_object("demand_model"))
    ...
```

A downstream Pond reads it as `pond.read_object("forecasting.demand_model")`, or gets a local path to a directory Object with `pond.object_path(...)`. See [Pond Handle](../reference/python/pond.md#objects).

Object names may contain dots, such as `demand_model.pkl`, but references split at the first dot, so a dotted name must be read back in backticks: ``pond.read_object("`demand_model.pkl`")``, or ``"forecasting.`demand_model.pkl`"`` from downstream. Plain names are simpler.

## Ripples with side effects

Duckstring skips a Pond Run when none of its Sources have changed since the last one. That's right for a pure transformation, but a Ripple that sends an email or calls a webhook might need to act every run. Declare it with `always_run=True`, and use `sources_changed()` to skip any data work that isn't needed:

```python
@ripple(always_run=True)
def notify(pond):
    post_heartbeat("sales")                  # every run
    if not pond.sources_changed():
        pond.skip()                          # tell downstream nothing changed
        return
    pond.read_table("sales.sale_line")
    post_summary(pond.con.sql("SELECT SUM(revenue) FROM sale_line").fetchall()[0][0])
```

`pond.skip()` marks the run as producing no change, so Ponds downstream can skip their own runs too. A call from any Ripple marks the whole run, so only call it once you know nothing the Pond publishes changed. For a Pond with several Ripples, the simplest way is a Ripple that runs after the others and asks whether any of them changed anything:

```python
@ripple(parents=[daily_sales, price_tiers, join_lines])
def done(pond):
    if not pond.changed():
        pond.skip()
```

`pond.changed()` with no arguments reports whether this run changed any of the Pond's tables or Objects. It counts what the run wrote through the Pond handle: a Trickle write that changed nothing, and a table written with `if_changed=True` whose content was the same, don't count. A table changed with SQL on `pond.con` isn't seen. With references, `pond.changed("products.product")` asks about specific tables, which lets one Ripple skip its own work when the input it reads didn't change; see [Change detection](../reference/python/pond.md#change-detection).

Side effects can run more than once. A Ripple is retried after a failure, and runs again after a crash if it hadn't finished, so make external calls safe to repeat, for example by keying them on the run's freshness (`pond.f`).

## Python dependencies

When Ripples import packages beyond Duckstring and DuckDB, give the Pond its own environment. In the Pond's directory:

```bash
uv init --bare                 # writes a minimal pyproject.toml
uv add duckstring scikit-learn
```

This writes `pyproject.toml` and `uv.lock` and creates the environment in `.venv`. `duckstring pond run` and `pond hydrate` switch to that environment automatically, so local runs use the same packages a deployed run will. Commit both files.

On deploy, the Catchment builds the environment from `uv.lock`, installs its own version of Duckstring into it, and runs the Pond's Ducks there. That install keeps DuckDB within the range Duckstring supports, so a DuckDB version outside that range is replaced. A Duck running on cloud compute builds the same environment on its own machine the first time it needs it. Environments are cached by the lock's contents, so redeploying with an unchanged lock is quick, and Ponds with identical locks share one.

A deploy is refused if `uv.lock` is missing or out of date with `pyproject.toml`; run `uv lock` and deploy again. To pin a Python version, add a `.python-version` file (`uv python pin 3.12`). Otherwise the Pond uses the Catchment's Python.

A Pond without a `pyproject.toml` runs in the Catchment's own environment.

### DuckDB versions

Duckstring supports DuckDB 1.5 and 2.0. Each later release is added once Duckstring has been tested on it. A Pond without its own environment runs on the Catchment's DuckDB, and a Pond with one runs on the version in its lock, so different Ponds can be on different versions. The tables they publish stay readable across both, except a 2.0 `VARIANT` column, which DuckDB 1.5 can't read. DuckDB 2.0 needs Python 3.11 or newer; on Python 3.10, DuckDB stays at 1.5.

DuckDB 2.0 changed how Python reads query results. A query run with `pond.con.execute()` now holds the connection until its rows are read to the end, so `execute(...).fetchone()` followed by another statement fails, and relations from `pond.con.sql()` no longer have `fetchone()`. Read with `fetchall()` instead:

```python
(next_id,) = pond.con.execute("SELECT coalesce(max(order_id), -1) + 1 FROM order_line").fetchall()[0]
```

To move a Pond's code over at its own pace, keep DuckDB 1.5 in its lock (`uv add 'duckdb>=1.5,<2'`) until it's ready.

## Deploying

From the Pond's directory:

```bash
duckstring pond deploy
```

Test it locally first with [Puddles](testing_with_puddles.md), and see [Upgrades and breaking changes](upgrades.md) before changing a Pond that others depend on.
