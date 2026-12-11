# Sleep readiness

Built 2026-12-09 on branch `edge-storage`, from the cloud plan's "Towards the product" (`demo-deployment.md`): a
host that stops an idle Catchment (a sleeping micro VM, a platform scaling to zero) needs to know whether stopping
now would cut work short, and when to start it again with no request at the door. Requests are measured only at the
door (the host's proxy), so the Catchment answers only for the work it does on its own.

## The route

`GET /api/catchment/sleep` (read; `catchment/sleep.py` `readiness`):

```json
{"can_sleep": false, "now": "...", "wake_at": "..." | null,
 "busy": [{"reason": "run", "detail": "Runs are in flight", "ponds": ["sales@1"], "until": "..."?}],
 "wakes": [{"at": "...", "reason": "refresh", "pond": "reports@1", "detail": "Daily at 06:00"}]}
```

`can_sleep` = nothing in `busy` and no wake due now. `wake_at` = the earliest of `wakes` (at most 50 listed).

**Busy** (stopping would cut it short or stop it working):

| reason | when |
|---|---|
| `run` | a Pond has a Run in flight (`engine._in_flight`) |
| `demand` | a Pond, not failed, killed or blocked, has a request newer than its last start |
| `dispatch` | `pending_begin_runs` not yet drained |
| `delivery` | Spout jobs or Edge copies queued (`_pending_egress`, `_pending_copies`) or copy tasks running |
| `alerts` | `alert_delivery` rows still `pending` |
| `ducts` | any Duct (the poller asks its origin on a timer) |
| `ducks` | a Duck the launcher reports running (Draws, Spouts, Apps and copies have none) |
| `pools` | a Pool machine up |
| `migration`, `move` | a data-root migration, or a Records/Media move |
| `edges` | an App being published to its Edges mid-deploy |
| `continuous` | a continuous Refresh |
| `app` | an App instance on this Catchment: `until` = when it stops for idleness, absent when serving or kept running (`idle_timeout = "0"`) |

**Wakes**: each recurring Refresh's `refresh_next_due`; each windowed Inlet's or Spout's next boundary; each
freshness alert channel's `end_f + stale` for a Pond not yet stale; the next re-notify bucket for a Pond still stale
or failed on a channel with `renotify_ms`.

A restarted Catchment picks everything up from its database (`reload`, `resume_incomplete`, held demand re-sent), so
stopping between wakes loses nothing. A Duck still running when the host stops anyway finishes from its ledger and
replays its events when the Catchment is back.

## Not here

- The host's side (when to ask, how long to stay up after the last request, starting at `wake_at`) is Cloud's.
- No "draining" mode: a host that wants to stop asks until `can_sleep`, and new requests at its door wait for it.

Tests: `tests/test_sleep.py`.
