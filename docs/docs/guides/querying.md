---
title: Querying
description: Read published data from the CLI, Python, SQL clients and BI tools.
---

# Querying

Everything a Pond publishes can be queried through its Catchment, which acts as the catalog. This guide covers each way in, from a quick look on the command line to connecting a BI tool. Queries are read-only and never touch a running Pond's working database, so they can't interfere with a run.

## From the command line

Look at a table:

```bash
duckstring query reports.monthly_summary
```

This prints the first 10 rows. Any other argument is SQL, run across the catalog, where each Pond is a schema:

```bash
duckstring query "
  SELECT r.year, r.month, r.category, r.total_revenue, s.units
  FROM reports_v1.monthly_summary r
  JOIN (SELECT category, SUM(total_quantity) AS units FROM sales_v1.sale_line GROUP BY 1) s USING (category)
"
```

`{pond}_v{major}` names a specific major version. The bare `{pond}` refers to the Pond's served major, which stays on the first major version deployed until you run `duckstring pond promote`. Name the version in anything long-lived, such as a dashboard, so a new major version never changes what it reads; see [Upgrades and Breaking Changes](upgrades.md#queries-by-name).

To work within one Pond, `--pond` lets the SQL name its tables without the schema. Keep long queries in a file:

```bash
duckstring query "SELECT category, SUM(revenue) FROM sale_line GROUP BY 1 ORDER BY 2 DESC" --pond sales
duckstring query @queries/top_categories.sql
```

Save the result to a file instead of printing it with `--csv`, `--json` or `--parquet`. To download a table's Parquet files or an Object directly, run `duckstring get reports.monthly_summary`.

### What read-only users see

Users with a full-access key see every table. Users with a read-level key see only the tables each Pond exposes, and query in an isolated DuckDB that can't read files or network locations. A Pond lists its public tables in `pond.toml`:

```toml
[serve]
tables = ["monthly_summary"]
```

Operators can override this per table without redeploying:

```bash
duckstring data expose reports.monthly_summary --on
duckstring data ls reports        # its tables, what's exposed, and when each last changed
```

Keep intermediate tables unexposed, so consumers depend only on the tables a Pond intends to support.

## From Python

The [`Catchment`](../reference/python/catchment.md) client returns DuckDB relations, which convert to pandas, Arrow or Polars:

```python
from duckstring import Catchment

c = Catchment("http://catchment.internal:7474", api_key=READ_KEY)
summary = c.get("monthly_summary", pond="reports")
df = c.query("SELECT * FROM monthly_summary WHERE year = 2026", pond="reports").df()
print(c.tables(pond="reports"))
```

The client queries one Pond at a time, at its highest deployed major version.

## From a BI tool or SQL client

The Catchment can serve the catalog over the Postgres wire protocol, so psql, BI tools and most Postgres drivers can connect. Enable it with an environment variable on the Catchment:

```bash
DUCKSTRING_SERVE_PG_PORT=5433 DUCKSTRING_SERVE_HOST=0.0.0.0 duckstring catchment start prod
```

The Postgres endpoint, and the Arrow Flight one below, each need a port of their own, so they work where you run the Catchment yourself, on a server or in a container. A Catchment on a platform that serves it at one HTTP address, such as Databricks Apps, can't offer them; see [BI tools and SQL clients](hosting_on_a_platform.md#bi-tools-and-sql-clients) for what to do there.

Connect with any user name and database, and an API key as the password:

```bash
psql "host=catchment.internal port=5433 user=analyst dbname=duckstring password=$READ_KEY"
```

```sql
SELECT * FROM reports_v1.monthly_summary;
```

The key's level decides what's visible, as above.

The password is an API key, so encrypt the connection. Give the Catchment a certificate and its private key, as PEM files, and it accepts only encrypted connections:

```bash
DUCKSTRING_SERVE_PG_PORT=5433 DUCKSTRING_SERVE_HOST=0.0.0.0 \
DUCKSTRING_SERVE_PG_TLS_CERT=/etc/duckstring/tls/cert.pem \
DUCKSTRING_SERVE_PG_TLS_KEY=/etc/duckstring/tls/key.pem \
duckstring catchment start prod
```

Clients then connect with `sslmode=require`, or `sslmode=verify-full` to also check the certificate. Without a certificate, keep the port on a private network or behind a proxy that handles TLS.

A BI tool that queries as people use a report, rather than importing the data on a schedule, can sign in with a [Tap](serving_apps_with_taps.md)'s key as the password. Its queries then keep the Pond fresh while the report is in use.

For columnar results in Python, the same catalog is available over Arrow Flight (`DUCKSTRING_SERVE_FLIGHT_PORT`). The ticket is the SQL text:

```python
import pyarrow.flight as flight

client = flight.FlightClient("grpc://catchment.internal:8815")
options = flight.FlightCallOptions(headers=[(b"authorization", f"Bearer {READ_KEY}".encode())])
table = client.do_get(flight.Ticket(b"SELECT * FROM reports_v1.monthly_summary"), options).read_all()
```

## From the web UI

Select a Pond in the UI to browse its tables, page through rows and run SQL against them. Objects, such as models and files, are listed there too, and can be downloaded with `duckstring get`.

<figure class="ds-figure">
  <video autoplay loop muted playsinline poster="/img/docs/catalog.poster.webp" aria-label="Selecting reports in the Catchment UI, opening the data viewer on monthly_summary, and running a SQL aggregation">
    <source src="/img/docs/catalog.webm" type="video/webm" />
    <source src="/img/docs/catalog.mp4" type="video/mp4" />
  </video>
  <figcaption>Opening the data viewer from the table icon at the top right of a Pond's box and running SQL against its published tables.</figcaption>
</figure>

## Refreshing on read

Queries return what has been published, however old. For an app that should see current data while it's in use, give it a [Tap](serving_apps_with_taps.md): its own key, whose queries refresh the Pond when the data is older than you allow. Queries with any other key never refresh anything. For data that should stay fresh whether or not anyone is reading it, use a recurring Refresh (see [Scheduling](scheduling.md)).
