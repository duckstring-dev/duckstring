"""Shares (plans/shares.md): a source Catchment's named sets of Pond lines, kept in a store for other Catchments to
draw through Share Ducts, and the requests those Catchments send for fresher data."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ...keys import split_pond_key
from .. import auth

router = APIRouter()


def _driver(request: Request):
    return request.app.state.driver


class _ShareBody(BaseModel):
    name: str
    lines: list[str]                       # "name@major" (or "name": its highest deployed major)
    store: str | None = None               # where it lives (default: the share_store setting plus /{name})
    edge: str | None = None                # the Edge it is offered on (an Edge Share)
    keep_s: float | None = None            # how long the store keeps a file the source dropped (default 1 h)
    fresh_within_s: float | None = None    # set: the Share takes Refresh requests, no fresher than this


@router.get("/shares", dependencies=[auth.read])
def list_shares(request: Request):
    """The Shares, with their lines and each copy's freshness. Keys are never listed."""
    return {"shares": _driver(request).list_shares()}


@router.post("/shares", dependencies=[auth.full])
def upsert_share(request: Request, body: _ShareBody):
    """Define (or redefine) a Share. A Share that takes requests answers its key once, when it first has one."""
    driver = _driver(request)
    lines = []
    for spec in body.lines:
        spec = spec.strip()
        if "@" in spec:
            name, major = split_pond_key(spec)
        else:  # a bare name: its highest deployed major
            try:
                name, major = split_pond_key(driver.resolve(spec))
            except KeyError:
                raise HTTPException(status_code=422,
                                    detail=f"{spec!r} isn't deployed here: name its major ({spec}@MAJOR)") from None
        lines.append((name, major))
    fresh = timedelta(seconds=body.fresh_within_s) if body.fresh_within_s is not None else None
    keep = timedelta(seconds=body.keep_s) if body.keep_s is not None else None
    try:
        share, key = driver.add_share(body.name, lines, store=body.store, edge=body.edge or None, keep=keep,
                                      fresh_within=fresh)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"share": share, "key": key}


@router.delete("/shares/{share}", dependencies=[auth.full])
def delete_share(request: Request, share: str):
    """Remove a Share: its copies stop, and its files are deleted from its store (and its Edge location)."""
    try:
        _driver(request).remove_share(share)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no Share {share!r}") from None
    return {"ok": True}


@router.post("/shares/{share}/rotate", dependencies=[auth.full])
def rotate_share(request: Request, share: str):
    """A new key for a Share that takes requests; the old one stops working at once."""
    try:
        return {"key": _driver(request).rotate_share_key(share)}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no Share {share!r}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


class _RequestBody(BaseModel):
    pond: str
    major: int
    at: datetime | None = None   # the consumer's request: data at least this fresh (default now)


@router.post("/shares/{share}/refresh", dependencies=[auth.share])
def share_refresh(request: Request, share: str, body: _RequestBody):
    """A consumer's request for fresher data on a Share's line, bounded by the Share's ``fresh_within``. Answers
    ``{requested, freshness, deferred}``: the freshness asked of the line (``null`` when it is already that
    fresh), and when a part the bound held back will be asked for."""
    try:
        return _driver(request).share_request(share, body.pond, body.major, body.at)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0])) from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
