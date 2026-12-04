"""Phase 7: voice. Speakable text, endpointing, config, reply-channel matching,
the never-speak-unprompted guard, the /api/voice and speech-server auth, the
benchmark scorer, model checksums and the compose wiring. No models, audio
devices or network are used: speech engines and HTTP are faked.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
import yaml
from fastapi.testclient import TestClient

from app.agent_registry import AgentRegistry
from app.config import Settings
from app.main import build_public_app
from app.router import Reply
from app.speech import SpeakingNotAllowed, SpeechClient, speech_allowed, speaking_is_allowed
from app.voice import VoiceHandler, asks_question, outputs, spoken_text, wants_speech
from voice.audio import Endpointer, apply_gain, auto_gain, chime, from_wav, to_wav, waveform
from voice.bench import wer
from voice.config import VoiceConfig, WakeConfig, load_voice_config
from voice.main import read_env, record_request, run_conversation
from voice.server import build_app
from voice.textclean import speakable

ROOT = Path(__file__).resolve().parents[1]
STATUS = "s" * 32
VOICE = "v" * 32
SERVICE = "t" * 32


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ speakable text
def test_speakable_strips_discord_formatting() -> None:
    text = ("**Weather** for New Castle 🌧️\n- High 59°F · no rain\n"
            "[Big news](<https://www.npr.org/1>) and https://evil.example/x\n# Plan\n1. Call the bank")
    out = speakable(text)
    assert "**" not in out and "http" not in out and "🌧" not in out and "#" not in out
    assert "Big news" in out and "59 degrees" in out and "Call the bank" in out


def test_speakable_caps_length_at_sentence() -> None:
    out = speakable("This is a sentence. " * 100, limit=200)
    assert len(out) <= 200 and out.endswith(".")


def test_speakable_keeps_accents() -> None:
    assert "café" in speakable("Meet at the café.")


# ------------------------------------------------------------------ audio helpers
def test_wav_roundtrip_and_waveform() -> None:
    pcm = (np.sin(np.arange(16000) / 10) * 10000).astype(np.int16)
    back, rate = from_wav(to_wav(pcm, 16000))
    assert rate == 16000 and np.array_equal(back, pcm)
    wf = waveform(pcm)
    assert len(wf) == 256 and max(wf) == 255
    assert waveform(np.zeros(0, dtype=np.int16)) == bytes(256)


def test_chime_is_short_and_quiet() -> None:
    c = chime()
    assert len(c) / 22050 < 0.5 and np.abs(c).max() < 0.15 * 32767


@pytest.mark.parametrize("probs,final", [
    ([0.0] * 60, "timeout"),                                   # nobody spoke within 4 s
    ([0.0] * 5 + [0.9] * 10 + [0.0] * 12, "done"),             # speech then 960 ms quiet
    ([0.9] * 200, "done"),                                     # talks past 15 s: keep it, stop
])
def test_endpointer(probs, final) -> None:
    ep = Endpointer(silence_end_ms=900, start_timeout_s=4, max_s=15)
    state = "waiting"
    for p in probs:
        state = ep.feed(p)
        if state in {"done", "timeout"}:
            break
    assert state == final


def test_endpointer_short_pause_does_not_end() -> None:
    ep = Endpointer(silence_end_ms=900)
    states = [ep.feed(p) for p in [0.9] * 5 + [0.0] * 5 + [0.9] * 3]
    assert "done" not in states


class FakeMic:
    def __init__(self, n: int) -> None:
        self.n = n

    def read(self, timeout: float = 5.0) -> np.ndarray:
        self.n -= 1
        return np.full(1280, 100, dtype=np.int16)


class FakeVad:
    def __init__(self, probs: list[float]) -> None:
        self.probs, self.resets = list(probs), 0

    def prob(self, frame) -> float:
        return self.probs.pop(0) if self.probs else 0.0

    def reset(self) -> None:
        self.resets += 1


def test_record_request() -> None:
    vad = FakeVad([0.9] * 10)
    pcm, stats = record_request(FakeMic(100), vad, WakeConfig(silence_end_ms=400))
    assert pcm is not None and len(pcm) == 1280 * 15 and vad.resets == 1 and stats["speech"] == 0.9
    pcm, stats = record_request(FakeMic(100), FakeVad([]), WakeConfig(start_timeout_s=1))
    assert pcm is None and stats["level"] == 100, "diagnostics explain a timeout"


class LevelVad(FakeVad):
    """Like Silero on a weak mic: only loud-enough audio counts as speech."""

    def prob(self, frame) -> float:
        return 0.95 if np.abs(frame).max() > 1000 else 0.05


def test_quiet_mic_is_boosted() -> None:
    """The 'nothing heard' bug: speech peaking at 100 is missed without gain and heard with it."""
    wake = WakeConfig(silence_end_ms=400, start_timeout_s=1)
    assert record_request(FakeMic(100), LevelVad([]), wake)[0] is None
    gain = auto_gain(100, max_gain=wake.max_gain)
    pcm, stats = record_request(FakeMic(100), LevelVad([]), wake, gain)
    assert gain == 30 and stats["level"] == 3000 and pcm is not None and np.abs(pcm).max() == 3000


def test_auto_gain_and_clipping() -> None:
    assert auto_gain(8000) == 1.0 and auto_gain(20000) == 1.0, "never turns a loud mic down"
    assert auto_gain(400) == 20.0 and auto_gain(10) == 30.0 and auto_gain(0) == 30.0
    assert auto_gain(10, max_gain=1) == 1.0
    loud = apply_gain(np.array([20000, -20000, 5], dtype=np.int16), 3.0)
    assert loud.tolist() == [32767, -32768, 15], "clips instead of wrapping around"


def test_read_env(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text('# c\nVOICE_API_TOKEN="abc"\nORCHESTRATOR_PORT=8100\nBAD\n', encoding="utf-8")
    assert read_env(tmp_path / ".env") == {"VOICE_API_TOKEN": "abc", "ORCHESTRATOR_PORT": "8100"}


# ------------------------------------------------------------------ config
def test_voice_config_defaults_and_repo_file() -> None:
    assert load_voice_config(Path("nope.yaml")) == VoiceConfig()
    cfg = load_voice_config(ROOT / "config" / "voice.yaml")
    assert cfg.wake.max_record_s == 15 and cfg.wake.model == "alfred"


@pytest.mark.parametrize("data", [{"tts": {"voice": "../../etc/passwd"}}, {"stt": {"model": "a/b"}},
                                  {"wake": {"max_record_s": 120}}, {"extra": 1}])
def test_voice_config_rejects(data) -> None:
    with pytest.raises(ValueError):
        VoiceConfig.model_validate(data)


# ------------------------------------------------------------------ reply channels
@pytest.mark.parametrize("text,expected", [
    ("say it", ("", True, True)), ("Say that again.", ("", True, True)), ("read it out loud please", ("", True, True)),
    ("What's the weather, and say it", ("What's the weather", True, False)),
    ("tell me a joke out loud", ("tell me a joke", True, False)),
    ("What's the weather?", ("What's the weather?", False, False)),
    ("say it", ("", True, True)),
])
def test_wants_speech(text, expected) -> None:
    assert wants_speech(text) == expected


@pytest.mark.parametrize("audio_output,speaker,expected", [
    ("local", True, (True, False)), ("local", False, (False, True)), ("discord", True, (False, True)),
    ("both", True, (True, True)), ("both", False, (False, True)),
])
def test_outputs(audio_output, speaker, expected) -> None:
    assert outputs(audio_output, speaker) == expected


def test_spoken_text_prefers_speakable() -> None:
    assert spoken_text(Reply("long text", speakable="short")) == "short"
    assert spoken_text(Reply("only text")) == "only text"


# ------------------------------------------------------------------ never speak unprompted
def _speech_transport(calls: list) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.headers["Authorization"] == f"Bearer {SERVICE}"
        if request.url.path == "/stt":
            return httpx.Response(200, json={"text": "what's the weather", "latency_ms": 400, "audio_s": 2})
        fmt = json.loads(request.content)["format"]
        return httpx.Response(200, content=b"WAVDATA" if fmt == "wav" else b"OGGDATA",
                              headers={"X-Audio-Duration": "1.5", "X-Waveform": base64.b64encode(bytes(256)).decode()})
    return httpx.MockTransport(handler)


def test_synthesize_refused_outside_request() -> None:
    calls: list = []
    client = SpeechClient("http://voice:8300", SERVICE, transport=_speech_transport(calls))
    with pytest.raises(SpeakingNotAllowed):
        run(client.synthesize("hello"))
    assert calls == [], "nothing was sent to the voice service"

    async def inside():
        with speech_allowed():
            return await client.synthesize("hello")
    assert run(inside()).data == b"WAVDATA"
    assert not speaking_is_allowed(), "the permission does not leak out of the request"


def test_background_task_cannot_speak() -> None:
    """A task started outside a request (like the scheduler) can't speak even while a request is running."""
    client = SpeechClient("http://voice:8300", SERVICE, transport=_speech_transport([]))

    async def main():
        bg = asyncio.create_task(asyncio.sleep(0.01))   # created before any request
        with speech_allowed():
            await bg
            scheduler_like = asyncio.get_running_loop().create_task(_try(client), context=__import__("contextvars").Context())
            return await scheduler_like

    async def _try(c):
        try:
            await c.synthesize("reminder!")
            return "spoke"
        except SpeakingNotAllowed:
            return "refused"
    assert run(main()) == "refused"


