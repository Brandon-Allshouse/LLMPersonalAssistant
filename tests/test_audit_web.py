"""Security audit of Alfred's HTTP surfaces: session expiry and cookie flags, cross-site posts,
security headers on every response, upload limits, one-at-a-time talk requests, the Docker
proxy's strict token check and clean failures, and the egress deny list. All in-process:
no network, no Docker, no real secrets.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent_registry import AgentRegistry
from app.config import Settings
from app.docker_client import DockerClient, DockerUnavailable
from app.main import BASELINE_HEADERS, build_public_app
from app.status import SESSION_DAYS, build_status_router, session_valid, session_value
from app.talk import MAX_UPLOAD, build_talk_router
from dockerproxy.app import build_app as build_proxy

ROOT = Path(__file__).resolve().parents[1]
STATUS = "s" * 32
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def _status_client() -> TestClient:
    async def gather(actor):
        return {}
    app = FastAPI()
    app.include_router(build_status_router(STATUS, gather, "UTC"))
    return TestClient(app)


# ------------------------------------------------------------------ sessions
def test_session_cookie_expires_server_side() -> None:
    now = time.time()
    assert session_valid(STATUS, session_value(STATUS, now), now)
    old = session_value(STATUS, now - SESSION_DAYS * 86400 - 1)
    assert not session_valid(STATUS, old, now), "older than SESSION_DAYS: refused even if the browser kept it"
    assert not session_valid(STATUS, session_value(STATUS, now + 3600), now), "issued in the future"


@pytest.mark.parametrize("value", ["", "abc", "123", "123.", ".abc", "-5.ab", "1e9.ab", "9" * 40 + ".ab",
                                   "a" * 64])  # the last: shape of the old, never-expiring v1 cookie
def test_malformed_session_cookies_refused(value: str) -> None:
    assert not session_valid(STATUS, value)


def test_session_cookie_is_bound_to_token_and_time() -> None:
    now = time.time()
    good = session_value(STATUS, now)
    issued, mac = good.split(".")
    assert not session_valid("x" * 32, good, now), "another token's cookie is useless"
    assert not session_valid(STATUS, f"{int(issued) + 1}.{mac}", now), "can't extend a cookie by editing its time"
    assert STATUS not in good


def test_login_cookie_valid_and_stale_cookie_refused() -> None:
    c = _status_client()
    first = c.post("/status/login", content=f"token={STATUS}", headers=FORM, follow_redirects=False)
    assert session_valid(STATUS, first.cookies["alfred_status"])
    second = c.post("/status/login", content=f"token={STATUS}", headers=FORM, follow_redirects=False)
    assert session_valid(STATUS, second.cookies["alfred_status"])
    stale = _status_client()
    stale.cookies.set("alfred_status", session_value(STATUS, time.time() - SESSION_DAYS * 86400 - 5))
    assert stale.get("/status", follow_redirects=False).status_code == 303, "stale cookie sends you to the login"


# ------------------------------------------------------------------ HTTPS behind tailscale serve
def test_cookie_secure_and_hsts_only_over_https() -> None:
    c = _status_client()
    plain = c.post("/status/login", content=f"token={STATUS}", headers=FORM, follow_redirects=False)
    assert "secure" not in plain.headers["set-cookie"].lower(), "http://127.0.0.1 must keep working"
    assert "strict-transport-security" not in plain.headers
    proxied = c.post("/status/login", content=f"token={STATUS}", follow_redirects=False,
                     headers={**FORM, "X-Forwarded-Proto": "https"})
    cookie = proxied.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert proxied.headers["strict-transport-security"].startswith("max-age=")


# ------------------------------------------------------------------ cross-site posts
@pytest.mark.parametrize("path", ["/status/login", "/status/logout"])
def test_cross_site_posts_refused(path: str) -> None:
    c = _status_client()
    r = c.post(path, content=f"token={STATUS}", follow_redirects=False,
               headers={**FORM, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and "set-cookie" not in r.headers
    same = c.post(path, content=f"token={STATUS}", follow_redirects=False,
                  headers={**FORM, "Sec-Fetch-Site": "same-origin"})
    assert same.status_code == 303


def test_login_refuses_big_body_before_reading() -> None:
    r = _status_client().post("/status/login", content=b"token=" + b"x" * 5000, headers=FORM)
    assert r.status_code == 413


# ------------------------------------------------------------------ the whole public app
def _public_app(tmp_path: Path, voice=None) -> TestClient:
    (tmp_path / "registry.json").write_text(json.dumps({"agent_subnet_pool": "10.231.0.0/16", "agents": []}))
    (tmp_path / "tokens.json").write_text("{}")
    reg = AgentRegistry(tmp_path)
    reg.load()
    settings = Settings(profile="dev", config_dir=tmp_path, runtime_dir=tmp_path, status_token=STATUS,
                        public_port=8100, gateway_port=8200, voice_api_token="v" * 32)

    async def gather(actor):
        return {}
    return TestClient(build_public_app(settings, reg, voice=voice, status_gather=gather))


def test_baseline_headers_on_every_response(tmp_path: Path) -> None:
    c = _public_app(tmp_path)
    for r in (c.get("/health"), c.get("/api/agents"), c.get("/nope"),
              c.get("/api/agents", headers={"Authorization": f"Bearer {STATUS}"})):
        for name, value in BASELINE_HEADERS.items():
            assert r.headers.get(name) == value, (r.request.url, name)
    css = c.get("/status/style.css")
    assert css.headers["cache-control"] == "max-age=3600", "a route's own headers win"


def test_mic_upload_declared_too_large(tmp_path: Path) -> None:
    c = _public_app(tmp_path, voice=SimpleNamespace())
    r = c.post("/api/voice", content=b"x", headers={"Authorization": "Bearer " + "v" * 32,
                                                    "Content-Length": str(3 * 1024 * 1024)})
    assert r.status_code in (400, 413)


# ------------------------------------------------------------------ talk
class SlowVoice:
    """A voice handler that waits until released, to hold a request open."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.calls = 0

    async def handle_talk(self, audio: bytes):
        self.calls += 1
        await self.release.wait()
        return SimpleNamespace(heard="hi", reply="Hello.", follow_up=False, details_in_discord=False, wav=b"")


