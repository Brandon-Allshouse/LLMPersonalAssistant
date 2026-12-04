"""The private status page (spec section 9): read-only, server-rendered, refreshes every 30 s.

Served by the orchestrator's public app at ``/status`` (127.0.0.1 only in dev;
the Pi will reach it over Tailscale, never port-forwarded).

Security:

* **Login** with ``STATUS_PAGE_TOKEN`` (form or ``Authorization: Bearer``). A
  successful login sets an HttpOnly, SameSite=Strict cookie ``<issued>.<mac>``:
  the login time and an HMAC of it under the token, never the token itself.
  The server refuses a cookie older than ``SESSION_DAYS`` (whatever the browser
  keeps), so a copied cookie stops working on its own. Rotating the token logs
  every browser out. Failed logins are rate-limited.
* **Cookie over HTTPS:** behind ``tailscale serve`` the app itself sees plain
  http, so the ``Secure`` flag (and HSTS) is added when the proxy reports
  ``X-Forwarded-Proto: https``. A forged header can only make the cookie
  stricter. On ``http://127.0.0.1`` the cookie still works.
* **Cross-site posts:** login and logout refuse requests a browser marks as
  cross-site (``Sec-Fetch-Site``), so another site can't log you in or out.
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
# Where a login may send you back to. A fixed list, so the login can't become an open redirect.
LOGIN_RETURN = {"/status", "/talk"}
SESSION_DAYS = 30
MAX_FAILED_LOGINS = 10          # per FAILED_WINDOW_S, across all clients
FAILED_WINDOW_S = 300
SESSION_SKEW_S = 300            # a cookie "issued" this far in the future is still accepted (clock steps)
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self' data:; form-action 'self';"
                               " frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
TEMPLATES = Path(__file__).parent / "templates"


def _session_mac(status_token: str, issued: int) -> str:
    """HMAC-SHA256 of the login time under the token (domain-separated by a fixed label)."""
    return hmac.new(status_token.encode(), f"alfred-status-session-v2|{issued}".encode(), hashlib.sha256).hexdigest()


def session_value(status_token: str, issued: float | None = None) -> str:
    """A fresh session cookie value, ``<issued unix time>.<hmac>``.

    Args:
        status_token: ``STATUS_PAGE_TOKEN`` (the HMAC key; it never leaves the server).
        issued: Login time; defaults to now.

    Returns:
        The cookie value. It carries no secret: forging one needs the token.
    """
    when = int(time.time() if issued is None else issued)
    return f"{when}.{_session_mac(status_token, when)}"


def session_valid(status_token: str, value: str, now: float | None = None) -> bool:
    """True if ``value`` is a cookie this server issued less than ``SESSION_DAYS`` ago.

    The MAC is checked with :func:`hmac.compare_digest`. Malformed values
    (including old, pre-expiry cookies) are simply invalid: the owner signs in again.
    """
    issued_s, sep, mac = value.partition(".")
    if not sep or not issued_s.isdigit() or len(issued_s) > 12:
        return False
    issued = int(issued_s)
    age = (time.time() if now is None else now) - issued
    if age > SESSION_DAYS * 86400 or age < -SESSION_SKEW_S:
        return False
    return hmac.compare_digest(mac.encode(), _session_mac(status_token, issued).encode())


def is_https(request: Request) -> bool:
    """Whether the browser reached us over HTTPS (directly, or via ``tailscale serve``)."""
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https"


def cross_site(request: Request) -> bool:
    """True if the browser says this request came from another site (``Sec-Fetch-Site``).

    Browsers without the header (and curl) are allowed: the cookie's
    SameSite=Strict and the token itself are the main guards; this is defence in depth.
    """
    return request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")


def declared_length(request: Request) -> int:
    """The request's ``Content-Length`` (0 if absent or not a number), to refuse big uploads before reading."""
    value = request.headers.get("content-length", "")
    return int(value) if value.isdigit() else 0


def secure_headers(request: Request, base: dict[str, str]) -> dict[str, str]:
    """``base`` plus HSTS when the page was served over HTTPS."""
    if is_https(request):
        return {**base, "Strict-Transport-Security": "max-age=31536000"}
    return base


def fmt_bytes_gb(n: float | None) -> str:
    """Template filter: ``27.5`` -> ``"27.5 GB"``; unknown -> ``"?"``."""
    return "?" if n is None else f"{n:.1f} GB"


