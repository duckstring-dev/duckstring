"""Forwarding requests to Apps (plans/apps.md), mounted at ``/apps`` beside the API.

``/apps/{name}/v{major}/...`` reaches that major line of the App; ``/apps/{name}/...`` redirects to the App's
served major (``pond promote`` moves it). Requests arrive at the App with that base path (``DUCKSTRING_APP_PATH``)
removed and named in ``X-Forwarded-Prefix``, or with ``[app] strip_path = false``, unchanged. Files under the
App's ``static`` directory are served by the Catchment itself; anything else goes to the App's process, started on
demand by the :class:`AppSupervisor`. WebSocket connections are forwarded too.

Access is the Catchment's own gate: open when the Catchment has no keys (or a hosting platform gates it), else a
read-level key, as a bearer token or the ``duckstring_key`` cookie the sign-in form sets. The key is removed
before the request reaches the App.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import re
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Form, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from ..app import MEDIA_LINK_PATH, SPLASH_PATH, base_path, media_link_signature, static_file
from ..keys import pond_key
from . import auth
from .app_supervisor import AppUnavailable

router = APIRouter()

COOKIE = "duckstring_key"
LOAD_HEADER = "x-duckstring-load"  # an App reporting its own load (plans/app-scaling.md), stripped here
# Hop-by-hop headers (RFC 9110 §7.6.1), never forwarded either way.
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te",
        "trailer", "transfer-encoding", "upgrade"}
_MAJOR = re.compile(r"v(\d+)(?:/(.*))?", re.S)


# ─── access ────────────────────────────────────────────────────────────────────


def _bearer(conn) -> str:
    value = conn.headers.get("authorization", "")
    return value[7:] if value.lower().startswith("bearer ") else ""


def _allowed(conn) -> tuple[bool, bool]:
    """(may this request reach an App, did it authenticate with a bearer token to strip)."""
    level, strip = _level(conn)
    return level is not None, strip


def _level(conn):
    """(the access level the request signed in with, None when it didn't; whether to strip its bearer token). An
    open Catchment grants full."""
    state = conn.app.state
    con = getattr(state, "db", None)
    api_key = getattr(state, "api_key", None)
    if not auth.auth_configured(con, api_key):
        return auth.Level.FULL, False
    bearer = _bearer(conn)
    if bearer:
        level = auth.level_for_key(con, api_key, bearer)
        if level is not None:
            return level, True
    cookie = conn.cookies.get(COOKIE, "")
    return (auth.level_for_key(con, api_key, cookie) if cookie else None), False


def _line_gate(conn, name: str, major: int, below: str) -> Response | None:
    """An App with Records or Media (app_lifecycle.py): while it is being promoted it answers 503; a retired line
    redirects to the live one; a trial is for Manage access only. None: carry on."""
    driver = conn.app.state.driver
    lifecycle = getattr(driver, "lifecycle", None)
    if lifecycle is None:
        return None
    if lifecycle.cutting_over(name):
        return Response("the App is being upgraded; try again in a moment\n", status_code=503,
                        media_type="text/plain", headers={"Retry-After": str(5)})
    moves = getattr(driver, "moves", None)
    view = driver.app_view(pond_key(name, major))
    if moves is not None and view is not None and moves.blocks(view["app"]):
        return Response("the App's data is being moved; try again in a moment\n", status_code=503,
                        media_type="text/plain", headers={"Retry-After": str(15)})
    state = lifecycle.state(name, major)
    if state == "retired":
        live = driver.app_major(name)
        if live is None or live == major:
            return Response("this major of the App is retired\n", status_code=410, media_type="text/plain")
        query = f"?{conn.url.query}" if getattr(conn, "url", None) is not None and conn.url.query else ""
        return RedirectResponse(f"/apps/{quote(name)}/v{live}/{below}{query}", status_code=307)
    if state == "trial":
        level, _ = _level(conn)
        if level is None or level < auth.Level.FULL:
            return Response("this major of the App is a trial: Manage access only\n", status_code=403,
                            media_type="text/plain")
    return None


_SIGN_IN = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Sign in</title><style>body{{font:16px system-ui,sans-serif;max-width:24rem;margin:15vh auto;padding:0 16px}}
input{{width:100%;box-sizing:border-box;padding:.5rem;margin:.5rem 0;font:inherit}}button{{padding:.5rem 1rem;font:inherit}}
.err{{color:#b00020}}</style></head><body><h1>Sign in</h1>
<p>This App is served by a Duckstring Catchment. Enter an API key with read access.</p>{error}
<form method="post" action="/apps/_signin"><input type="hidden" name="next" value="{next}">
<input type="password" name="key" autocomplete="current-password" placeholder="API key" autofocus required>
<button type="submit">Sign in</button></form></body></html>"""


def _sign_in_page(next_url: str, error: str = "", status: int = 401) -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(_SIGN_IN.format(next=html.escape(next_url, quote=True), error=err), status_code=status)


@router.post("/apps/_signin")
async def sign_in(request: Request, key: str = Form(""), next: str = Form("/apps/")):
    target = next if next.startswith("/apps/") and not next.startswith("//") else "/apps/"
    state = request.app.state
    if auth.level_for_key(getattr(state, "db", None), getattr(state, "api_key", None), key) is None:
        return _sign_in_page(target, "That key isn't valid here.")
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(COOKIE, key, path="/apps/", httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return response


def _denied(request: Request) -> Response:
    if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return _sign_in_page(target)
    return Response("Invalid or missing API key", status_code=401, media_type="text/plain")


# ─── routing ───────────────────────────────────────────────────────────────────


def _resolve(rest: str) -> tuple[int | None, str | None]:
    """(the major this path names, the rest of the path below it). ``(None, None)`` for a bare path."""
    m = _MAJOR.fullmatch(rest)
    if m is None:
        return None, None
    return int(m.group(1)), m.group(2)


def _on_edge(request: Request, view: dict, below: str) -> Response | None:
    """An App its Edge runs (plans/edge-apps.md): the Catchment starts no instance of it. A request is redirected to
    the Edge's address when it has one elsewhere, and is otherwise refused naming the Edge."""
    edge = view.get("edge")
    if edge is None:
        return None
    url = edge.get("url")
    if url and urlsplit(url).netloc != request.headers.get("host", ""):
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"{url}{base_path(view['name'], view['major'])}/{below}{query}", status_code=307)
    return Response(f"the App is served by Edge {edge['name']}\n", status_code=503, media_type="text/plain")


# ─── the loading page ───────────────────────────────────────────────────────────────────────────────────────────
# A page a browser opens (or a frame loads) while no instance of the App is ready starts one and waits a moment; if
# it isn't ready by then the browser gets Duckstring's loading page, which polls the App's SPLASH_PATH and reloads
# once it is. Everything else (an App's own calls, posts, WebSockets) waits for the instance as before. `[app]
# splash = false` turns it off.

SPLASH_GRACE_S = 1.5  # a start quicker than this goes straight to the page, without the loading page's flash
_NOT_A_PAGE = re.compile(r"\.(js|mjs|css|map|png|jpe?g|gif|svg|ico|webp|woff2?|ttf|json|csv|parquet|pdf|zip|txt|xml)$",
                         re.I)
_starts: dict[str, asyncio.Task] = {}  # the latest background start per App, kept until it ends
_SPLASH: str | None = None


def _is_page(request: Request) -> bool:
    return (request.method == "GET" and request.headers.get("sec-fetch-dest") in ("document", "iframe")
            and "text/html" in request.headers.get("accept", "") and not _NOT_A_PAGE.search(request.url.path)
            and request.query_params.get("__ds_raw") != "1")


def _start_in_background(supervisor, key: str) -> asyncio.Task:
    """Start an instance (or find the one starting) without holding a request on it."""
    task = _starts.get(key)
    if task is not None and not task.done():
        return task
    task = asyncio.ensure_future(supervisor.acquire(key))
    task.add_done_callback(lambda t: t.cancelled() or t.exception())  # a failure shows on the reload, not in the log
    _starts[key] = task
    return task


def splash_html(name: str, major: int, *, title: str, subtitle: str, progress: float = 0.3) -> str:
    global _SPLASH
    if _SPLASH is None:
        _SPLASH = (Path(__file__).parent / "splash.html").read_text()
    out = _SPLASH
    for k, v in (("name", name), ("title", title), ("subtitle", subtitle),
                 ("base", base_path(name, major)), ("progress", f"{max(0.0, min(0.95, progress)):.2f}")):
        out = out.replace("{{" + k + "}}", html.escape(v))
    return out


def _splash(name: str, major: int) -> Response:
    return HTMLResponse(splash_html(name, major, title="Waking Up", subtitle=""),
                        status_code=503, headers={"Retry-After": "2", "Cache-Control": "no-store"})


def _splash_status(supervisor, key: str) -> Response:
    """The loading page's poll: whether the App is ready, starting one if nothing is on its way. A start that
    failed answers ready, so the page reloads into the App's own error."""
    headers = {"Cache-Control": "no-store"}
    if supervisor.ready_now(key):
        return JSONResponse({"ready": True}, headers=headers)
    task = _starts.get(key)
    if task is not None and task.done() and (task.cancelled() or task.exception() is not None):
        _starts.pop(key, None)
        return JSONResponse({"ready": True}, headers=headers)
    if not supervisor.starting(key):
        _start_in_background(supervisor, key)
    return JSONResponse({"ready": False, "progress": 0.6, "ceiling": 0.9, "title": "Waking Up", "sub": ""},
                        headers=headers)


def _unavailable(exc: AppUnavailable) -> Response:
    return Response(exc.message + "\n", status_code=exc.status, media_type="text/plain")


@router.api_route("/apps/{name}", methods=["GET", "HEAD"])
async def app_root(name: str):
    return RedirectResponse(f"/apps/{quote(name)}/", status_code=307)


_MEDIA_LINK = re.compile(r"v(\d+)/" + re.escape(MEDIA_LINK_PATH) + r"/(.+)")


def _media_link(request: Request, name: str, major: int, path: str) -> Response:
    """A signed Media link (``duckstring.app.media_link``): the signature is the permission, so no key is asked
    for, and the file comes from the line's Media without reaching the App."""
    import mimetypes

    from .media import MediaError, clean_path

    driver = request.app.state.driver
    try:
        expires = int(request.query_params.get("e", ""))
        rel = clean_path(path)  # the path parameter arrives decoded
    except (ValueError, MediaError):
        return Response("not a Media link\n", status_code=404, media_type="text/plain")
    if expires < time.time():
        return Response("this link has expired\n", status_code=403, media_type="text/plain")
    if driver.app_view(pond_key(name, major)) is None:
        return Response("no such App\n", status_code=404, media_type="text/plain")
    try:
        key = driver.media.link_key(name, major)
    except MediaError:
        return Response("no such App\n", status_code=404, media_type="text/plain")
    if not hmac.compare_digest(request.query_params.get("s", ""), media_link_signature(key, rel, expires)):
        return Response("not a valid link\n", status_code=403, media_type="text/plain")
    try:
        size = driver.media.size(name, major, rel)
    except (FileNotFoundError, MediaError):
        return Response("no such file\n", status_code=404, media_type="text/plain")
    headers = {"Content-Length": str(size), "Cache-Control": f"private, max-age={max(0, int(expires - time.time()))}"}
    kind = mimetypes.guess_type(rel)[0] or "application/octet-stream"
    if request.method == "HEAD":
        return Response(status_code=200, headers=headers, media_type=kind)
    return StreamingResponse(driver.media.read(name, major, rel), headers=headers, media_type=kind)


@router.api_route("/apps/{name}/{rest:path}",
                  methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def forward(request: Request, name: str, rest: str):
    link = _MEDIA_LINK.fullmatch(rest)
    if link is not None and request.method in ("GET", "HEAD"):
        return _media_link(request, name, int(link.group(1)), link.group(2))
    ok, strip_bearer = _allowed(request)
    if not ok:
        return _denied(request)
    driver = request.app.state.driver
    major, below = _resolve(rest)
    if major is None:  # the bare path: follow the served major
        served = driver.app_major(name)
        if served is None or driver.app_view(pond_key(name, served)) is None:
            return Response("no such App\n", status_code=404, media_type="text/plain")
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"/apps/{quote(name)}/v{served}/{rest}{query}", status_code=307)
    if below is None:  # /apps/{name}/v1 → /apps/{name}/v1/
        return RedirectResponse(f"/apps/{quote(name)}/v{major}/", status_code=307)
    gated = _line_gate(request, name, major, below)
    if gated is not None:
        return gated
    key = pond_key(name, major)
    view = driver.app_view(key)
    if view is None:
        return Response("no such App\n", status_code=404, media_type="text/plain")
    elsewhere = _on_edge(request, view, below)
    if elsewhere is not None:
        return elsewhere

    supervisor = request.app.state.app_supervisor
    splash = bool(view["app"].get("splash", True) and view["app"]["command"])
    if splash and below == SPLASH_PATH and request.method == "GET":
        return _splash_status(supervisor, key)
    inst = None
    if splash and _is_page(request) and not supervisor.ready_now(key):
        task = _start_in_background(supervisor, key)
        done, _ = await asyncio.wait({task}, timeout=SPLASH_GRACE_S)
        if not done:
            return _splash(name, major)
        try:
            inst = task.result()
        except AppUnavailable as exc:
            return _unavailable(exc)

    static = _static_file(request.app.state.root, view, below)
    if static is not None and request.method in ("GET", "HEAD"):
        # Revalidate every time (by ETag or Last-Modified): a redeploy changes the files under the same paths, and
        # without a header a cache in front of the Catchment applied its own lifetime.
        return FileResponse(static, headers={"Cache-Control": "no-cache"})

    if inst is None:
        try:
            inst = await supervisor.acquire(key, prefer=_sticky(request, view))
        except AppUnavailable as exc:
            return _unavailable(exc)
    await _run_taps(driver, key)
    return await _forward_http(request, supervisor, inst, strip_bearer, view)


async def _run_taps(driver, key: str) -> None:
    """A request reaches the App's process: its Taps may send it a Refresh (the lock only when it has some)."""
    if driver.app_has_taps(key):
        await asyncio.to_thread(driver.app_request, key)


def _static_file(root: Path, view: dict, below: str) -> Path | None:
    """The file under the App's ``static`` directory this path names (``index.html`` for a directory)."""
    static = view["app"].get("static")
    if not static:
        return None
    return static_file(Path(root) / view["source_path"] / static, below)


def _upstream_path(conn, view: dict) -> str:
    """The path the App receives: the raw request path, less the base path unless ``strip_path = false``."""
    raw = conn.scope.get("raw_path") or conn.url.path.encode()
    raw = raw.decode("latin-1")
    if not view["app"]["strip_path"]:
        return raw
    parts = raw.split("/", 4)  # "", "apps", name, "v{major}", rest
    return "/" + (parts[4] if len(parts) == 5 else "")


def _request_headers(conn, strip_bearer: bool, prefix: str) -> list[tuple[str, str]]:
    out = []
    for k, v in conn.headers.items():
        lk = k.lower()
        if lk in _HOP or (lk == "authorization" and strip_bearer):
            continue
        if lk == "cookie":
            v = "; ".join(c for c in v.split("; ") if not c.startswith((f"{COOKIE}=", f"{auth.SESSION_COOKIE}=")))
            if not v:
                continue
        out.append((k, v))
    client = conn.client.host if conn.client else ""
    prior = conn.headers.get("x-forwarded-for")
    out.append(("x-forwarded-for", f"{prior}, {client}" if prior else client))
    out.append(("x-forwarded-proto", conn.url.scheme.replace("ws", "http")))
    out.append(("x-forwarded-host", conn.headers.get("host", "")))
    out.append(("x-forwarded-prefix", prefix))
    return out


async def _forward_http(request: Request, supervisor, inst, strip_bearer: bool, view: dict) -> Response:
    import httpx

    client: httpx.AsyncClient = request.app.state.app_http
    query = request.scope.get("query_string", b"").decode("latin-1")
    url = f"http://127.0.0.1:{inst.port}{_upstream_path(request, view)}" + (f"?{query}" if query else "")
    headers = _request_headers(request, strip_bearer, base_path(view["name"], view["major"]))
    upstream = client.build_request(request.method, url, headers=headers, content=request.stream())
    ticket = supervisor.begin(inst)  # until the response body ends: a streamed body may still be reading
    done = False

    async def finish():
        nonlocal done
        if not done:
            done = True
            supervisor.end(inst, ticket)
            await resp.aclose()

    try:
        resp = await client.send(upstream, stream=True)
    except httpx.HTTPError as exc:
        supervisor.end(inst, ticket)
        return Response(f"the App didn't answer: {type(exc).__name__}\n", status_code=502, media_type="text/plain")

    async def body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await finish()

    load = resp.headers.get(LOAD_HEADER)
    if load is not None:  # the App's own measure of how busy it is (plans/app-scaling.md)
        try:
            supervisor.report_load(inst, float(load))
        except ValueError:
            pass
    out = StreamingResponse(body(), status_code=resp.status_code, background=BackgroundTask(finish))
    out.raw_headers = [(k.lower(), v) for k, v in resp.headers.raw
                       if k.decode("latin-1").lower() not in _HOP and k.decode("latin-1").lower() != LOAD_HEADER]
    if view["scaling"]["instances"] > 1 and _sticky(request, view) != inst.id:
        # Several instances: keep this browser on the one it reached, for an App that keeps sessions in memory.
        path = base_path(view["name"], view["major"]) + "/"
        out.raw_headers.append((b"set-cookie", f"{_sticky_name(view)}={inst.id}; Path={path}; HttpOnly; SameSite=Lax"
                                .encode("latin-1")))
    return out


def _sticky_name(view: dict) -> str:
    return f"duckstring_instance_{view['name']}_v{view['major']}"


def _sticky(conn, view: dict) -> int | None:
    """The instance this browser was kept on (its cookie), when the App runs several."""
    try:
        return int(conn.cookies.get(_sticky_name(view), ""))
    except ValueError:
        return None


# ─── WebSockets ────────────────────────────────────────────────────────────────


@router.websocket("/apps/{name}/{rest:path}")
async def forward_websocket(websocket: WebSocket, name: str, rest: str):
    import websockets

    ok, strip_bearer = _allowed(websocket)
    if not ok:
        await websocket.close(code=1008)
        return
    driver = websocket.app.state.driver
    major, below = _resolve(rest)
    if major is None or below is None:  # a WebSocket can't follow a redirect
        await websocket.close(code=1008)
        return
    if _line_gate(websocket, name, major, below) is not None:  # upgrading, retired or a trial: no socket
        await websocket.close(code=1013)
        return
    key = pond_key(name, major)
    view = driver.app_view(key)
    if view is None or view.get("edge") is not None:  # none, or its Edge runs it (a socket can't follow a redirect)
        await websocket.close(code=1008)
        return
    supervisor = websocket.app.state.app_supervisor
    try:
        inst = await supervisor.acquire(key, prefer=_sticky(websocket, view))
    except AppUnavailable:
        await websocket.close(code=1013)
        return
    await _run_taps(driver, key)
    query = websocket.scope.get("query_string", b"").decode("latin-1")
    url = f"ws://127.0.0.1:{inst.port}{_upstream_path(websocket, view)}" + (f"?{query}" if query else "")
    headers = [(k, v) for k, v in _request_headers(websocket, strip_bearer, base_path(name, major))
               if k.lower() != "host" and not k.lower().startswith("sec-websocket-")]
    subprotocols = websocket.scope.get("subprotocols") or None
    ticket = supervisor.begin(inst, socket=True)
    last_tap = time.monotonic()

    async def on_message():
        # A message from the browser is a use: renew the read lease, and run the Taps at most once a second.
        nonlocal last_tap
        supervisor.renew(inst, ticket)
        if time.monotonic() - last_tap >= 1.0:
            last_tap = time.monotonic()
            await _run_taps(driver, key)

    try:
        try:
            upstream = await websockets.connect(url, additional_headers=headers, subprotocols=subprotocols,
                                                max_size=None, ping_interval=None, open_timeout=10)
        except Exception:  # noqa: BLE001 - the App refused or failed the handshake
            await websocket.close(code=1011)
            return
        async with upstream:
            await websocket.accept(subprotocol=upstream.subprotocol)
            await _pump(websocket, upstream, on_message, lambda: supervisor.touch(inst, ticket))
    finally:
        supervisor.end(inst, ticket)


async def _pump(websocket: WebSocket, upstream, on_message, on_app_message=None) -> None:
    from websockets.exceptions import ConnectionClosed

    async def client_to_app():
        while True:
            msg = await websocket.receive()
            if msg["type"] == "websocket.disconnect":
                await upstream.close(code=msg.get("code", 1000))
                return
            await on_message()
            if msg.get("text") is not None:
                await upstream.send(msg["text"])
            elif msg.get("bytes") is not None:
                await upstream.send(msg["bytes"])

    async def app_to_client():
        try:
            async for message in upstream:
                if on_app_message is not None:
                    on_app_message()
                if isinstance(message, str):
                    await websocket.send_text(message)
                else:
                    await websocket.send_bytes(message)
        except ConnectionClosed:
            pass
        code = upstream.close_code or 1000
        try:
            await websocket.close(code=code if code != 1005 else 1000)
        except RuntimeError:
            pass  # the client already went

    tasks = [asyncio.create_task(client_to_app()), asyncio.create_task(app_to_client())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
