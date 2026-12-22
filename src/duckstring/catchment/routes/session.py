"""The web UI's sign-in: the key goes into httponly cookies, so no script on the origin can read it.

``POST /api/session`` checks a key and sets two cookies: ``duckstring_session`` for the API (no ``Path``, so the
browser scopes it to this route's directory, the API's own path wherever the Catchment is mounted) and the App
gate's ``duckstring_key`` (``/apps/``, as the App sign-in form sets it), so opening an App needs no second sign-in.
``DELETE /api/session`` clears both. Both need ``x-duckstring-ui``, so a page on another site can't sign a browser
in or out. See ``auth.SESSION_COOKIE`` for what a request needs to use the cookie.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from .. import auth
from ..app_proxy import COOKIE as APP_COOKIE

router = APIRouter()

SESSION_MAX_AGE_S = 365 * 24 * 3600  # as long-lived as the key was in localStorage, within browsers' 400-day cap


class SignIn(BaseModel):
    key: str


def _from_ui(request: Request) -> None:
    if not auth.ui_request(request):
        raise HTTPException(status_code=403, detail="sign in from the Catchment's web UI")


@router.post("/session")
def sign_in(body: SignIn, request: Request, response: Response):
    _from_ui(request)
    state = request.app.state
    db, api_key = getattr(state, "db", None), getattr(state, "api_key", None)
    if not auth.auth_configured(db, api_key):
        return {"access_level": "full"}  # an open Catchment: nothing to keep
    level = auth.level_for_key(db, api_key, body.key.strip())
    if level is None:
        raise HTTPException(status_code=401, detail="Invalid API key")
    secure = request.url.scheme == "https"
    response.set_cookie(auth.SESSION_COOKIE, body.key.strip(), path=None, max_age=SESSION_MAX_AGE_S, httponly=True,
                        samesite="strict", secure=secure)
    response.set_cookie(APP_COOKIE, body.key.strip(), path="/apps/", max_age=SESSION_MAX_AGE_S, httponly=True,
                        samesite="lax", secure=secure)
    return {"access_level": auth.LEVEL_TO_NAME[level]}


@router.delete("/session")
def sign_out(request: Request, response: Response):
    _from_ui(request)
    secure = request.url.scheme == "https"
    response.delete_cookie(auth.SESSION_COOKIE, path=None, httponly=True, samesite="strict", secure=secure)
    response.delete_cookie(APP_COOKIE, path="/apps/", httponly=True, samesite="lax", secure=secure)
    return {"ok": True}
