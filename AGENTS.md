# Duckstring

**Working with the author:** ask questions in plain prose, not the multiple-choice question UI.

Duckstring is an open source data engineering platform built on DuckDB. Transformations are packaged as versioned **Ponds** (Python packages), each declaring its parent Ponds in `pond.toml`, and the pipeline follows from those declarations. **Ripples** are the execution units inside a Pond. The **Catchment** (a FastAPI server) is the runtime: it orchestrates, executes, and acts as the catalog.

## Full Internal Reference

The complete internal architecture, runtime, Flock, Trickle, CLI, auth, hosting, and history reference lives in `AGENT_REFERENCE.md` (kept separate from `AGENTS.md` because it exceeds standard per-file agent rule size caps). Read the relevant sections of `AGENT_REFERENCE.md` before making changes to any subsystem.

The code is the source of truth for behaviour. `playground/src/lib/orchestration.ts` is a TypeScript simulation of the same state machine; the Python engine is a behaviour-for-behaviour port of it, and `tests/test_engine.py` cross-checks the two (`tests/throttle_crosscheck.mts`).

## Key Rules

- **Terminology:** One trigger, **Refresh** (`--every`, `--start`, `--continuous`). The old control Refresh is **Rebuild**. **Tap** means an app's access point, not the old pull trigger. "Pull orchestration" is positioning language; inside the engine there is only demand.
- **Writing docs:** Read `docs/documentation_style.md` before writing any page. Firm rules: no em-dashes anywhere (including code comments and table cells); introduce every Duckstring term before relying on it; check every behavioural claim and number against the code. Keep `AGENT_REFERENCE.md` internal phrasing out of user-facing docs.
- **Public API & CLI docs:** Keep public Python docstrings and CLI docstrings/`help=` strings in sync with `docs/docs/reference/python/` and `docs/docs/reference/cli/`. When removing or renaming a docs page, add a redirect in `docs/docusaurus.config.ts`.
