# Edge Shares and Edge Ducts

Status: agreed 2026-12-11, building on branch `edge-storage`. Reworked by `plans/shares.md` (proposed 2026-12-11): Shares in a store next to the source, replicas on request.
Follows `plans/edge-storage.md` and `plans/edge-apps.md`. Cloud's half (grants, credentials, the request relay, notifying consumers) is in
`private/duckstring-cloud/plans/edge-shares.md`.

## The problem

A Catchment's data should be usable by another Catchment without either side paying in proportion to the other's
use. A Duct today is a live connection: the consumer holds the upstream's address and a credential, keeps a long-poll
open against it around the clock, and sends its Refreshes upstream. Both Catchments stay awake for as long as the Duct
exists, and on Cloud the credential (a short-lived access token) expires within the hour.

The author's principles (2026-12-11):

- **Pull.** A source makes data shareable; it never deposits data in a consumer's space. The consumer retrieves it.
- **The source pays in proportion to its data, the consumer in proportion to its use.** A source giving data to the
  community must not pay per reader, or it won't share.
- **Reading isn't requesting.** A read takes what is there. Asking for fresher data is a separate, opt-in act.
- **Nobody is woken to be read.** A sleeping source stays asleep while consumers read what it last published.

## The model

An **Edge Share** is a named space in an Edge's storage holding the published files of one or more Pond lines,
kept current by the source Catchment. An **Edge Duct** is a consumer Catchment's Duct whose upstream is an Edge Share
rather than a Catchment: it reads the Share's storage directly, and draws each line into a local Pond Draw, exactly as
a Duct does today. Neither side holds a connection to the other.

Edge Shares are for Duckstring Catchments. To open data to anything else, an Edge App serving an API is the tool.

## Source side: the Edge Share

```
duckstring edge share add SHARE --edge EDGE POND[@MAJOR]... [--requests --fresh-within D]
duckstring edge share ls | rm SHARE | rotate SHARE
```

- Stored in `edge_share` (name, edge, `fresh_within_ms` (NULL = takes no requests), `key_hash`) and
  `edge_share_line` (share, pond, major); migration `047`. `add` is a full upsert of the Share's definition.
- **One copy per line.** Each line gets a copy node, the same node an Edge App's Sources get (`edge/copy.py`,
  `egress_worker._copy`), named `share:{share}:{pond}` at the line's major, wired to the line by `pond_to_pond`, its
  identity in `share_copy`. Delivery, failures, retries, alerts, control verbs and run history are the copy's.
- **Layout** (`edge/__init__.py`, documented in `formats.md`):

  ```
  {storage}/shares/{share}/
    share.json                          {format, share, catchment, lines: ["name@major"], requests: {fresh_within_s} | null}
    {pond}/m{major}/data/...            the copy, laid out as a data root
    {pond}/m{major}/freshness.json      {freshness, changed}: written after each delivery
  ```

  `share.json` is written when the Share is defined and rewritten on any change. Removing a Share or a line deletes
  its files (best effort).

### Copies follow publishes (Edge Apps too)

Every copy, an Edge App's included, has a **standing Wake**, as a Spout does: whenever it is idle it adds local demand
at its Source's visible freshness. That demand is never sent upstream, and it is ignored unless the Source is fresher
than the copy (`engine._local_demand`). So a copy runs after every Source Run, while the Catchment is necessarily
awake, and the sleep check holds the Catchment until the delivery has landed (`sleep.py`: queued and running copies).

Before this, a copy ran only when demand reached it: an Edge App saw new Source data only through its own Refreshes
and Taps, even when the Source had run for someone else. On the Catchment the same App reads the newest published
data, so the two behaved differently.

Refreshes and Taps on an Edge App still pass through the copy to its Source, so they keep their meaning: asking for
fresher data than exists.

**No windows on copies.** A windowed Spout is stamped with its window's end, which runs ahead of the data it holds.
A copy's freshness is what its consumers read positions against, so a stamp ahead of the data would make an
incremental consumer skip the parts published between the delivery and the window's end. A copy is always stamped
with its Source's freshness. A source that wants fewer deliveries windows its own Ponds; requests are bounded by
`fresh_within`.

### Requests (opt-in)

With `--requests --fresh-within D`, the Share takes Refresh requests. `add` prints a Share key once (`share_...`,
stored as a hash, `rotate` mints another). A request is

```
POST /api/shares/{share}/refresh    Authorization: Bearer {share key}     {"pond", "major", "at"}
```