def test_scheduler_and_reminders_never_import_speech() -> None:
    """Static check (spec section 3): the scheduler path has no route to text-to-speech."""
    for rel in ("scheduler.py", "reminders.py", "cron.py", "briefing.py", "inbox.py"):
        tree = ast.parse((ROOT / "orchestrator" / "app" / rel).read_text(encoding="utf-8"))
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
                {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not {"speech", "voice", "app.speech", "app.voice"} & {str(x) for x in names}, rel
        src = (ROOT / "orchestrator" / "app" / rel).read_text(encoding="utf-8")
        assert "synthesize" not in src and "speech_allowed" not in src, rel


# ------------------------------------------------------------------ mic flow
class FakeAlfred:
    address = "Master Brandon"

    def __init__(self) -> None:
        self.asked: list = []

    async def respond(self, text: str, channel: str = "discord_text") -> Reply:
        self.asked.append((text, channel))
        return Reply("**Rain** at four.", speakable="Rain at four, Master Brandon.")


class FakeDiscord:
    def __init__(self) -> None:
        self.texts, self.replies, self.voices = [], [], []

    async def send_text(self, text):
        self.texts.append(text)

    async def send_reply(self, reply):
        self.replies.append(reply)

    async def send_voice(self, audio):
        self.voices.append(audio)


def _handler(audio_output: str, calls: list | None = None):
    audit = SimpleNamespace(record=lambda *a, **k: None)
    alfred = FakeAlfred()
    h = VoiceHandler(SpeechClient("http://voice:8300", SERVICE, transport=_speech_transport(calls if calls is not None else [])),
                     alfred, audio_output, audit)  # type: ignore[arg-type]
    h.discord = FakeDiscord()
    return h, alfred


def _mic(h, has_speaker=True):
    async def go():
        with speech_allowed():
            return await h.handle_mic(b"RIFF....", has_speaker)
    return run(go())


def test_mic_local_speaks_on_laptop_and_texts_discord() -> None:
    h, alfred = _handler("local")
    res = _mic(h)
    assert res.heard == "what's the weather" and res.wav == b"WAVDATA"
    assert alfred.asked == [("what's the weather", "voice")]
    assert h.discord.texts == ["🎙 Heard: what's the weather"] and len(h.discord.replies) == 1
    assert h.discord.voices == []


def test_mic_without_speaker_falls_back_to_discord() -> None:
    h, _ = _handler("local")
    res = _mic(h, has_speaker=False)
    assert res.wav is None and h.discord.voices[0].data == b"OGGDATA"


def test_mic_both() -> None:
    h, _ = _handler("both")
    res = _mic(h)
    assert res.wav == b"WAVDATA" and len(h.discord.voices) == 1


def test_mic_voice_service_down() -> None:
    audit = SimpleNamespace(record=lambda *a, **k: None)
    down = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")))
    h = VoiceHandler(SpeechClient("http://voice:8300", SERVICE, transport=down), FakeAlfred(), "local", audit)  # type: ignore[arg-type]
    res = _mic(h)
    assert res.heard == "" and "hearing" in res.reply and res.wav is None


def test_handler_rejects_bad_audio_output() -> None:
    with pytest.raises(ValueError):
        VoiceHandler(None, FakeAlfred(), "loud", SimpleNamespace())  # type: ignore[arg-type]


# ------------------------------------------------------------------ /api/voice auth
def _public(tmp_path: Path, voice_token: str = VOICE):
    (tmp_path / "registry.json").write_text(json.dumps({"agent_subnet_pool": "10.231.0.0/16", "agents": []}))
    (tmp_path / "tokens.json").write_text("{}")
    reg = AgentRegistry(tmp_path)
    reg.load()
    settings = Settings(profile="dev", config_dir=tmp_path, runtime_dir=tmp_path, status_token=STATUS,
                        public_port=8100, gateway_port=8200, voice_api_token=voice_token)
    h, alfred = _handler("local")
    return TestClient(build_public_app(settings, reg, voice=h)), alfred


def test_api_voice_requires_voice_token(tmp_path: Path) -> None:
    client, alfred = _public(tmp_path)
    assert client.post("/api/voice", content=b"x").status_code == 401
    assert client.post("/api/voice", content=b"x", headers={"Authorization": f"Bearer {STATUS}"}).status_code == 401
    r = client.post("/api/voice", content=b"RIFF", headers={"Authorization": f"Bearer {VOICE}", "X-Has-Speaker": "1"})
    assert r.status_code == 200 and base64.b64decode(r.json()["audio_wav_b64"]) == b"WAVDATA"
    # The voice token opens /api/voice only.
    assert client.get("/api/agents", headers={"Authorization": f"Bearer {VOICE}"}).status_code == 401


def test_api_voice_closed_without_token_and_capped(tmp_path: Path) -> None:
    client, _ = _public(tmp_path, voice_token="")
    assert client.post("/api/voice", content=b"x", headers={"Authorization": "Bearer "}).status_code == 401
    client, _ = _public(tmp_path)
    big = b"0" * (2 * 1024 * 1024 + 1)
    assert client.post("/api/voice", content=big, headers={"Authorization": f"Bearer {VOICE}"}).status_code == 413


def test_settings_voice_token_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STATUS_PAGE_TOKEN", STATUS)
    monkeypatch.setenv("VOICE_API_TOKEN", STATUS)
    with pytest.raises(RuntimeError, match="different"):
        Settings.from_env()
    monkeypatch.setenv("VOICE_API_TOKEN", "replace-with-another-long-random-string")
    assert Settings.from_env().voice_api_token == ""
    monkeypatch.setenv("AUDIO_OUTPUT", "speakers")
    with pytest.raises(RuntimeError, match="AUDIO_OUTPUT"):
        Settings.from_env()


# ------------------------------------------------------------------ speech server
class FakeSTT:
    name = "base.en"

    def transcribe(self, audio: bytes):
        if audio == b"garbage":
            raise ValueError("nope")
        return SimpleNamespace(text="hello there", audio_s=1.0, latency_ms=300)


class FakeTTS:
    name = "en_GB-alan-medium"

    def __init__(self) -> None:
        self.said: list[str] = []

    def synthesize(self, text: str):
        self.said.append(text)
        pcm = np.zeros(22050, dtype=np.int16)
        return SimpleNamespace(duration_s=1.0, latency_ms=10, wav=lambda: to_wav(pcm, 22050),
                               ogg_opus=lambda: b"OggS", waveform=lambda: bytes(256))


def test_speech_server_auth_and_limits() -> None:
    tts = FakeTTS()
    client = TestClient(build_app(SERVICE, FakeSTT(), tts))  # type: ignore[arg-type]
    auth = {"Authorization": f"Bearer {SERVICE}"}
    assert client.get("/health").json()["status"] == "ok"
    assert client.post("/stt", content=b"x").status_code == 401
    assert client.post("/stt", content=b"x", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/stt", content=b"x", headers=auth).json()["text"] == "hello there"
    assert client.post("/stt", content=b"garbage", headers=auth).status_code == 400
    assert client.post("/stt", content=b"0" * (10 * 1024 * 1024 + 1), headers=auth).status_code == 413
    r = client.post("/tts", json={"text": "**Hello** 👋 https://x.y", "format": "ogg"}, headers=auth)
    assert r.status_code == 200 and r.content == b"OggS" and len(base64.b64decode(r.headers["X-Waveform"])) == 256
    assert tts.said == ["Hello."], "markdown, emoji and links are stripped before speaking"
    assert client.post("/tts", json={"text": "🎉"}, headers=auth).status_code == 400
    assert client.post("/tts", json={"text": "x", "format": "mp3"}, headers=auth).status_code == 422
    assert client.post("/tts", json={"text": "x", "voice": "other"}, headers=auth).status_code == 422


def test_speech_server_degraded_without_models() -> None:
    client = TestClient(build_app(SERVICE, None, None))
    assert client.get("/health").json()["status"] == "degraded"
    assert client.post("/stt", content=b"x", headers={"Authorization": f"Bearer {SERVICE}"}).status_code == 503


# ------------------------------------------------------------------ benchmark scorer
def test_wer_normalises_numbers_and_spelling() -> None:
    assert wer("Remind me to call Mom at five thirty.", "Remind me to call Mum at 5.30") == 0
    assert wer("Give me a recipe for four people.", "Give me a recipe for 4 people") == 0
    assert wer("add eggs to the list", "add legs to the list") == pytest.approx(0.2)


# ------------------------------------------------------------------ model checksums
def test_model_checksum_lock(tmp_path: Path) -> None:
    import voice_models as vm

    f = tmp_path / "m.onnx"
    f.write_bytes(b"model")
    lock: dict[str, str] = {}
    assert vm.check("m.onnx", f, lock) and lock["m.onnx"] == vm.sha256(f)   # first download: recorded
    f.write_bytes(b"swapped")
    with pytest.raises(ValueError, match="checksum"):
        vm.check("m.onnx", f, lock)
    with pytest.raises(ValueError, match="https"):
        vm.fetch("http://example.com/x", tmp_path / "x")


def test_model_lock_committed_and_complete() -> None:
    import voice_models as vm

    lock = vm.read_lock()
    assert set(vm.plan(["base.en", "small.en"], list(vm.PIPER_VOICES))) <= set(lock)
    assert all(len(v) == 64 for v in lock.values())


# ------------------------------------------------------------------ compose wiring
def test_voice_service_is_isolated_and_hardened() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    v = compose["services"]["voice"]
    assert list(v["networks"]) == ["net_voice"] and "ports" not in v
    assert compose["networks"]["net_voice"]["internal"] is True
    assert v["read_only"] is True and v["cap_drop"] == ["ALL"] and "no-new-privileges:true" in v["security_opt"]
    assert all(m.endswith(":ro") for m in v["volumes"])
    assert "env_file" in v and all(".env" != (e["path"] if isinstance(e, dict) else e) for e in v["env_file"])
    members = [n for n, s in compose["services"].items() if "net_voice" in s.get("networks", {})]
    assert sorted(members) == ["orchestrator", "voice"]


def test_voice_token_is_stable(tmp_path: Path) -> None:
    import gen_compose

    first = gen_compose.ensure_voice_token(tmp_path / "voice.json")
    (tmp_path / "voice.json").write_text(json.dumps({"voice_service_token": first}))
    assert gen_compose.ensure_voice_token(tmp_path / "voice.json") == first and len(first) >= 32


# ------------------------------------------------------------------ discord helpers
def test_discord_voice_helpers() -> None:
    discord_bot = pytest.importorskip("app.discord_bot")
    from app.speech import Audio

    assert discord_bot.is_audio_attachment("audio/ogg", "voice-message.ogg", True)
    assert discord_bot.is_audio_attachment(None, "memo.m4a", False)
    assert not discord_bot.is_audio_attachment("image/png", "cat.png", False)
    d = discord_bot.VoiceMessageFile(Audio(b"OggS", "ogg", 2.345, bytes(range(256)))).to_dict(0)
    assert d["duration_secs"] == 2.35 and base64.b64decode(d["waveform"]) == bytes(range(256))


# ------------------------------------------------------------------ follow-up questions
@pytest.mark.parametrize("text,expected", [
    ("Shall I run a fresh check now?", True), ('He said "really?"', True), ("Shall I add it? ", True),
    ("Rain at four, Master Brandon.", False), ("Why? Because it rained.", False), ("", False),
])
def test_asks_question(text, expected) -> None:
    assert asks_question(text) is expected


def test_mic_reply_with_question_sets_follow_up() -> None:
    h, alfred = _handler("local")

    async def ask(text, channel="discord_text"):
        return Reply("Shall I add eggs too?")
    alfred.respond = ask
    res = _mic(h)
    assert res.follow_up is True
    h2, _ = _handler("local")
    assert _mic(h2).follow_up is False, "a statement doesn't keep the mic open"


def _clip():
    return np.zeros(1280, dtype=np.int16)


def test_conversation_continues_only_while_alfred_asks() -> None:
    replies = iter([{"follow_up": True}, {"follow_up": True}, {"follow_up": False}])
    sent, asked = [], []
    turns = run_conversation(_clip(), lambda c: sent.append(c) or next(replies), lambda: asked.append(1) or _clip())
    assert turns == 3 and len(asked) == 2


def test_conversation_stops_on_silence_failure_and_cap() -> None:
    assert run_conversation(_clip(), lambda c: {"follow_up": True}, lambda: None) == 1, "no answer: back to wake word"
    assert run_conversation(_clip(), lambda c: None, lambda: _clip()) == 1, "Alfred unreachable: stop"
    assert run_conversation(_clip(), lambda c: {"follow_up": True}, _clip, max_turns=4) == 4, "capped"
