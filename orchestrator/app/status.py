"""The private status page (spec section 9): read-only, server-rendered, refreshes every 30 s.

Served by the orchestrator's public app at ``/status`` (127.0.0.1 only in dev;
the Pi will reach it over Tailscale, never port-forwarded).

Security:

* **Login** with ``STATUS_PAGE_TOKEN`` (form or ``Authorization: Bearer``). A
  successful login sets an HttpOnly, SameSite=Strict cookie holding an HMAC
  derived from the token, never the token itself. Rotating the token logs
  every browser out. Failed logins are rate-limited.
* **Read-only:** the page has no buttons that change anything; approvals stay
  in Discord.
* **Output encoding:** Jinja2 with autoescape on. Everything shown (agent
  output, email-derived audit details, list items) is escaped.
* **Headers:** a strict CSP (no scripts at all), no framing, no referrer,
  no caching.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape

COOKIE = "alfred_status"
SESSION_DAYS = 30
MAX_FAILED_LOGINS = 10          # per FAILED_WINDOW_S, across all clients
FAILED_WINDOW_S = 300
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self' data:; form-action 'self';"
                               " frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
TEMPLATES = Path(__file__).parent / "templates"


def session_value(status_token: str) -> str:
    """The cookie value: an HMAC of a fixed label under the token (the token itself never leaves)."""
    return hmac.new(status_token.encode(), b"alfred-status-session-v1", hashlib.sha256).hexdigest()


def fmt_bytes_gb(n: float | None) -> str:
    return "?" if n is None else f"{n:.1f} GB"


class LoginLimiter:
    """Refuses logins after too many failures in a short window (brute-force guard)."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._fails: deque[float] = deque()
        self._clock = clock

    def blocked(self) -> bool:
        now = self._clock()
        while self._fails and now - self._fails[0] > FAILED_WINDOW_S:
            self._fails.popleft()
        return len(self._fails) >= MAX_FAILED_LOGINS

    def failed(self) -> None:
        self._fails.append(self._clock())


def build_status_router(status_token: str, gather: Callable[[str | None], Any], tz: str) -> APIRouter:
    """Routes for ``/status``.

    Args:
        status_token: ``STATUS_PAGE_TOKEN``.
        gather: Async function ``(actor_filter) -> dict`` collecting the page's data.
        tz: Owner's timezone, for displaying times.
    """
    router = APIRouter()
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(default=True))
    zone = ZoneInfo(tz)
    env.filters["when"] = lambda ts: dt.datetime.fromtimestamp(ts, zone).strftime("%a %d %b %H:%M") if ts else "never"
    env.filters["ago"] = _ago
    env.filters["gb"] = fmt_bytes_gb
    limiter = LoginLimiter()
    good = session_value(status_token)

    def authed(request: Request) -> bool:
        cookie = request.cookies.get(COOKIE, "")
        if cookie and hmac.compare_digest(cookie.encode(), good.encode()):
            return True
        auth = request.headers.get("authorization", "")
        return auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].encode(), status_token.encode())

    def page(html: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(html, status_code=status, headers=SECURITY_HEADERS)

    @router.get("/status")
    async def status_page(request: Request, agent: str | None = None) -> Response:
        if not authed(request):
            return RedirectResponse("/status/login", status_code=303, headers=SECURITY_HEADERS)
        data = await gather(agent if agent and len(agent) <= 40 else None)
        return page(env.get_template("status.html").render(**data, now=time.time()))

    @router.get("/status/login")
    async def login_form() -> Response:
        return page(env.get_template("login.html").render(error=None))

    @router.post("/status/login")
    async def login(request: Request) -> Response:
        if limiter.blocked():
            return page(env.get_template("login.html").render(error="Too many attempts. Wait a few minutes."), 429)
        body = await request.body()
        if len(body) > 4096:
            raise HTTPException(status_code=413, detail="too large")
        given = (parse_qs(body.decode(errors="replace")).get("token") or [""])[0]
        if not hmac.compare_digest(given.encode(), status_token.encode()):
            limiter.failed()
            return page(env.get_template("login.html").render(error="That token isn't right."), 401)
        resp = RedirectResponse("/status", status_code=303, headers=SECURITY_HEADERS)
        resp.set_cookie(COOKIE, good, max_age=SESSION_DAYS * 86400, httponly=True, samesite="strict", path="/status")
        return resp

    @router.post("/status/logout")
    async def logout() -> Response:
        resp = RedirectResponse("/status/login", status_code=303, headers=SECURITY_HEADERS)
        resp.delete_cookie(COOKIE, path="/status")
        return resp

    @router.get("/status/style.css")
    async def style() -> Response:
        return PlainTextResponse((TEMPLATES / "status.css").read_text(encoding="utf-8"), media_type="text/css",
                                 headers={**SECURITY_HEADERS, "Cache-Control": "max-age=3600"})

    return router


def make_gather(profile: str, registry: Any, tracker: Any, audit: Any, health: Any, approvals: Any,
                reminders: Any, shopping: Any, docker: Any = None, describe_reminder: Callable[[Any], str] = str,
                audit_rows: int = 100) -> Callable[[str | None], Any]:
    """Build the async function that collects everything the page shows (all read-only)."""

    async def gather(actor: str | None) -> dict[str, Any]:
        summary = tracker.summary()
        by_caller = {c["caller"]: c for c in summary["callers"]}
        last = audit.last_task_times()
        agents = []
        for name in sorted(registry.agents):
            a = registry.agents[name]
            state = "paused" if a.paused else ("healthy" if a.healthy else
                                               ("unreachable" if a.healthy is False else "checking"))
            c = by_caller.get(name, {})
            agents.append({"name": name, "description": a.description, "state": state, "last_run": last.get(name),
                           "calls_today": c.get("calls_today") or 0, "usd_today": c.get("usd_today") or 0.0})
        services = None
        if docker is not None:
            try:
                services = await docker.containers()
            except Exception:  # noqa: BLE001 - the page still renders without live container data
                services = None
        groups: dict[str, list[str]] = {}
        for item in (shopping.items() if shopping else []):
            groups.setdefault(item.section, []).append(item.line())
        pending = [{"id": ap.id, "text": approvals.describe(ap), "reason": ap.reason, "requested_by": ap.requested_by,
                    "created": ap.created} for ap in (approvals.pending() if approvals else [])]
        actors = audit.actors()
        actor = actor if actor in actors else None
        return {"profile": profile, "cost": summary, "agents": agents, "services": services,
                "health": health.latest() if health else None, "approvals": pending,
                "reminders": [describe_reminder(r) for r in (reminders.upcoming() if reminders else [])],
                "shopping": groups, "audit": audit.recent(audit_rows, actor), "actors": actors, "actor_filter": actor}

    return gather


def _ago(ts: float | None) -> str:
    """'3 min ago' style relative time."""
    if not ts:
        return "never"
    s = max(0, time.time() - ts)
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{s / 60:.0f} min ago"
    if s < 172800:
        return f"{s / 3600:.0f} h ago"
    return f"{s / 86400:.0f} days ago"
