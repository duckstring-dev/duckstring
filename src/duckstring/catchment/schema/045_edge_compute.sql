-- Edges in full (plans/edge-apps.md): a public address, compute and the token both sides present.
-- `compute` is an https:// endpoint speaking the contract, or a module:Class; `token` is a ${secret:}/${env:}
-- reference; `synced` is the hash of the state the Edge last accepted.
ALTER TABLE edge ADD COLUMN url TEXT;
ALTER TABLE edge ADD COLUMN compute TEXT;
ALTER TABLE edge ADD COLUMN token TEXT;
ALTER TABLE edge ADD COLUMN synced TEXT;

-- `app restart` on an Edge App: a counter the contract carries, so the Edge restarts its instances when it changes.
ALTER TABLE app_edge ADD COLUMN restarts INTEGER NOT NULL DEFAULT 0;

-- A copy (plans/edge-apps.md): one engine node per (App line, Edge with compute, Source line) that keeps the Source's
-- published files in the Edge's storage for the App's instances there. Its pond row is is_copy = 1; this row says
-- whose copy it is. Its Source is its pond_to_pond row, as for any Pond.
ALTER TABLE pond ADD COLUMN is_copy INTEGER NOT NULL DEFAULT 0;

CREATE TABLE edge_copy (
    pond_id INTEGER PRIMARY KEY REFERENCES pond(id) ON DELETE CASCADE,
    app_id INTEGER NOT NULL REFERENCES pond(id) ON DELETE CASCADE,
    edge TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_major INTEGER NOT NULL,
    UNIQUE (app_id, edge, source_name)
);
