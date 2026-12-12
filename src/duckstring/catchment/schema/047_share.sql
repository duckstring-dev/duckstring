-- Shares (plans/shares.md): a named set of Pond lines kept in a store (`store`: a URI), for other Catchments to
-- draw. `edge` names the Edge it is offered on (an Edge Share: this Catchment keeps a second copy at its Edge
-- location, for readers anywhere), NULL for a plain Share. `keep_ms`: how long the store keeps a file the source no longer
-- publishes. `fresh_within_ms` NULL = the Share takes no Refresh requests; with it, a request with the Share's key
-- (stored as `key_hash`) asks its copies for data at least that fresh.
CREATE TABLE share (
    name TEXT PRIMARY KEY,
    store TEXT NOT NULL,
    edge TEXT,
    keep_ms INTEGER NOT NULL,
    fresh_within_ms INTEGER,
    key_hash TEXT,
    created_at TEXT NOT NULL
);

-- `deferred_at`: a request for fresher data than `fresh_within` allows now, honoured once it does
-- (at `deferred_at + fresh_within`), so a consumer asking too early isn't left waiting on nothing.
CREATE TABLE share_line (
    share TEXT NOT NULL REFERENCES share(name) ON DELETE CASCADE,
    pond_name TEXT NOT NULL,
    major INTEGER NOT NULL,
    deferred_at TEXT,
    PRIMARY KEY (share, pond_name, major)
);

-- A Share's copy of one line into one place (`dest`: 'store', or 'edge' for an Edge Share's Edge location): an
-- engine node (pond.is_copy = 1), as an Edge App's copy is (edge_copy).
CREATE TABLE share_copy (
    pond_id INTEGER PRIMARY KEY REFERENCES pond(id) ON DELETE CASCADE,
    share TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_major INTEGER NOT NULL,
    dest TEXT NOT NULL DEFAULT 'store',
    UNIQUE (share, source_name, source_major, dest)
);

-- A Share Duct (plans/shares.md): a Duct whose upstream is a Share. `remote_url` holds the Share's store URI;
-- `via_url` a nearer store holding the reader's replica of it; requests for fresher data go to `request_url` with
-- the key `request_key` (a ${secret:}/${env:} reference).
ALTER TABLE duct ADD COLUMN kind TEXT NOT NULL DEFAULT 'catchment';
ALTER TABLE duct ADD COLUMN via_url TEXT;
ALTER TABLE duct ADD COLUMN request_url TEXT;
ALTER TABLE duct ADD COLUMN request_key TEXT;
