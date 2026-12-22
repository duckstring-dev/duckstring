-- Resource limits overrides + per-run / process resource traces and period rollups.
-- Per-Pond memory override sits on pond_duck (coalesced over declared ripple.memory_bytes).
-- Catchment-level run_slots and memory_budget overrides sit in catchment_setting.

ALTER TABLE pond_duck ADD COLUMN memory_bytes INTEGER;

ALTER TABLE pond_run ADD COLUMN peak_memory_bytes INTEGER;
ALTER TABLE pond_run ADD COLUMN mean_memory_bytes INTEGER;
ALTER TABLE pond_run ADD COLUMN min_memory_bytes INTEGER;
ALTER TABLE pond_run ADD COLUMN peak_cpu_percent REAL;
ALTER TABLE pond_run ADD COLUMN mean_cpu_percent REAL;
ALTER TABLE pond_run ADD COLUMN min_cpu_percent REAL;
ALTER TABLE pond_run ADD COLUMN run_place TEXT;

-- 15s trace samples kept for the last 3 runs per Pond line (pruned automatically). No foreign keys:
-- telemetry must never stop run history being deleted, nor an event being accepted. A sample is only
-- written while its pond_run row exists, and goes with it (the trigger; a REPLACE of the row doesn't
-- fire it, since recursive_triggers is off).
CREATE TABLE pond_run_sample (
    pond_version_id INTEGER NOT NULL,
    f               TEXT    NOT NULL,
    sampled_at      TEXT    NOT NULL,
    memory_bytes    INTEGER NOT NULL,
    cpu_percent     REAL    NOT NULL,
    PRIMARY KEY (pond_version_id, f, sampled_at)
);
CREATE INDEX idx_pond_run_sample_at ON pond_run_sample (sampled_at);

CREATE TRIGGER pond_run_sample_purge AFTER DELETE ON pond_run
BEGIN
    DELETE FROM pond_run_sample WHERE pond_version_id = OLD.pond_version_id AND f = OLD.f;
END;

-- 15s trace samples for long-lived local processes (Apps and managed Records Postgres),
-- kept for the last 3 sessions per scope (bounded to recent 24h per active session).
CREATE TABLE process_sample (
    scope        TEXT    NOT NULL,
    session_id   TEXT    NOT NULL,
    sampled_at   TEXT    NOT NULL,
    memory_bytes INTEGER NOT NULL,
    cpu_percent  REAL    NOT NULL,
    PRIMARY KEY (scope, session_id, sampled_at)
);
CREATE INDEX idx_process_sample_at ON process_sample (sampled_at);

-- Persisted daily / monthly / annual rollups for Catchment, each Pond, and #records.
-- Updated only when active work reports samples; day (>90d) and month (>24m) pruned lazily.
-- Means are time-weighted: sum_memory and sum_cpu are value x seconds, divided by active_seconds.
CREATE TABLE resource_rollup (
    scope          TEXT    NOT NULL,
    period_kind    TEXT    NOT NULL CHECK (period_kind IN ('day', 'month', 'year')),
    period_start   TEXT    NOT NULL,
    min_memory     INTEGER NOT NULL,
    max_memory     INTEGER NOT NULL,
    sum_memory     INTEGER NOT NULL,
    min_cpu        REAL    NOT NULL,
    max_cpu        REAL    NOT NULL,
    sum_cpu        REAL    NOT NULL,
    sample_count   INTEGER NOT NULL,
    active_seconds REAL    NOT NULL DEFAULT 0,
    run_count      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, period_kind, period_start)
);
CREATE INDEX idx_resource_rollup_scope ON resource_rollup (scope, period_kind, period_start);
