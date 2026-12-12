"""Consumer-side duct management: register conduits into upstream Catchments and choose which of
their Ponds to draw. Each drawn Pond becomes a local Pond Draw (real identity rows, ``is_draw=1``).

A duct carries the upstream's URL + auth headers (forwarded from the CLI's registration on
``duct create``). The poller (see ``app.py``) uses them to dial the upstream; the auth is never
returned to a client (``list_ducts`` redacts it).

A Share Duct (``kind: share``, plans/shares.md) draws from a Share: its ``remote_url`` is the Share's store URI,
read directly, and its ``via_url`` an optional nearer store holding a replica; it holds no connection to the source
Catchment.
"""

from __future__ import annotations

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import auth

router = APIRouter()


def _driver(request: Request):
    return request.app.state.driver


class _CreateDuctBody(BaseModel):
    origin: str
    remote_url: str
    auth_headers: dict[str, str] | None = None
    upstream_id: str | None = None
    kind: str = "catchment"           # "share": remote_url is a Share's store URI
    via_url: str | None = None        # a Share Duct's nearer store, holding its replica of the Share
    request_url: str | None = None    # a Share Duct's address for requests (the source Catchment, or a relay)
    request_key: str | None = None    # the ${secret:}/${env:} reference sent with them


@router.post("/duct", dependencies=[auth.full])
def create_duct(body: _CreateDuctBody, request: Request):
    """Register (or update) a conduit from an upstream Catchment, or from a Share."""
    try:
        _driver(request).create_duct(
            body.origin, body.remote_url.rstrip("/"), body.auth_headers, body.upstream_id, kind=body.kind,
            via_url=body.via_url, request_url=body.request_url, request_key=body.request_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"ok": True}


@router.post("/duct/{origin}/check", dependencies=[auth.full])
def check_duct(origin: str, request: Request):
    """Read a Share Duct's Share now rather than at its next idle check: for a notification that the Share has
    been delivered (an object store's write event, or a hosting platform)."""
    if not _driver(request).check_duct(origin):
        raise HTTPException(status_code=404, detail=f"No duct from '{origin}'")
    return {"ok": True}


@router.get("/duct", dependencies=[auth.full])
def list_ducts(request: Request):
    return {"ducts": _driver(request).list_ducts()}


@router.delete("/duct/{origin}", dependencies=[auth.full])
def destroy_duct(origin: str, request: Request):
    if not _driver(request).destroy_duct(origin):
        raise HTTPException(status_code=404, detail=f"No duct from '{origin}'")
    return {"ok": True}


def _upstream_version(driver, origin: str, pond: str, major: int) -> str | None:
    """The upstream's deployed version of ``pond@major``, so a new Draw's version is right from the start;
    ``None`` when the upstream can't be reached (the poller fills it in later)."""
    target = next((d for d in driver.duct_targets() if d["origin"] == origin), None)
    if target is None:
        return None
    if target.get("kind") == "share":
        from ...shares import line_freshness
        from ...storage import get_storage

        try:
            return (line_freshness(get_storage(target["remote_url"]), pond, major) or {}).get("version")
        except Exception:  # noqa: BLE001 - the poller fills it in later
            return None
    try:
        resp = httpx.get(f"{target['remote_url']}/api/status", headers=target["auth"],
                         timeout=httpx.Timeout(10.0, connect=5.0))
        resp.raise_for_status()
    except httpx.HTTPError:
        return None
    for p in resp.json().get("ponds", []):
        if p.get("name") == pond and p.get("major") == major:
            return p.get("version")
    return None


class _AddPondBody(BaseModel):
    pond: str
    major: int = 1
    incremental: bool = False


@router.post("/duct/{origin}/ponds", dependencies=[auth.full])
def add_pond(origin: str, body: _AddPondBody, request: Request):
    """Draw one upstream Pond over the duct (materialises a Pond Draw)."""
    driver = _driver(request)
    try:
        version = _upstream_version(driver, origin, body.pond, body.major)
        driver.add_duct_pond(origin, body.pond, body.major, body.incremental, version=version)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0])) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True}


@router.delete("/duct/{origin}/ponds/{pond}", dependencies=[auth.full])
def remove_pond(origin: str, pond: str, request: Request, major: int = 1):
    if not _driver(request).remove_duct_pond(origin, pond, major):
        raise HTTPException(status_code=404, detail=f"'{pond}@{major}' is not drawn from '{origin}'")
    return {"ok": True}


@router.post("/duct/{origin}/sync", dependencies=[auth.full])
async def sync_duct(origin: str, request: Request):
    """Reflect the upstream's current Ponds into this duct — draw every Pond it exposes. Additive:
    Ponds removed upstream are left as Draws until removed explicitly."""
    driver = _driver(request)
    target = next((d for d in driver.duct_targets() if d["origin"] == origin), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"No duct from '{origin}'")
    if target.get("kind") == "share":
        return _sync_share(driver, origin, target)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
            resp = await client.get(f"{target['remote_url']}/api/status", headers=target["auth"])
            resp.raise_for_status()
            ponds = resp.json().get("ponds", [])
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach upstream '{origin}': {exc}") from exc

    added = []
    for p in ponds:
        try:
            driver.add_duct_pond(origin, p["name"], p["major"], version=p.get("version"))
            added.append(f"{p['name']}@{p['major']}")
        except ValueError:
            continue  # a local Pond of that name@major already exists — skip it
    return {"ok": True, "added": added}


def _sync_share(driver, origin: str, target: dict) -> dict:
    """Draw every line a Share's ``share.json`` lists."""
    from ...keys import split_pond_key
    from ...shares import line_freshness, manifest
    from ...storage import get_storage

    try:
        share = get_storage(target["remote_url"])
        found = manifest(share)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Could not read the Share '{origin}': {exc}") from None
    if found is None:
        raise HTTPException(status_code=502, detail=f"'{origin}' holds no Share (no share.json)")
    added = []
    for line in found.get("lines") or []:
        name, major = split_pond_key(line)
        try:
            version = (line_freshness(share, name, major) or {}).get("version")
        except Exception:  # noqa: BLE001
            version = None
        try:
            driver.add_duct_pond(origin, name, major, version=version)
            added.append(line)
        except ValueError:
            continue  # a local Pond of that name@major already exists: skip it
    return {"ok": True, "added": added}
