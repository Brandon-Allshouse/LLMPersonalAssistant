"""The private "Talk to Alfred" page (Phase 11): live voice conversation from a phone browser.

Served by the orchestrator's public app at ``/talk``. On the Pi (and on the
laptop, if you add Tailscale) it's reached at ``https://<machine>.<tailnet>.ts.net/talk``
through ``tailscale serve``: only your own devices can reach it, and HTTPS is
what lets a phone browser use its microphone. Locally, ``http://127.0.0.1:8100/talk``
works too (browsers treat localhost as secure).

Flow: the page records one request in the browser (tap, or hands-free with
silence detection), uploads it to ``POST /talk/ask``, and plays Alfred's spoken
reply. When the reply ends in a question, the page listens again right away.

Security:

* Same login as the status page (one HttpOnly, SameSite=Strict cookie).
* ``POST /talk/ask`` also requires an ``X-Alfred-Talk: 1`` header. Browsers
  won't let another site add a custom header to a request here without a CORS
  preflight, which this app never grants: no cross-site uploads, even with the cookie.
* Uploads are size-capped (a declared ``Content-Length`` over the cap is refused
  before reading anything); the speech server caps audio length and decodes it
  in its own sandboxed container.
* One request at a time: a second upload while Alfred is still answering gets
  429, so a stuck or replayed page can't queue up model calls.
* Strict Content-Security-Policy: only this page's own script and styles, no
  inline code, no third-party anything. The microphone is allowed for this page only.
* The page shows text with ``textContent`` (never HTML), so a reply can't inject markup.
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from .speech import speech_allowed
from .status import declared_length, secure_headers
from .voice import VoiceHandler

STATIC = Path(__file__).parent / "templates" / "talk"
MAX_UPLOAD = 5 * 1024 * 1024        # a 15 s Opus clip is ~50 KB; this leaves room for WAV/AAC browsers
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:;"
                               " media-src 'self' blob: data:; connect-src 'self'; manifest-src 'self';"
                               " form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
ASSETS = {  # served file -> media type (fixed list: nothing else in the folder is reachable)
    "app.js": "text/javascript",
    "talk.css": "text/css",
    "manifest.webmanifest": "application/manifest+json",
    "icon.svg": "image/svg+xml",
}


def build_talk_router(authed: Callable[[Request], bool], voice: VoiceHandler) -> APIRouter:
    """Routes for ``/talk``.

    Args:
        authed: The shared owner-login check (see :func:`app.status.make_authenticator`).
        voice: The voice handler (speech-to-text, Alfred, text-to-speech).

    Returns:
        The router: ``GET /talk`` (the page, login required), ``GET /talk/<asset>``
        (only the files in :data:`ASSETS`; public, they hold nothing private) and
        ``POST /talk/ask`` (one recorded request in, JSON reply out).
    """
    router = APIRouter()
    # Read once at startup: no blocking file I/O inside the async handlers, and nothing
    # outside the fixed list can ever be served (no path built from the request).
    html = (STATIC / "talk.html").read_text(encoding="utf-8")
    assets = {name: (STATIC / name).read_text(encoding="utf-8") for name in ASSETS}
    busy = asyncio.Lock()

    @router.get("/talk")
    async def page(request: Request) -> Response:
        if not authed(request):
            return RedirectResponse("/status/login?next=/talk", status_code=303, headers=HEADERS)
        return HTMLResponse(html, headers=secure_headers(request, HEADERS))

    @router.get("/talk/{name}")
    async def asset(name: str) -> Response:
        if name not in assets:
            raise HTTPException(status_code=404, detail="not found")
        return PlainTextResponse(assets[name], media_type=ASSETS[name],
                                 headers={**HEADERS, "Cache-Control": "max-age=300"})

    @router.post("/talk/ask")
    async def ask(request: Request) -> Response:
        if not authed(request):
            return JSONResponse({"detail": "login needed"}, status_code=401, headers=HEADERS)
        if request.headers.get("x-alfred-talk") != "1":
            return JSONResponse({"detail": "forbidden"}, status_code=403, headers=HEADERS)
        if declared_length(request) > MAX_UPLOAD:
            return JSONResponse({"detail": "too large"}, status_code=413, headers=HEADERS)
        if busy.locked():
            return JSONResponse({"detail": "busy"}, status_code=429, headers=HEADERS)
        async with busy:
            return await _answer(request)

    async def _answer(request: Request) -> Response:
        """Read the (size-capped) upload, run it through the voice handler, return the reply."""
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_UPLOAD:
                return JSONResponse({"detail": "too large"}, status_code=413, headers=HEADERS)
        if not body:
            return JSONResponse({"detail": "empty"}, status_code=400, headers=HEADERS)
        with speech_allowed():   # the owner just spoke to Alfred: a spoken reply is allowed
            res = await voice.handle_talk(bytes(body))
        out: dict[str, Any] = {"heard": res.heard, "reply": res.reply, "follow_up": res.follow_up,
                               "details_in_discord": res.details_in_discord,
                               "audio_wav_b64": base64.b64encode(res.wav).decode() if res.wav else None}
        return JSONResponse(out, headers=HEADERS)

    return router
