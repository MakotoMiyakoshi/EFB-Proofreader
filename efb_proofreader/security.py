"""Guards of the local web server: only this machine, only this browser session, only same-origin writes."""

from __future__ import annotations

import hashlib
import hmac
import time

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.responses import HTMLResponse, JSONResponse

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; font-src 'self'; connect-src 'self'; form-action 'none'; base-uri 'none'; "
       "frame-ancestors 'none'")
LAUNCH_SECONDS = 120
MAX_BODY = 25_000_000


def session_value(secret: bytes, kind: str) -> str:
    return hmac.new(secret, b"session:" + kind.encode(), hashlib.sha256).hexdigest()


def launch_code(secret: bytes, at: float | None = None) -> str:
    """Opens the app once from the start icon. It expires, so that a leaked browser history is worthless."""
    t = str(int(at if at is not None else time.time()))
    return f"{t}.{hmac.new(secret, b'launch:' + t.encode(), hashlib.sha256).hexdigest()}"


def launch_ok(secret: bytes, code: str) -> bool:
    t = code.partition(".")[0]
    return t.isascii() and t.isdigit() and len(t) < 12 and abs(time.time() - int(t)) <= LAUNCH_SECONDS and hmac.compare_digest(code, launch_code(secret, int(t)))


NO_SESSION = """<!DOCTYPE html><html lang="ja"><meta charset="utf-8"><title>EFB Proofreader</title><link rel="stylesheet" href="/static/closed.css">
<main><h1>起動アイコンから開いてください</h1><p>この画面は、EFB Proofreaderの起動アイコンから開いたブラウザでだけ使えます。</p></main></html>"""


class Guard:
    """ASGI middleware. Everything is refused unless it is known to be allowed."""

    def __init__(self, app, secret: bytes, kind: str, port: int):
        self.app, self.secret, self.cookie = app, secret, f"efb_{kind}"
        self.value = session_value(secret, kind)
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{h}" for h in self.hosts}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return
        h = Headers(scope=scope)
        path, method = scope["path"], scope["method"]

        async def guarded_send(message):
            if message["type"] == "http.response.start":
                out = MutableHeaders(raw=message["headers"])
                out["Content-Security-Policy"] = CSP
                out["X-Content-Type-Options"] = "nosniff"
                out["Referrer-Policy"] = "no-referrer"
                out["Cross-Origin-Opener-Policy"] = "same-origin"
                out["Cross-Origin-Resource-Policy"] = "same-origin"
                out.setdefault("Cache-Control", "no-store")
            await send(message)

        async def refuse(status: int, code: str, text: str):
            r = JSONResponse({"error": {"code": code, "message": text, "detail": {}}}, status_code=status)
            await r(scope, receive, guarded_send)

        if h.get("host", "") not in self.hosts:
            return await refuse(421, "bad_host", "このアドレスからは使えません。")
        origin = h.get("origin")
        if origin is not None and origin not in self.origins:
            return await refuse(403, "bad_origin", "ほかのサイトからの操作は受け付けません。")
        if path in ("/healthz", "/launch") and method == "GET":
            return await self.app(scope, receive, guarded_send)
        if h.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return await refuse(403, "cross_site", "ほかのサイトからの操作は受け付けません。")
        cookie = cookie_parser(h.get("cookie", "")).get(self.cookie, "")
        if not hmac.compare_digest(cookie.encode(), self.value.encode()):
            if path == "/static/closed.css":
                return await self.app(scope, receive, guarded_send)
            if path.startswith("/api/"):
                return await refuse(401, "no_session", "接続の確認ができません。起動アイコンから開き直してください。")
            return await HTMLResponse(NO_SESSION, status_code=401)(scope, receive, guarded_send)
        if method not in ("GET", "HEAD"):
            if method != "POST" or h.get("x-efb") != "1":
                return await refuse(403, "bad_request", "この操作は受け付けられません。")
            if int(h.get("content-length") or 0) > MAX_BODY:
                return await refuse(413, "too_large", "送られた内容が大きすぎます。")
        await self.app(scope, receive, guarded_send)
