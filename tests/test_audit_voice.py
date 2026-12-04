"""Audit tests for the voice pipeline: latency fixes and decoding safety.

Covers the speech server's fast WAV path and capped FFmpeg decode, Whisper's
call settings and warm-up, Piper's reply cache, the server's start-up warm-up,
the orchestrator overlapping Discord posts with synthesis, and the speech
client's handling of malformed answers. ``faster_whisper``, ``piper_tts`` and
``av`` are replaced with small fakes, so no models, audio devices, network or
secrets are needed.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.router import Reply
from app.speech import SpeechClient, SpeechUnavailable, speech_allowed
from app.voice import VoiceHandler
from voice import server, stt, tts
from voice.audio import to_wav

SERVICE = "t" * 32


# ------------------------------------------------------------------ STT input decoding
def test_listener_wav_is_read_without_ffmpeg() -> None:
    pcm = (np.sin(np.arange(16_000) / 10) * 8000).astype(np.int16)
    out = stt.wav_16k(to_wav(pcm, 16_000))
    assert out is not None and out.dtype == np.float32 and len(out) == 16_000
    assert np.allclose(out, pcm / 32768.0)


@pytest.mark.parametrize("data", [
    to_wav(np.zeros(100, np.int16), 22_050),          # other rate: FFmpeg resamples it
    b"OggS" + bytes(100),                              # not a WAV
    b"RIFF\x00\x00\x00\x00WAVEjunk",                   # truncated / malformed WAV
    b"",
])
def test_other_audio_falls_back_to_ffmpeg(data: bytes) -> None:
    assert stt.wav_16k(data) is None


def test_overlong_wav_is_refused() -> None:
    with pytest.raises(stt.AudioTooLong):
        stt.wav_16k(to_wav(np.zeros((stt.MAX_AUDIO_S + 2) * 16_000, np.int16), 16_000))


class _InvalidData(Exception):
    pass


class _Decoder:
    """Like PyAV's decode iterator: an item that is an exception is raised, and iteration can go on."""

    def __init__(self, items) -> None:
        self.items = items

    def __iter__(self):
        return self

    def __next__(self):
        item = next(self.items)
        if isinstance(item, Exception):
            raise item
        return item


def _fake_av(frames, *, audio_stream: bool = True, open_error: Exception | None = None) -> types.ModuleType:
    """A stand-in for PyAV: ``frames`` is an iterable of int16 arrays (or exceptions to raise)."""
    av = types.ModuleType("av")
    av.error = SimpleNamespace(InvalidDataError=_InvalidData)

    class Resampler:
        def __init__(self, **kw):
            assert kw == {"format": "s16", "layout": "mono", "rate": 16_000}

        def resample(self, frame):
            return [] if frame is None else [SimpleNamespace(to_ndarray=lambda f=frame: f.reshape(1, -1))]

    class Container:
        streams = SimpleNamespace(audio=[object()] if audio_stream else [])

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def decode(self, audio):
            return _Decoder(iter(frames))

    def open_(buf, mode, metadata_errors):
        if open_error:
            raise open_error
        return Container()

    av.AudioResampler = Resampler
    av.open = open_
    return av


def test_decode_capped_joins_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "av", _fake_av([np.full(800, 16384, np.int16)] * 3))
    out = stt.decode_capped(b"ogg")
    assert len(out) == 2400 and out.dtype == np.float32 and out[0] == 0.5


def test_decode_capped_stops_a_decompression_bomb(monkeypatch: pytest.MonkeyPatch) -> None:
    """A small file that decodes to hours of audio is cut off just past the cap, not decoded whole."""
    pulled = 0

    def endless():
        nonlocal pulled
        while True:
            pulled += 1
            yield np.zeros(16_000, np.int16)     # one second per frame, forever

    monkeypatch.setitem(sys.modules, "av", _fake_av(endless()))
    with pytest.raises(stt.AudioTooLong):
        stt.decode_capped(b"ogg", max_s=10)
    assert pulled <= 12