def test_talk_one_request_at_a_time() -> None:
    voice = SlowVoice()
    app = FastAPI()
    app.include_router(build_talk_router(lambda request: True, voice))  # type: ignore[arg-type]
    headers = {"X-Alfred-Talk": "1", "Content-Type": "audio/webm"}

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            first = asyncio.create_task(c.post("/talk/ask", content=b"clip", headers=headers))
            while voice.calls == 0:
                await asyncio.sleep(0.01)
            second = await c.post("/talk/ask", content=b"clip", headers=headers)
            voice.release.set()
            return await first, second, await c.post("/talk/ask", content=b"clip", headers=headers)

    first, second, third = asyncio.run(scenario())
    assert second.status_code == 429, "a second upload while answering is refused"
    assert first.status_code == 200 and third.status_code == 200 and voice.calls == 2


def test_talk_declared_too_large_refused_unread() -> None:
    voice = SlowVoice()
    app = FastAPI()
    app.include_router(build_talk_router(lambda request: True, voice))  # type: ignore[arg-type]
    r = TestClient(app).post("/talk/ask", content=b"x", headers={"X-Alfred-Talk": "1",
                                                                 "Content-Length": str(MAX_UPLOAD + 1)})
    assert r.status_code in (400, 413) and voice.calls == 0


# ------------------------------------------------------------------ docker proxy
def test_proxy_needs_exact_bearer_form() -> None:
    c = TestClient(build_proxy("d" * 32, httpx.MockTransport(lambda r: httpx.Response(200, json=[]))))
    assert c.get("/containers", headers={"Authorization": "d" * 32}).status_code == 401, "bare token refused"
    assert c.get("/containers", headers={"Authorization": "Basic " + "d" * 32}).status_code == 401
    assert c.get("/containers", headers={"Authorization": "Bearer " + "d" * 32}).status_code == 200


def test_proxy_docker_down_is_a_clean_502() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no socket")
    c = TestClient(build_proxy("d" * 32, httpx.MockTransport(down)), raise_server_exceptions=False)
    r = c.get("/containers", headers={"Authorization": "Bearer " + "d" * 32})
    assert r.status_code == 502 and "socket" not in r.text


def test_docker_client_malformed_reply() -> None:
    client = DockerClient("http://docker-proxy:8400", "d" * 32,
                          transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"<html>")))
    with pytest.raises(DockerUnavailable):
        asyncio.run(client.containers())


# ------------------------------------------------------------------ egress deny list
def test_egress_denies_ipv6_forms_of_private_addresses() -> None:
    conf = (ROOT / "egress-proxy" / "squid.conf").read_text(encoding="utf-8")
    deny = " ".join(line for line in conf.splitlines() if line.startswith("acl private_dst dst"))
    for cidr in ("10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
                 "100.64.0.0/10", "::1", "fe80::/10", "fc00::/7", "64:ff9b::/96", "2002::/16"):
        assert cidr in deny.split(), cidr
    # Squid keeps every IPv4 address in IPv4-mapped form, so this range would deny ALL
    # IPv4 egress (it did, in a live test); mapped private addresses already match the
    # IPv4 ranges, which tools/isolation_test.py checks against the running proxy.
    assert "::ffff:0:0/96" not in deny.split()
    lines = [line.strip() for line in conf.splitlines()]
    assert lines.index("http_access deny private_dst") < lines.index("include /etc/squid/alfred/rules.conf")
