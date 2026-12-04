"""Phase 8: Docker proxy allowlist, container actions, approval de-duplication, health alerts,
the caretaker flow through Alfred (stopped container -> alert -> approval card), and the status page's
login, escaping and headers. Docker, Discord and agents are faked; no network.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from alfred_agent.protocol import ProposedAction, TaskResponse, TaskStatus
from app.actions import ActionError, Actions
from app.approvals import Approvals
from app.audit import AuditLog
from app.db import Database
from app.docker_client import DockerClient
from app.health import REPEAT_S, HealthStore
from app.reminders import ReminderStore
from app.router import Alfred
from app.shopping import ShoppingList
from app.status import MAX_FAILED_LOGINS, build_status_router, session_valid
from dockerproxy.app import build_app as build_proxy
from dockerproxy.app import summarize

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "d" * 32
STATUS = "s" * 32


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ fake Docker Engine API
def _container(service: str, state: str = "running", status: str = "Up 1 hour (healthy)", project: str = "alfred",
               cid: str | None = None) -> dict:
    return {"Id": cid or f"id-{service}", "Names": [f"/alfred-{service}-1"], "State": state, "Status": status,
            "Labels": {"com.docker.compose.project": project, "com.docker.compose.service": service,
                       "com.docker.compose.oneoff": "False"}}


class FakeDocker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.containers = [_container("agent-echo"), _container("agent-weather", "exited", "Exited (0) 2 min ago"),
                           _container("orchestrator"), _container("other", project="someone-else")]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        path = request.url.path
        if path == "/containers/json":
            return httpx.Response(200, json=self.containers)
        if path == "/system/df":
            return httpx.Response(200, json={"Images": [{"RepoTags": ["a:latest"], "Size": 100},
                                                        {"RepoTags": ["<none>:<none>"], "Size": 50, "SharedSize": 20}],
                                             "BuildCache": [{"Size": 1000, "InUse": False, "Shared": False},
                                                            {"Size": 7, "InUse": True, "Shared": False},
                                                            {"Size": 8000, "InUse": False, "Shared": True}]})
        if path.endswith("/restart") and request.method == "POST":
            return httpx.Response(204)
        if path == "/images/prune":
            return httpx.Response(200, json={"ImagesDeleted": [{"Deleted": "x"}], "SpaceReclaimed": 50})
        if path == "/build/prune":
            return httpx.Response(200, json={"SpaceReclaimed": 1000})
        return httpx.Response(404)


@pytest.fixture()
def docker():
    fake = FakeDocker()
    client = TestClient(build_proxy(TOKEN, httpx.MockTransport(fake.handler)))
    return SimpleNamespace(fake=fake, client=client, auth={"Authorization": f"Bearer {TOKEN}"})


def test_proxy_requires_token(docker) -> None:
    assert docker.client.get("/health").status_code == 200
    assert docker.client.get("/containers").status_code == 401
    assert docker.client.get("/containers", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert docker.fake.calls == []


def test_proxy_lists_only_alfreds_containers(docker) -> None:
    rows = docker.client.get("/containers", headers=docker.auth).json()
    assert [r["service"] for r in rows] == ["agent-echo", "agent-weather", "orchestrator"]
    assert rows[0]["health"] == "healthy" and rows[1]["state"] == "exited"
    assert set(rows[0]) == {"service", "name", "state", "health", "status"}, "no env, mounts or IDs leak out"


def test_proxy_disk(docker) -> None:
    d = docker.client.get("/disk", headers=docker.auth).json()
    # Shared cache (image layers) and shared image layers free nothing, so they don't count (the 8.1 GB bug).
    assert d == {"images": 2, "images_bytes": 150, "dangling_images": 1, "dangling_bytes": 30, "build_cache_bytes": 1000}


def test_proxy_restart_rules(docker) -> None:
    ok = docker.client.post("/restart/agent-weather", headers=docker.auth)
    assert ok.status_code == 200 and ("POST", "/containers/id-agent-weather/restart") in docker.fake.calls
    for bad, code in (("orchestrator", 403), ("docker-proxy", 403), ("other", 404), ("Agent;x", 403),
                      ("unknown", 404)):
        assert docker.client.post(f"/restart/{bad}", headers=docker.auth).status_code == code, bad
    assert docker.client.post("/restart/..", headers=docker.auth).status_code in (403, 404, 405)
    restarts = [c for c in docker.fake.calls if c[1].endswith("/restart")]
    assert restarts == [("POST", "/containers/id-agent-weather/restart")], "nothing else was ever restarted"


def test_proxy_has_no_passthrough(docker) -> None:
    for method, path in (("GET", "/containers/json"), ("POST", "/containers/create"), ("GET", "/images/json"),
                         ("DELETE", "/containers/id-agent-echo"), ("POST", "/exec/x/start")):
        assert docker.client.request(method, path, headers=docker.auth).status_code in (404, 405)


def test_proxy_prune_is_dangling_only(docker) -> None:
    r = docker.client.post("/prune-images", headers=docker.auth).json()
    assert r == {"deleted": 1, "freed_bytes": 1050}


def test_summarize_skips_one_off_runs() -> None:
    c = _container("voice")
    c["Labels"]["com.docker.compose.oneoff"] = "True"
    assert summarize([c]) == []


# ------------------------------------------------------------------ actions + approvals
def _setup(tmp_path: Path, docker_transport=None):
    db = Database(tmp_path / "a.db")
    audit = AuditLog(db)
    fake = FakeDocker()
    client = DockerClient("http://docker-proxy:8400", TOKEN,
                          transport=docker_transport or httpx.MockTransport(_proxy_handler(fake)))
    actions = Actions(ShoppingList(db), ReminderStore(db), "America/New_York", client)
    return SimpleNamespace(db=db, audit=audit, actions=actions, approvals=Approvals(db, actions, audit), fake=fake)


def _proxy_handler(fake: FakeDocker):
    proxy = TestClient(build_proxy(TOKEN, httpx.MockTransport(fake.handler)))

    def handler(request: httpx.Request) -> httpx.Response:
        r = proxy.request(request.method, request.url.path, headers=dict(request.headers))
        return httpx.Response(r.status_code, content=r.content, headers={"content-type": "application/json"})
    return handler


def test_restart_action_via_proxy(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    assert "restart_container" in s.actions.names and "prune_images" in s.actions.names
    msg = run(s.actions.run("restart_container", {"service": "agent-weather"}))
    assert msg.startswith("Restarted agent-weather")
    with pytest.raises(ActionError):
        s.actions.validate("restart_container", {"service": "agent weather; rm"})
    with pytest.raises(ActionError):
        s.actions.validate("prune_images", {"all": True})
    with pytest.raises(ActionError, match="refused"):
        run(s.actions.run("restart_container", {"service": "orchestrator"}))
    assert run(s.actions.run("prune_images", {})).startswith("Freed")


def test_container_actions_absent_without_proxy(tmp_path: Path) -> None:
    db = Database(tmp_path / "a.db")
    actions = Actions(ShoppingList(db), ReminderStore(db), "UTC")
    assert "restart_container" not in actions.names


def test_find_pending_dedupes(tmp_path: Path) -> None:
    s = _setup(tmp_path)
    a = s.approvals.create("restart_container", {"service": "agent-echo"}, "down", "caretaker")
    assert s.approvals.find_pending("restart_container", {"service": "agent-echo"}).id == a.id
    assert s.approvals.find_pending("restart_container", {"service": "voice"}) is None


# ------------------------------------------------------------------ health alerts
def test_health_alerts_once_per_6h_and_again_after_clearing(tmp_path: Path) -> None:
    clock = SimpleNamespace(t=1000.0)
    h = HealthStore(Database(tmp_path / "a.db"), clock=lambda: clock.t)
    down = {"findings": [{"key": "container:x", "level": "critical", "text": "x down"},
                         {"key": "disk", "level": "warning", "text": "disk 85%"}]}
    assert [f["key"] for f in h.save(down)] == ["container:x"], "warnings never alert"
    clock.t += 15 * 60
    assert h.save(down) == [], "same finding 15 minutes later: no repeat"
    clock.t += REPEAT_S
    assert len(h.save(down)) == 1, "repeats after 6 hours"
    h.save({"findings": []})                       # it recovered
    assert len(h.save(down)) == 1, "a new outage alerts again"
    assert h.warnings() == ["x down", "disk 85%"]
    clock.t += 7200
    assert h.warnings() == [], "stale checks don't reach the briefing"


# ------------------------------------------------------------------ caretaker through Alfred
class Registry:
    def __init__(self) -> None:
        self.agents = {"caretaker": SimpleNamespace(owner_context=[], paused=False, healthy=True,
                                                    description="caretaker", task_types=["check"],
                                                    payload_schema={})}
        self.contexts: list = []

    async def dispatch(self, name, task_type, payload=None, context=None):
        self.contexts.append(context)
        return TaskResponse(task_id="t", status=TaskStatus.OK, result={
            "machine": {}, "containers": {"total": 2, "running": 1, "problems": []}, "docker_reclaimable_gb": 0,
            "findings": [{"key": "container:agent-weather", "level": "critical",
                          "text": "Container agent-weather is exited."}]},
            proposed_action=ProposedAction(action="restart_container", params={"service": "agent-weather"},
                                           reason="agent-weather is exited"))


def test_stopped_container_alert_then_approval_then_restart(tmp_path: Path) -> None:
    """Acceptance flow: stopped container -> silent text alert -> approval card -> ✅ -> restart."""
    s = _setup(tmp_path)
    alerts, sent_cards = [], []

    async def notify(text):
        alerts.append(text)

    async def send_card(card):
        sent_cards.append(card)

    reg = Registry()
    alfred = Alfred(SimpleNamespace(), reg, s.db, s.audit, {"address_as": "Master Brandon", "timezone": "UTC"}, "p",
                    approvals=s.approvals, notify=notify)
    alfred.health = HealthStore(s.db)
    alfred.card_sender = send_card

    async def upstream():
        return {"containers": [{"service": "agent-weather", "state": "exited", "health": None}]}
    alfred.upstream_providers["caretaker"] = upstream

    run(alfred.run_scheduled("caretaker", "check"))
    assert reg.contexts[-1].upstream["containers"][0]["service"] == "agent-weather", "Alfred passed status in"
    assert alerts == ["🛠 **System:** Container agent-weather is exited."]
    assert len(sent_cards) == 1 and sent_cards[0].kind == "approval" and "Restart the agent-weather" in sent_cards[0].text

    run(alfred.run_scheduled("caretaker", "check"))        # 15 minutes later, still down
    assert len(alerts) == 1 and len(sent_cards) == 1, "no repeated alert or duplicate approval"

    result = run(s.approvals.decide(sent_cards[0].ref, approve=True))
    assert result.startswith("Restarted agent-weather")
    assert ("POST", "/containers/id-agent-weather/restart") in s.fake.calls


# ------------------------------------------------------------------ status page
def _status_client(gather_data: dict | None = None):
    from fastapi import FastAPI

    async def gather(actor):
        return {**_page_data(), **(gather_data or {}), "actor_filter": actor}
    app = FastAPI()
    app.include_router(build_status_router(STATUS, gather, "America/New_York"))
    return TestClient(app)


def _page_data() -> dict:
    return {"profile": "dev", "cost": {"usd_today": 0.01, "usd_month": 0.2, "calls_today": 3, "daily_usd_cap": 0.5,
                                       "monthly_usd_cap": 5.0, "callers": []},
            "agents": [{"name": "email", "description": "d", "state": "healthy", "last_run": None, "calls_today": 1,
                        "usd_today": 0.001}],
            "services": None, "health": None, "approvals": [], "reminders": [], "shopping": {},
            "audit": [], "actors": [], "actor_filter": None}


def test_status_requires_login() -> None:
    c = _status_client()
    r = c.get("/status", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/status/login"
    assert c.get("/status", headers={"Authorization": f"Bearer {STATUS}"}).status_code == 200


def test_status_login_sets_safe_cookie() -> None:
    c = _status_client()
    bad = c.post("/status/login", content="token=wrong", headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert bad.status_code == 401 and "alfred_status" not in bad.cookies
    ok = c.post("/status/login", content=f"token={STATUS}", follow_redirects=False,
                headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert ok.status_code == 303
    cookie = ok.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and STATUS not in ok.headers["set-cookie"]
    assert session_valid(STATUS, ok.cookies["alfred_status"]), "a signed, time-stamped session cookie"
    page = c.get("/status")
    assert page.status_code == 200 and "Alfred" in page.text and 'http-equiv="refresh" content="30"' in page.text


def test_status_security_headers() -> None:
    r = _status_client().get("/status", headers={"Authorization": f"Bearer {STATUS}"})
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script" not in csp and "frame-ancestors 'none'" in csp
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert "<script" not in r.text and "style=" not in r.text, "nothing the CSP would have to allow"


def test_status_escapes_everything() -> None:
    evil = '<script>alert(1)</script>'
    data = {"audit": [{"ts": 1.0, "kind": "task", "actor": "email", "detail": evil}],
            "shopping": {"produce": [evil]}, "reminders": [evil],
            "approvals": [{"id": 1, "text": evil, "reason": evil, "requested_by": "caretaker", "created": 1.0}]}
    r = _status_client(data).get("/status", headers={"Authorization": f"Bearer {STATUS}"})
    assert evil not in r.text and "&lt;script&gt;" in r.text


def test_status_login_rate_limited() -> None:
    c = _status_client()
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    for _ in range(MAX_FAILED_LOGINS):
        c.post("/status/login", content="token=nope", headers=form)
    r = c.post("/status/login", content=f"token={STATUS}", headers=form)
    assert r.status_code == 429, "even the right token waits once the limit is hit"


def test_status_page_renders_health_and_containers() -> None:
    data = {"health": {"ts": 1.0, "result": {"machine": {"disk_used_pct": 42.0, "disk_total_gb": 250.0,
            "mem_used_pct": 50.0, "mem_total_mb": 8000, "load1": 0.3, "cpus": 8, "uptime_h": 5.0, "temp_c": None,
            "throttled": None}, "docker_reclaimable_gb": 27.5,
            "findings": [{"key": "docker_reclaim", "level": "warning", "text": "27 GB could be freed."}]}},
            "services": [{"service": "voice", "state": "running", "health": "healthy", "status": "Up"}]}
    r = _status_client(data).get("/status", headers={"Authorization": f"Bearer {STATUS}"})
    assert "42.0%" in r.text and "27.5 GB" in r.text and "27 GB could be freed." in r.text and "voice" in r.text
    assert "n/a" in r.text, "no temperature on the laptop"


# ------------------------------------------------------------------ compose wiring
def test_docker_proxy_is_the_only_socket_holder() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    holders = [n for n, s in compose["services"].items()
               if any("docker.sock" in str(v) for v in s.get("volumes", []))]
    assert holders == ["docker-proxy"]
    p = compose["services"]["docker-proxy"]
    assert list(p["networks"]) == ["net_docker"] and "ports" not in p and p["read_only"] is True
    assert p["user"] == "10001" and p["cap_drop"] == ["ALL"]
    assert compose["networks"]["net_docker"]["internal"] is True
    members = sorted(n for n, s in compose["services"].items() if "net_docker" in s.get("networks", {}))
    assert members == ["docker-proxy", "orchestrator"]
    care = compose["services"]["agent-caretaker"]
    assert "volumes" not in care and list(care["networks"]) == ["net_caretaker"], "caretaker: no mounts, no docker"


# ------------------------------------------------------------------ approval buttons
def test_approval_button_acknowledges_before_running_the_action() -> None:
    """Discord gives a button 3 seconds; approved actions (freeing disk space) can take minutes."""
    discord_bot = pytest.importorskip("app.discord_bot")
    order: list[str] = []

    class Resp:
        async def edit_message(self, **kw):
            order.append(f"ack view={kw.get('view')}")

    class Followup:
        async def send(self, text):
            order.append(f"say {text[:20]}")

    class Approvals:
        async def decide(self, ref, approve):
            order.append(f"run #{ref} {approve}")
            await asyncio.sleep(0.01)          # stands in for a long prune
            return "Freed 29.0 GB of Docker disk space."

    interaction = SimpleNamespace(type=discord_bot.discord.InteractionType.component,
                                  data={"custom_id": "apr:2:yes"}, user=SimpleNamespace(id=42),
                                  response=Resp(), followup=Followup())
    bot = SimpleNamespace(owner_id=42, approvals=Approvals())
    run(discord_bot.AlfredBot.on_interaction(bot, interaction))
    assert order[0] == "ack view=None", "buttons removed (and the tap acknowledged) before anything runs"
    assert order[1].startswith("say ⏳ Approved") and order[2] == "run #2 True" and order[3].startswith("say Freed")


def test_double_tap_runs_an_approval_once(tmp_path: Path) -> None:
    """Two taps on ✅ in quick succession (the first still running) must not run the action twice."""
    s = _setup(tmp_path)
    runs: list[int] = []
    real = s.actions.run

    async def slow_run(action, params):
        runs.append(1)
        await asyncio.sleep(0.05)
        return await real(action, params)
    s.actions.run = slow_run
    a = s.approvals.create("prune_images", {}, "frees space", "caretaker")

    async def both():
        return await asyncio.gather(s.approvals.decide(a.id, True), s.approvals.decide(a.id, True))
    first, second = run(both())
    assert len(runs) == 1, "the action ran exactly once"
    assert first.startswith("Freed") and "already being handled" in second
    assert s.approvals.get(a.id).status == "approved"


def test_crashing_action_never_stays_running(tmp_path: Path) -> None:
    s = _setup(tmp_path)

    async def boom(action, params):
        raise KeyError("unexpected")
    s.actions.run = boom
    a = s.approvals.create("prune_images", {}, "frees space", "caretaker")
    assert "something went wrong" in run(s.approvals.decide(a.id, True))
    assert s.approvals.get(a.id).status == "failed"
