"""Access levels & API-key auth for the Catchment.

The single-key model is split into a **total-ordered** ladder — ``read ⊂ demand ⊂ full`` — so the
authorization check stays one integer comparison:

- **read** — read & query data only (no ducts, no demand).
- **demand** — read + create demand (refresh now, recurring Refreshes) + connect a downstream duct.
- **full** — everything: deploy, the control verbs, windows, ducts, key rotation.

Besides the ladder, a **Tap** key (plans/taps.md) is a principal of its own: it names one Tap on one Pond line,
can query only that Tap's tables, and its queries may send that Pond a Refresh. It is accepted only on the
routes guarded by ``read_or_tap`` (the query routes) and refused (403) everywhere else. Tap keys are recognised
in open mode too, since what they add is the Refresh, not access.

Each route declares a *minimum* level via the ready-made dependencies ``read`` / ``demand`` / ``full``
(or ``duck`` for the internal worker channel). A request's level is the matched key's level. Routes are
**fail-closed**: :func:`audit_routes` runs at app construction and raises if any ``/api`` route (bar the
public allowlist and the duck channel) carries no level guard — a new route added without classification
fails to boot rather than leaking.

The three user keys are stored as **hashes** in ``catchment_key`` (the plaintext is printed once at
generation). The Duck's internal dial-back channel uses a **separate** token (:func:`ensure_duck_token`,
persisted in ``catchment_meta`` so a Duck surviving a Catchment restart keeps authenticating) — decoupled
from the user keys so rerolling a user key never disrupts running Ducks and no subprocess carries a
full-access user key. Backward compatibility: a single ``api_key`` (``--key`` / ``DUCKSTRING_API_KEY``)
still works and means **full**.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from dataclasses import dataclass
from enum import IntEnum
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request

from ..trickle_io import first_row
from .db import locked

# Routes that need no credential at all (parity with the old open `/api/health`). `/api/session` checks the key it
# is given itself.
PUBLIC_PATHS = {"/api/health", "/api/session"}

# The web UI's sign-in (routes/session.py): an httponly cookie holding the key, scoped to the API's own path, so no
# script on the origin can read it (an App's included: Apps share the UI's origin). A request may use it only with
# UI_HEADER (which a cross-site form can't send) and not from a page under /apps/. Neither stops an App's script on
# this origin from calling the API while someone is signed in; they keep the key from leaving the browser and stop
# casual use (the author's call, 2026-12-17: separate origins are the only real boundary, left to the host).
SESSION_COOKIE = "duckstring_session"
UI_HEADER = "x-duckstring-ui"


class Level(IntEnum):
    READ = 1
    DEMAND = 2
    FULL = 3


NAME_TO_LEVEL = {"read": Level.READ, "demand": Level.DEMAND, "full": Level.FULL}
LEVEL_TO_NAME = {v: k for k, v in NAME_TO_LEVEL.items()}


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


# ─── Generation / persistence ────────────────────────────────────────────────


def generate(con: sqlite3.Connection, levels: list[str] | None = None) -> dict[str, str]:
    """Mint fresh keys for ``levels`` (default all three), store their hashes, return the plaintext
    once. Used both for initial generation and for rerolling a subset (``rotate-keys``)."""
    chosen = levels if levels is not None else list(NAME_TO_LEVEL)
    bad = [lvl for lvl in chosen if lvl not in NAME_TO_LEVEL]
    if bad:
        raise ValueError(f"unknown level(s): {', '.join(bad)} — use read/demand/full")
    out: dict[str, str] = {}
    with locked(con):
        for lvl in chosen:
            key = secrets.token_urlsafe(24)
            con.execute(
                "INSERT INTO catchment_key (level, hash) VALUES (?, ?) "
                "ON CONFLICT(level) DO UPDATE SET hash = excluded.hash",
                (lvl, hash_key(key)),
            )
            out[lvl] = key
        con.commit()
        _forget_key_hashes(con)
    return out


def ensure_duck_token(con: sqlite3.Connection) -> str:
    """Mint the internal Duck dial-back token once (persisted in ``catchment_meta``), then return it.
    Stable across restarts so a Duck that outlived the Catchment keeps authenticating."""
    row = first_row(con.execute("SELECT value FROM catchment_meta WHERE key = 'duck_token'"))
    if row is not None:
        return row[0]
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO catchment_meta (key, value) VALUES ('duck_token', ?)", (token,))
    con.commit()
    return token


_KEY_CACHE = "_duckstring_key_hashes"


def key_hashes(con: sqlite3.Connection) -> dict[str, str]:
    """The stored ``{level: hash}`` of the tiered keys (empty when none were made)."""
    return _key_hashes(con)


def _key_hashes(con: sqlite3.Connection) -> dict[str, str]:
    """``{level: hash}``, cached on the Catchment's connection (``db.Connection``) and dropped by
    :func:`generate`, so a request normally needs no query: auth runs on every request, and the shared
    connection is serialised by one lock with the Driver."""
    cached = getattr(con, _KEY_CACHE, None)
    if cached is not None:
        return cached
    with locked(con):
        hashes = {level: khash for level, khash in con.execute("SELECT level, hash FROM catchment_key")}
    try:
        setattr(con, _KEY_CACHE, hashes)
    except AttributeError:  # a plain sqlite3 connection takes no attributes: query each time
        pass
    return hashes


def _forget_key_hashes(con: sqlite3.Connection) -> None:
    try:
        setattr(con, _KEY_CACHE, None)
    except AttributeError:
        pass


def auth_configured(con: sqlite3.Connection | None, api_key: str | None) -> bool:
    """Whether any user credential gates this Catchment. When False the Catchment is fully open (the
    bare, no-auth mode) — get_principal grants full and the duck channel is ungated. A missing db
    (a minimally-constructed app) is treated as unconfigured/open."""
    if api_key:
        return True
    if con is None:
        return False
    return bool(_key_hashes(con))


# ─── Request-time resolution ─────────────────────────────────────────────────


@dataclass(frozen=True)
class TapScope:
    """The Tap a key belongs to: its Pond line (a pond key) and its name."""
    pond: str
    name: str


@dataclass
class Principal:
    level: Level | None  # the access level of a user credential (None = unauthenticated)
    is_duck: bool        # the internal worker token (only valid on the duck channel)
    tap: TapScope | None = None  # a Tap's key: queries only that Tap's tables (level is None)


def tap_for_key(driver, supplied: str) -> TapScope | None:
    """The Tap a raw key belongs to, if any (the Driver holds the Taps' key hashes in memory)."""
    if not supplied or driver is None:
        return None
    lookup = getattr(driver, "tap_for_hash", None)
    return lookup(hash_key(supplied)) if lookup is not None else None


def _extract_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    supplied = auth[7:] if auth.lower().startswith("bearer ") else ""
    return supplied or request.headers.get("x-duck-token", "")


def ui_request(request: Request) -> bool:
    """Whether a request may use the UI's session cookie: it carries UI_HEADER and wasn't sent from an App's page."""
    if request.headers.get(UI_HEADER) != "1":
        return False
    referer = urlsplit(request.headers.get("referer", "")).path
    return not referer.startswith("/apps/")


def _session_key(request: Request) -> str:
    cookie = request.cookies.get(SESSION_COOKIE, "")
    return cookie if cookie and ui_request(request) else ""


def by_session(request: Request) -> bool:
    """Whether the request signed in with the UI's session cookie (no other credential), on a Catchment with keys."""
    state = request.app.state
    return (not _extract_token(request) and bool(_session_key(request))
            and auth_configured(getattr(state, "db", None), getattr(state, "api_key", None)))


def get_principal(request: Request) -> Principal:
    """Resolve the caller from the request headers + the Catchment's keys. Cached per request by
    FastAPI (the level guards depend on it), so the key lookup runs once."""
    state = request.app.state
    con: sqlite3.Connection | None = getattr(state, "db", None)
    api_key: str | None = getattr(state, "api_key", None)
    duck_token: str | None = getattr(state, "duck_token", None)
    supplied = _extract_token(request) or _session_key(request)

    if duck_token and supplied and secrets.compare_digest(supplied, duck_token):
        return Principal(level=None, is_duck=True)

    tap = tap_for_key(getattr(state, "driver", None), supplied)
    if tap is not None:
        return Principal(level=None, is_duck=False, tap=tap)

    if not auth_configured(con, api_key):
        return Principal(level=Level.FULL, is_duck=False)  # open mode — no credential required

    if supplied:
        if con is not None:
            supplied_hash = hash_key(supplied)
            for level, khash in _key_hashes(con).items():
                if secrets.compare_digest(khash, supplied_hash):
                    return Principal(level=NAME_TO_LEVEL[level], is_duck=False)
        if api_key and secrets.compare_digest(supplied, api_key):
            return Principal(level=Level.FULL, is_duck=False)

    return Principal(level=None, is_duck=False)


def principal_for_key(driver, api_key: str | None, supplied: str) -> Principal | None:
    """The principal for a raw key on a non-HTTP front door (the pg / Flight wires): a Tap, else the key's
    access level (open mode → FULL). None for a bad or absent key."""
    tap = tap_for_key(driver, supplied)
    if tap is not None:
        return Principal(level=None, is_duck=False, tap=tap)
    level = level_for_key(getattr(driver, "db", None), api_key, supplied)
    return Principal(level=level, is_duck=False) if level is not None else None


def level_for_key(con: sqlite3.Connection | None, api_key: str | None, supplied: str) -> Level | None:
    """The access :class:`Level` for a raw key — the reusable core of :func:`get_principal`, for
    non-HTTP front doors (the pg / Flight wire servers, where the key arrives as a password). Open mode
    (no keys configured) → FULL; a bad/absent key → None."""
    if not auth_configured(con, api_key):
        return Level.FULL
    if supplied:
        if con is not None:
            h = hash_key(supplied)
            for level, khash in _key_hashes(con).items():
                if secrets.compare_digest(khash, h):
                    return NAME_TO_LEVEL[level]
        if api_key and secrets.compare_digest(supplied, api_key):
            return Level.FULL
    return None


# ─── Route guards (declared on each route as `dependencies=[...]`) ────────────


def _level_guard(required: Level, allow_tap: bool = False):
    def dep(principal: Principal = Depends(get_principal)) -> Principal:
        if principal.is_duck:  # the worker token is for the duck channel only
            raise HTTPException(status_code=403, detail="endpoint not available to the worker token")
        if principal.tap is not None:
            if allow_tap:
                return principal
            raise HTTPException(status_code=403, detail="a Tap's key can only query its Tap")
        if principal.level is None:
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
        if principal.level < required:
            raise HTTPException(status_code=403, detail=f"requires {LEVEL_TO_NAME[required]} access")
        return principal

    dep._duckstring_level = required  # type: ignore[attr-defined]  # marker for audit_routes
    return Depends(dep)


def duck_allowed(conn) -> bool:
    """The Duck channel's check for a connection a guard can't take (the App tunnel's WebSocket)."""
    state = conn.app.state
    if not auth_configured(getattr(state, "db", None), getattr(state, "api_key", None)):
        return True
    token = getattr(state, "duck_token", None)
    supplied = _extract_token(conn)
    return bool(token and supplied and secrets.compare_digest(supplied, token))


def _duck_guard():
    def dep(request: Request) -> None:
        state = request.app.state
        if not auth_configured(getattr(state, "db", None), getattr(state, "api_key", None)):
            return  # open mode — the duck channel is ungated, like the rest of the API
        token = getattr(state, "duck_token", None)
        supplied = _extract_token(request)
        if not (token and supplied and secrets.compare_digest(supplied, token)):
            raise HTTPException(status_code=401, detail="Invalid or missing worker token")

    dep._duckstring_level = "duck"  # type: ignore[attr-defined]
    return Depends(dep)


def _edge_guard():
    """The routes an Edge calls (plans/edge-apps.md): its own token, the resolved reference the Catchment holds for
    the Edge named in the path, or a full key. An Edge's token is known nowhere else, so it opens nothing else."""

    def dep(request: Request, name: str) -> None:
        supplied = _extract_token(request)
        driver = getattr(request.app.state, "driver", None)
        if supplied and driver is not None and driver.edge_token_matches(name, supplied):
            return
        principal = get_principal(request)
        if principal.is_duck or principal.tap is not None:
            raise HTTPException(status_code=403, detail="endpoint not available to this key")
        if principal.level is None:
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
        if principal.level < Level.FULL:
            raise HTTPException(status_code=403, detail="requires the Edge's token or full access")

    dep._duckstring_level = "edge"  # type: ignore[attr-defined]
    return Depends(dep)


def _share_guard():
    """A request to a Share (plans/shares.md): the Share's own key, for the Share named in the path, or a
    demand or full key. A Share's key opens nothing else."""

    def dep(request: Request, share: str) -> None:
        supplied = _extract_token(request)
        driver = getattr(request.app.state, "driver", None)
        if supplied and driver is not None and driver.share_key_matches(share, supplied):
            return
        principal = get_principal(request)
        if principal.is_duck or principal.tap is not None:
            raise HTTPException(status_code=403, detail="endpoint not available to this key")
        if principal.level is None:
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
        if principal.level < Level.DEMAND:
            raise HTTPException(status_code=403, detail="requires the Share's key or demand access")

    dep._duckstring_level = "share"  # type: ignore[attr-defined]
    return Depends(dep)


# Ready-made guards: `dependencies=[auth.read]` etc.
read = _level_guard(Level.READ)
demand = _level_guard(Level.DEMAND)
full = _level_guard(Level.FULL)
read_or_tap = _level_guard(Level.READ, allow_tap=True)  # the query routes: a read key or a Tap's key
duck = _duck_guard()
edge = _edge_guard()  # an Edge's report and state routes
share = _share_guard()  # a request to a Share, with its key


def _has_level_guard(dependant) -> bool:
    if getattr(dependant.call, "_duckstring_level", None) is not None:
        return True
    return any(_has_level_guard(sub) for sub in dependant.dependencies)


def audit_routes(app) -> None:
    """Fail-closed: every ``/api`` route (bar the public allowlist and the duck channel) must carry a
    level guard. Raise at construction if one doesn't — so a route added without classification can't
    silently ship open."""
    from fastapi.routing import APIRoute

    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api"):
            continue
        if route.path in PUBLIC_PATHS:
            continue
        if not _has_level_guard(route.dependant):
            raise RuntimeError(
                f"route {sorted(route.methods)} {route.path} has no access-level guard — "
                "add `dependencies=[auth.read|demand|full|duck]` (see catchment/auth.py)"
            )
