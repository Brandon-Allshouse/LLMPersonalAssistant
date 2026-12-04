"""Phase 11: the "Talk to Alfred" page. Login and redirects, upload guards (cookie + custom header,
size caps), CSP and permissions, the reply flow (spoken reply, follow-ups, cards go to Discord),
and a static scan of the page's script. Speech and Alfred are faked; no network, no microphone.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent_registry import AgentRegistry
from app.config import Settings
from app.main import build_public_app
from app.router import Card, Reply
from app.speech import SpeechClient, speaking_is_allowed
from app.status import session_value
from app.voice import VoiceHandler

ROOT = Path(__file__).resolve().parents[1]
TALK = ROOT / "orchestrator" / "app" / "templates" / "talk"
STATUS = "s" * 32
SERVICE = "t" * 32
AUDIO = b"\x1aE\xdf\xa3 fake webm/opus clip"


def _speech(calls: list) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/stt":
            return httpx.Response(200, json={"text": "add eggs to the list", "latency_ms": 300, "audio_s": 2})
        return httpx.Response(200, content=b"RIFFwav", headers={"X-Audio-Duration": "1.0",
                                                                "X-Waveform": base64.b64encode(bytes(256)).decode()})
    return httpx.MockTransport(handler)


class FakeAlfred:
    address = "Master Brandon"

    def __init__(self, reply: Reply) -> None:
        self.reply, self.asked, self.allowed = reply, [], []

    async def respond(self, text, channel="discord_text"):
        self.asked.append((text, channel))
        self.allowed.append(speaking_is_allowed())
        return self.reply


class FakeDiscord:
    def __init__(self) -> None:
        self.texts, self.replies, self.voices = [], [], []

    async def send_text(self, t):
        self.texts.append(t)

    async def send_reply(self, r):
        self.replies.append(r)

    async def send_voice(self, a):
        self.voices.append(a)


def _client(tmp_path: Path, reply: Reply | None = None, transport=None):
    (tmp_path / "registry.json").write_text(json.dumps({"agent_subnet_pool": "10.231.0.0/16", "agents": []}))
    (tmp_path / "tokens.json").write_text("{}")
    reg = AgentRegistry(tmp_path)
    reg.load()
    alfred = FakeAlfred(reply or Reply("Eggs added, Master Brandon."))
    calls: list = []
    voice = VoiceHandler(SpeechClient("http://voice:8300", SERVICE, transport=transport or _speech(calls)), alfred,
                         "local", SimpleNamespace(record=lambda *a, **k: None))  # type: ignore[arg-type]
    voice.discord = FakeDiscord()
    settings = Settings(profile="dev", config_dir=tmp_path, runtime_dir=tmp_path, status_token=STATUS,
                        public_port=8100, gateway_port=8200, voice_api_token="v" * 32)

    async def gather(actor):
        return {}
    client = TestClient(build_public_app(settings, reg, voice=voice, status_gather=gather))
    return SimpleNamespace(client=client, alfred=alfred, voice=voice, calls=calls)


def _login(c: TestClient) -> None:
    c.cookies.set("alfred_status", session_value(STATUS))


ASK = {"X-Alfred-Talk": "1", "Content-Type": "audio/webm"}


# ------------------------------------------------------------------ login and redirects
def test_talk_needs_login_and_returns_after_it(tmp_path: Path) -> None:
    t = _client(tmp_path)
    r = t.client.get("/talk", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/status/login?next=/talk"
    form = t.client.get("/status/login?next=/talk").text
    assert 'name="next" value="/talk"' in form
    ok = t.client.post("/status/login", content=f"token={STATUS}&next=/talk", follow_redirects=False,
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert ok.status_code == 303 and ok.headers["location"] == "/talk"
    assert "path=/" in ok.headers["set-cookie"].lower() and "samesite=strict" in ok.headers["set-cookie"].lower()
    assert t.client.get("/talk").status_code == 200


@pytest.mark.parametrize("nxt", ["https://evil.example/x", "//evil.example", "/api/agents", "/talk/../status/logout"])
def test_login_never_redirects_elsewhere(tmp_path: Path, nxt: str) -> None:
    t = _client(tmp_path)
    r = t.client.post("/status/login", content=f"token={STATUS}&next={nxt}", follow_redirects=False,
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.headers["location"] == "/status", "no open redirect"
    assert 'value="/status"' in t.client.get(f"/status/login?next={nxt}").text


# ------------------------------------------------------------------ page and headers
def test_talk_page_headers_and_assets(tmp_path: Path) -> None:
    t = _client(tmp_path)
    _login(t.client)
    page = t.client.get("/talk")
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe" not in csp and "frame-ancestors 'none'" in csp
    assert page.headers["permissions-policy"].startswith("microphone=(self)")
    assert "<script src=\"/talk/app.js\"" in page.text and "<script>" not in page.text, "no inline script"
    for name, kind in (("app.js", "text/javascript"), ("talk.css", "text/css"),
                       ("manifest.webmanifest", "application/manifest+json"), ("icon.svg", "image/svg+xml")):
        r = t.client.get(f"/talk/{name}")
        assert r.status_code == 200 and r.headers["content-type"].startswith(kind), name
    for bad in ("talk.html", "secret.txt", "..%2F..%2Fmain.py", "%2e%2e"):
        assert t.client.get(f"/talk/{bad}").status_code == 404, bad


# ------------------------------------------------------------------ uploads
def test_ask_requires_login_and_header(tmp_path: Path) -> None:
    t = _client(tmp_path)
    assert t.client.post("/talk/ask", content=AUDIO, headers=ASK).status_code == 401
    _login(t.client)
    assert t.client.post("/talk/ask", content=AUDIO, headers={"Content-Type": "audio/webm"}).status_code == 403, \
        "without the custom header (what a cross-site form would send), refused even with the cookie"
    assert t.client.post("/talk/ask", content=b"", headers=ASK).status_code == 400
    assert t.client.post("/talk/ask", content=b"0" * (5 * 1024 * 1024 + 1), headers=ASK).status_code == 413
    assert t.calls == [], "nothing reached the speech service"


def test_ask_answers_aloud_without_mirroring_to_discord(tmp_path: Path) -> None:
    t = _client(tmp_path)
    _login(t.client)
    r = t.client.post("/talk/ask", content=AUDIO, headers=ASK).json()
    assert r["heard"] == "add eggs to the list" and r["reply"] == "Eggs added, Master Brandon."
    assert base64.b64decode(r["audio_wav_b64"]) == b"RIFFwav" and r["follow_up"] is False
    assert t.alfred.asked == [("add eggs to the list", "voice")] and t.alfred.allowed == [True]
    assert t.voice.discord.texts == [] and t.voice.discord.replies == [] and t.voice.discord.voices == []


def test_question_reply_sets_follow_up(tmp_path: Path) -> None:
    t = _client(tmp_path, Reply("Shall I add milk as well?"))
    _login(t.client)
    assert t.client.post("/talk/ask", content=AUDIO, headers=ASK).json()["follow_up"] is True


def test_cards_go_to_discord_where_their_buttons_live(tmp_path: Path) -> None:
    t = _client(tmp_path, Reply("Chicken parm for two.", [Card("recipe", 7, "**Chicken parm**")],
                                speakable="Chicken parm for two, Master Brandon."))
    _login(t.client)
    r = t.client.post("/talk/ask", content=AUDIO, headers=ASK).json()
    assert r["details_in_discord"] is True and len(t.voice.discord.replies) == 1


def test_voice_service_down(tmp_path: Path) -> None:
    down = httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("down")))
    t = _client(tmp_path, transport=down)
    _login(t.client)
    r = t.client.post("/talk/ask", content=AUDIO, headers=ASK).json()
    assert r["heard"] == "" and "hearing" in r["reply"] and r["audio_wav_b64"] is None


# ------------------------------------------------------------------ the page's own code
def test_page_script_is_safe() -> None:
    js = (TALK / "app.js").read_text(encoding="utf-8")
    html = (TALK / "talk.html").read_text(encoding="utf-8")
    for pattern in (r"\.innerHTML", r"\.outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\(",
                    r"new Function", r"setTimeout\(\s*['\"]"):
        assert not re.search(pattern, js), pattern
    assert '"X-Alfred-Talk": "1"' in js and 'credentials: "same-origin"' in js
    assert not re.search(r"https?://", js + html), "no third-party resources"
    assert "MAX_RECORD_MS = 15000" in js, "same 15 s cap as the laptop listener"