guarded by `auth.share` (the Share's key, or a demand or full key). The policy is a Tap's, with the consumer's own
freshness: the copy is asked for `min(at, now - fresh_within)`, as a Refresh (`add_demand(from_refresh=True)`), so it
propagates up the source's pipeline and stops at any Pond already that fresh. A copy already that fresh answers at
once. Windows on the copy bound it further. A request for fresher than the bound allows now is kept
(`edge_share_line.deferred_at`) and asked for at `at + fresh_within` (a sleep-readiness wake), so the consumer isn't
left waiting on nothing. The answer is `{"requested": f | null, "freshness": f | null, "deferred": due | null}`.

## Consumer side: the Edge Duct

```
duckstring catchment duct edge NAME STORAGE [--request URL --key REF] [--sync]
```

`STORAGE` is the Share's location (`s3://bucket/edge/shares/{share}`, credentials as `${env:}`/`${secret:}`
references in the query, as for an Edge). `--request` is the base URL requests go to (the source Catchment, or on
Cloud the site's relay) and `--key` a reference to the key that goes with it. The other duct commands (`add`,
`remove`, `sync`, `ls`, `destroy`) take the Edge Duct's name; `sync` draws every line `share.json` lists.

- Stored as a `duct` row with `kind = 'edge'` (migration `047`): `remote_url` holds the storage URI, plus
  `request_url` and `request_key`. Each drawn line is a Pond Draw, as for any Duct.
- **Observing.** The poller reads each line's `freshness.json` into the Draw (`observe_remote`), as it reads an
  upstream's `/api/status` for a Catchment Duct. It does so every `EDGE_WAIT_POLL_S` (10 s; storage has no long-poll
  to hold) while a Draw from that Duct has demand its freshness doesn't meet, and otherwise every `EDGE_IDLE_POLL_S` (5 minutes) or when told to
  (`POST /api/duct/{name}/check`, full: what an object-store event or Cloud's site calls).
- **Landing** (`edge/share.land`): read the line's sidecar first, list its files, fetch every file not already landed
  (a ledger of landed names and sizes, `_duckstring_landed.json`, so a file the consumer has pruned isn't fetched
  again), write the sidecar last. A file that vanishes mid-landing (the source removed it after the copy's grace
  period) restarts the landing from the newer sidecar, up to three times. Superseded files are collected by
  `_prune_draw_versions`, as for any Draw. Trickle tables stay incremental: only new parts travel.
- **Freshness** is the source's: the Draw's freshness is the Share's, so the parts' `_duckstring_f` stamps and the
  consumer's read positions agree. A source that publishes on a cadence declares a window, which makes its freshness
  "fresh until the window's end", so a consumer's later Refresh within the window is met.
- **Requests.** When a Draw from an Edge Duct with `--request` has demand its freshness doesn't meet, the poller sends
  it once per distinct demand (as for a Catchment Duct), then keeps checking `freshness.json` every 10 s until it
  arrives. Without `--request`, demand waits for the Share to catch up.
- **Sleep.** An Edge Duct holds nothing open, so it never keeps the Catchment awake (only Catchment Ducts count), and
  demand waiting only on an Edge Draw doesn't either (`sleep.py`: a Pond whose unmet demand rests only on Edge
  Draws). On Cloud the site wakes the consumer when a Share it waits on is delivered.

## Telling consumers

- **Open source**: the consumer reads `freshness.json`, one small object, never the source. While a Draw waits it
  reads it every 10 s; otherwise every 5 minutes. For a prompt reaction without polling, an object
  store's write events (S3 to SQS, GCS to Pub/Sub, R2 to Queues) can call `/api/duct/{name}/check`; wiring that is
  the operator's.
- **Cloud**: the site relays requests (waking the source) and, when the source reports a delivery, wakes the waiting
  consumers and calls their `check`. See Cloud's plan.

## Costs

- Source: one delivery per Source Run (only changed files travel), storage of the Share, and the compute of any
  requests it accepts.
- Consumer: its own Catchment's time to read and land, and its copy.
- Reads of the Share don't involve the source at all.

## Not in this plan

- Selling data or moving credit between Organisations.
- Sharing to anything outside Duckstring (an Edge App's job).
- A source's failure state in the Share: its freshness simply stops advancing.

## Tests

`tests/test_edge_shares.py`: a copy follows a Source Run nobody asked it for (Edge App and Share); a windowed copy
delivers once per window; Share definition, layout and removal; a request with and without the key, under
`fresh_within`; an Edge Duct observes, lands incrementally, survives a removed file, forwards demand, and holds no
sleep.