def test_decode_capped_skips_a_corrupt_packet(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = [np.ones(100, np.int16), _InvalidData("bad packet"), np.ones(50, np.int16)]
    monkeypatch.setitem(sys.modules, "av", _fake_av(frames))
    assert len(stt.decode_capped(b"ogg")) == 150


@pytest.mark.parametrize("av_mod", [
    _fake_av([], open_error=OSError("Invalid data found")),
    _fake_av([], audio_stream=False),
])
def test_decode_capped_rejects_unreadable_audio(monkeypatch: pytest.MonkeyPatch, av_mod) -> None:
    monkeypatch.setitem(sys.modules, "av", av_mod)
    with pytest.raises(ValueError, match="could not decode") as info:
        stt.decode_capped(b"junk")
    assert not isinstance(info.value, stt.AudioTooLong)


# ------------------------------------------------------------------ Whisper settings and warm-up
class _FakeWhisper:
    def __init__(self, path, **kw):
        self.kw, self.calls = kw, []

    def transcribe(self, samples, **kw):
        self.calls.append((len(samples), kw))
        return iter([SimpleNamespace(text=" what's the weather ")]), None


@pytest.fixture
def local_stt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> stt.LocalSTT:
    fw = types.ModuleType("faster_whisper")
    fw.WhisperModel = _FakeWhisper
    monkeypatch.setitem(sys.modules, "faster_whisper", fw)
    monkeypatch.setitem(sys.modules, "av", None)       # the WAV fast path must not touch FFmpeg
    (tmp_path / "base.en").mkdir()
    (tmp_path / "base.en" / "model.bin").write_bytes(b"")
    return stt.LocalSTT(tmp_path / "base.en", beam_size=1, cpu_threads=4)


def test_whisper_settings_bound_latency(local_stt: stt.LocalSTT) -> None:
    model = local_stt._model
    assert model.kw == {"device": "cpu", "compute_type": "int8", "cpu_threads": 4}
    t = local_stt.transcribe(to_wav(np.zeros(32_000, np.int16), 16_000))
    assert t.text == "what's the weather" and t.audio_s == 2.0
    n, kw = model.calls[-1]
    assert n == 32_000
    assert kw["language"] == "en" and kw["beam_size"] == 1 and kw["temperature"] == 0.0
    assert kw["without_timestamps"] and not kw["condition_on_previous_text"] and not kw["vad_filter"]


def test_whisper_warm_up_runs_once_on_a_second_of_silence(local_stt: stt.LocalSTT) -> None:
    local_stt.warm_up()
    assert [c[0] for c in local_stt._model.calls] == [16_000]


# ------------------------------------------------------------------ Piper cache and warm-up
@pytest.fixture
def piper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    said: list[str] = []

    class Voice:
        @staticmethod
        def load(path, config_path):
            return Voice()

        def synthesize(self, text, syn_config):
            said.append(text)
            time.sleep(0.02)
            return iter([SimpleNamespace(audio_int16_array=np.ones(100, np.int16), sample_rate=22_050)])

    mod = types.ModuleType("piper_tts")
    mod.PiperVoice = Voice
    mod.SynthesisConfig = lambda **kw: SimpleNamespace(**kw)
    monkeypatch.setitem(sys.modules, "piper_tts", mod)
    onnx = tmp_path / "en_GB-vctk-medium.onnx"
    onnx.write_bytes(b"")
    onnx.with_suffix(".onnx.json").write_text(json.dumps({"speaker_id_map": {"p254": 3}}), encoding="utf-8")
    return tts.PiperTTS(onnx, "p254"), said


def test_repeat_reply_is_not_synthesised_twice(piper) -> None:
    voice, said = piper
    first = voice.synthesize("Rain at four.")
    again = voice.synthesize("Rain at four.")
    assert said == ["Rain at four."] and again.latency_ms == 0 and np.array_equal(first.pcm, again.pcm)


def test_concurrent_wav_and_ogg_requests_synthesise_once(piper) -> None:
    voice, said = piper
    threads = [threading.Thread(target=voice.synthesize, args=("Very well.",)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert said == ["Very well."]


def test_cache_is_bounded(piper) -> None:
    voice, said = piper
    for i in range(tts.CACHE_SIZE + 1):
        voice.synthesize(f"line {i}")
    voice.synthesize("line 0")                       # evicted, so synthesised again
    assert said.count("line 0") == 2 and len(voice._recent) == tts.CACHE_SIZE


def test_tts_warm_up_is_not_cached(piper) -> None:
    voice, said = piper
    voice.warm_up()
    assert said == ["Very good."] and not voice._recent


# ------------------------------------------------------------------ speech server
def test_server_warm_up_is_best_effort() -> None:
    ok = SimpleNamespace(warm_up=lambda: None)
    boom = SimpleNamespace(warm_up=lambda: (_ for _ in ()).throw(RuntimeError("onnx")))
    server.warm_up(ok, boom)       # a failing warm-up is logged, not fatal
    server.warm_up(None, None)


def test_server_sends_waveform_only_for_ogg() -> None:
    pcm = np.zeros(2205, dtype=np.int16)
    speech = SimpleNamespace(duration_s=0.1, latency_ms=5, wav=lambda: to_wav(pcm, 22_050),
                             ogg_opus=lambda: b"OggS", waveform=lambda: bytes(256))
    fake = SimpleNamespace(name="v", synthesize=lambda text: speech)
    client = TestClient(server.build_app(SERVICE, None, fake))  # type: ignore[arg-type]
    auth = {"Authorization": f"Bearer {SERVICE}"}
    wav = client.post("/tts", json={"text": "Hello", "format": "wav"}, headers=auth)
    assert wav.status_code == 200 and wav.content.startswith(b"RIFF") and "X-Waveform" not in wav.headers
    ogg = client.post("/tts", json={"text": "Hello", "format": "ogg"}, headers=auth)
    assert len(base64.b64decode(ogg.headers["X-Waveform"])) == 256


# ------------------------------------------------------------------ speech client
def _client(handler) -> SpeechClient:
    return SpeechClient("http://voice:8300", SERVICE, transport=httpx.MockTransport(handler))


def test_client_uses_a_short_connect_timeout() -> None:
    c = _client(lambda r: httpx.Response(200))
    assert c._http.timeout.connect == 5 and c._http.timeout.read == 60
    asyncio.run(c.aclose())


@pytest.mark.parametrize("response", [
    httpx.Response(200, content=b"not json"),
    httpx.Response(200, json=["a list"]),
])
def test_client_malformed_transcript_is_unavailable(response) -> None:
    with pytest.raises(SpeechUnavailable):
        asyncio.run(_client(lambda r: response).transcribe(b"x"))


def test_client_wav_without_waveform_and_bad_waveform() -> None:
    async def go(headers):
        with speech_allowed():
            return await _client(lambda r: httpx.Response(200, content=b"RIFF", headers=headers)).synthesize("hi")

    assert asyncio.run(go({"X-Audio-Duration": "1.0"})).waveform == b""
    with pytest.raises(SpeechUnavailable):
        asyncio.run(go({"X-Waveform": "!!not base64!!"}))


# ------------------------------------------------------------------ orchestrator overlap
class _Alfred:
    address = "sir"

    async def respond(self, text, channel="discord_text"):
        await asyncio.sleep(0.05)
        return Reply("Rain at four.", speakable="Rain at four?")


class _Discord:
    def __init__(self, log: list) -> None:
        self.log = log

    async def send_text(self, text):
        await asyncio.sleep(0.02)
        self.log.append("heard")

    async def send_reply(self, reply):
        await asyncio.sleep(0.05)
        self.log.append("reply")

    async def send_voice(self, audio):
        self.log.append("voice")


def _voice_handler(audio_output: str, log: list) -> VoiceHandler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/stt":
            return httpx.Response(200, json={"text": "weather"})
        log.append("tts:" + json.loads(request.content)["format"])
        return httpx.Response(200, content=b"AUDIO", headers={"X-Waveform": base64.b64encode(bytes(256)).decode()})

    h = VoiceHandler(_client(handler), _Alfred(), audio_output,  # type: ignore[arg-type]
                     SimpleNamespace(record=lambda *a, **k: None))  # type: ignore[arg-type]
    h.discord = _Discord(log)
    return h


def test_mic_synthesises_while_discord_posts_and_keeps_order() -> None:
    log: list = []
    h = _voice_handler("both", log)

    async def go():
        with speech_allowed():
            return await h.handle_mic(b"RIFF", True)

    res = asyncio.run(go())
    assert res.wav == b"AUDIO" and res.follow_up
    discord = [e for e in log if not e.startswith("tts")]
    assert discord == ["heard", "reply", "voice"], "Discord still sees Heard, reply, voice message in order"
    assert log.index("tts:wav") < log.index("reply"), "the laptop's audio is synthesised while the reply posts"


def test_mic_outside_a_request_still_cannot_speak() -> None:
    from app.speech import SpeakingNotAllowed

    h = _voice_handler("local", [])
    with pytest.raises(SpeakingNotAllowed):
        asyncio.run(h.handle_mic(b"RIFF", True))


# ------------------------------------------------------------------ listener client
def test_listener_client_fails_fast_when_alfred_is_down() -> None:
    from voice.main import AlfredClient

    c = AlfredClient("http://127.0.0.1:8100", "x" * 32)
    assert c._http.timeout.connect == 5 and c._http.timeout.read == 120