class LoginLimiter:
    """Refuses logins after too many failures in a short window (brute-force guard).

    Global rather than per client: every client reaches us through the same
    local proxy address, so per-IP counting would mean nothing. The cost is
    that someone already on the tailnet could lock the owner out for
    ``FAILED_WINDOW_S``; they still can't get in.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._fails: deque[float] = deque()
        self._clock = clock

    def blocked(self) -> bool:
        """True while ``MAX_FAILED_LOGINS`` failures fall inside the last ``FAILED_WINDOW_S``."""
        now = self._clock()
        while self._fails and now - self._fails[0] > FAILED_WINDOW_S:
            self._fails.popleft()
        return len(self._fails) >= MAX_FAILED_LOGINS

    def failed(self) -> None:
        """Record one failed login."""
        self._fails.append(self._clock())


def make_authenticator(status_token: str) -> Callable[[Request], bool]:
    """``authed(request)``: True for a valid session cookie or ``Authorization: Bearer <STATUS_PAGE_TOKEN>``.

    Shared by every owner page (status, talk), so one login covers them all.
    Both checks are constant-time; an expired cookie fails like a wrong one.
    """

    def authed(request: Request) -> bool:
        cookie = request.cookies.get(COOKIE, "")
        if cookie and session_valid(status_token, cookie):
            return True
        auth = request.headers.get("authorization", "")
        return auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].encode(), status_token.encode())

    return authed


def safe_return(path: str | None) -> str:
    """The page to go back to after login: only one of :data:`LOGIN_RETURN`, else ``/status``."""
    return path if path in LOGIN_RETURN else "/status"


def build_status_router(status_token: str, gather: Callable[[str | None], Any], tz: str) -> APIRouter:
    """Routes for ``/status``.

    Args:
        status_token: ``STATUS_PAGE_TOKEN``.
        gather: Async function ``(actor_filter) -> dict`` collecting the page's data.
        tz: Owner's timezone, for displaying times.

    Returns:
        The router: ``/status``, ``/status/login`` (GET form, POST sign-in),
        ``/status/logout`` and ``/status/style.css``.
    """
    router = APIRouter()
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(default=True))
    zone = ZoneInfo(tz)
    env.filters["when"] = lambda ts: dt.datetime.fromtimestamp(ts, zone).strftime("%a %d %b %H:%M") if ts else "never"
    env.filters["ago"] = _ago
    env.filters["gb"] = fmt_bytes_gb
    limiter = LoginLimiter()
    authed = make_authenticator(status_token)
    css = (TEMPLATES / "status.css").read_text(encoding="utf-8")   # read once, not per request

    def page(request: Request, html: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(html, status_code=status, headers=secure_headers(request, SECURITY_HEADERS))

    @router.get("/status")
    async def status_page(request: Request, agent: str | None = None) -> Response:
        if not authed(request):
            return RedirectResponse("/status/login", status_code=303, headers=SECURITY_HEADERS)
        data = await gather(agent if agent and len(agent) <= 40 else None)
        return page(request, env.get_template("status.html").render(**data, now=time.time()))

    @router.get("/status/login")
    async def login_form(request: Request, next: str | None = None) -> Response:  # noqa: A002 - the query parameter's name
        return page(request, env.get_template("login.html").render(error=None, next=safe_return(next)))

    @router.post("/status/login")
    async def login(request: Request) -> Response:
        if cross_site(request):
            return PlainTextResponse("forbidden", status_code=403, headers=SECURITY_HEADERS)
        if limiter.blocked():
            return page(request, env.get_template("login.html").render(
                error="Too many attempts. Wait a few minutes.", next="/status"), 429)
        if declared_length(request) > 4096:
            raise HTTPException(status_code=413, detail="too large")
        body = await request.body()
        if len(body) > 4096:
            raise HTTPException(status_code=413, detail="too large")
        form = parse_qs(body.decode(errors="replace"))
        given = (form.get("token") or [""])[0]
        back = safe_return((form.get("next") or [""])[0])
        if not hmac.compare_digest(given.encode(), status_token.encode()):
            limiter.failed()
            return page(request, env.get_template("login.html").render(error="That token isn't right.", next=back),
                        401)
        resp = RedirectResponse(back, status_code=303, headers=secure_headers(request, SECURITY_HEADERS))
        # A new value every login (no fixation). Path "/" so one login covers /status and /talk.
        # Secure only when the browser is on HTTPS: on http://127.0.0.1 some browsers would drop it.
        resp.set_cookie(COOKIE, session_value(status_token), max_age=SESSION_DAYS * 86400, httponly=True,
                        samesite="strict", path="/", secure=is_https(request))
        return resp

    @router.post("/status/logout")
    async def logout(request: Request) -> Response:
        if cross_site(request):
            return PlainTextResponse("forbidden", status_code=403, headers=SECURITY_HEADERS)
        resp = RedirectResponse("/status/login", status_code=303, headers=SECURITY_HEADERS)
        resp.delete_cookie(COOKIE, path="/")
        resp.delete_cookie(COOKIE, path="/status")   # cookies set before the talk page existed
        return resp

    @router.get("/status/style.css")
    async def style() -> Response:
        return PlainTextResponse(css, media_type="text/css",
                                 headers={**SECURITY_HEADERS, "Cache-Control": "max-age=3600"})

    return router


def make_gather(profile: str, registry: Any, tracker: Any, audit: Any, health: Any, approvals: Any,
                reminders: Any, shopping: Any, docker: Any = None, describe_reminder: Callable[[Any], str] = str,
                audit_rows: int = 100) -> Callable[[str | None], Any]:
    """Build the async function that collects everything the page shows (all read-only).

    Args:
        profile: ``dev`` or ``pi``, shown in the header.
        registry, tracker, audit, health, approvals, reminders, shopping: The
            stores to read (``health``, ``approvals``, ``reminders``, ``shopping`` may be None).
        docker: Optional :class:`app.docker_client.DockerClient`; if it fails the page renders without it.
        describe_reminder: Turns a reminder into one display line.
        audit_rows: How many audit rows to show.

    Returns:
        ``async gather(actor_filter) -> dict`` of template variables. The
        actor filter is used only if it names a known actor.
    """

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
