-- Edges (plans/edge-storage.md): storage and a CDN, with optional compute, defined on the Catchment as Pools are and
-- selected by Apps ([app] edge). `storage` is an object-store URI (credentials as ${env:}/${secret:} references in
-- its query) or a local directory; `python` and `platform` describe the Edge's instances, which an App's environment
-- overlay is built for.
CREATE TABLE edge (
    name TEXT PRIMARY KEY,
    storage TEXT NOT NULL,
    python TEXT NOT NULL,
    platform TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- What each Edge holds of an App line: the build current there, for which deploy (pond_version.deployed_at) and
-- Duckstring, or why the last attempt failed. A row that doesn't match the deployed App is published again.
CREATE TABLE app_edge (
    pond_id INTEGER NOT NULL REFERENCES pond(id) ON DELETE CASCADE,
    edge TEXT NOT NULL,
    build TEXT,
    deployed_at TEXT,
    duckstring TEXT,
    published_at TEXT,
    attempted_at TEXT,
    error TEXT,
    PRIMARY KEY (pond_id, edge)
);
