"""Native voice listener: "Hey Alfred" -> record one request -> Alfred -> play the reply.

Runs natively on the Windows laptop (Docker Desktop can't reach the mic), and
in the ``voice-listener`` container on the Pi with ``/dev/snd`` (spec section 4)::

    .venv\\Scripts\\python -m voice.main                 # listen
    .venv\\Scripts\\python -m voice.main --test-mic      # show mic levels and wake-word scores
    .venv\\Scripts\\python -m voice.main --record-bench  # record phrases for the STT benchmark
    python -m voice.main --selftest                      # models load, Alfred reachable, audio devices

Settings: on the laptop they come from the root ``.env`` and ``config/``; in
the container, from environment variables (``ALFRED_URL``, ``VOICE_API_TOKEN``,
``VOICE_CONFIG``, ``VOICE_MODELS_DIR``, ``LISTENER_DEVICE``,
``LISTENER_LOCAL_OUTPUT``), so the container never sees the whole ``.env``.

Flow per request: the wake word fires -> a short, quiet chime -> record until
the owner stops talking (Silero VAD, at most 15 s) -> POST the WAV to Alfred
at ``http://127.0.0.1:<ORCHESTRATOR_PORT>/api/voice`` with ``VOICE_API_TOKEN``
-> play the WAV Alfred sends back (if any).

This program never speaks on its own: it only plays audio that came back as
the answer to a request it just sent (spec section 3).
"""

from __future__ import annotations

import argparse
import base64
import logging
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Protocol

import numpy as np

from .audio import SAMPLE_RATE, Endpointer, apply_gain, auto_gain, chime, from_wav, to_wav
from .config import WakeConfig, load_voice_config

ROOT = Path(__file__).resolve().parents[1]
log = logging.getLogger("alfred.listener")


class FrameSource(Protocol):
    """Anything that yields 80 ms int16 frames (the microphone, or a fake in tests)."""

    def read(self, timeout: float = 5.0) -> np.ndarray: ...


class SpeechProb(Protocol):
    """Anything that scores a frame's speech probability (Silero VAD, or a fake in tests)."""

    def prob(self, frame: np.ndarray) -> float: ...
    def reset(self) -> None: ...


def read_env(path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines from the root ``.env`` (no expansion, quotes stripped)."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def record_request(mic: FrameSource, vad: SpeechProb, wake: WakeConfig,
                   gain: float = 1.0) -> tuple[np.ndarray | None, dict[str, float]]:
    """Record from the wake word until the owner stops talking.

    Audio that arrived while the chime played is kept, so "Hey Alfred, what's
    the weather" said in one breath still works. ``gain`` boosts a quiet mic
    before speech detection and in the clip sent to Alfred.

    Returns:
        ``(samples or None if nobody spoke before start_timeout_s, stats)`` where
        stats holds the loudest boosted level and best speech score, for diagnosis.
    """
    vad.reset()
    ep = Endpointer(wake.vad_threshold, wake.silence_end_ms, wake.start_timeout_s, wake.max_record_s)
    frames: list[np.ndarray] = []
    stats = {"gain": round(gain, 1), "level": 0.0, "speech": 0.0}
    while True:
        frame = apply_gain(mic.read(), gain)
        frames.append(frame)
        prob = vad.prob(frame)
        stats["level"] = max(stats["level"], float(np.abs(frame).max()))
        stats["speech"] = max(stats["speech"], round(prob, 2))
        state = ep.feed(prob)
        if state == "done":
            return np.concatenate(frames), stats
        if state == "timeout":
            return None, stats


MAX_FOLLOW_UPS = 5


def run_conversation(first: np.ndarray, send: Callable[[np.ndarray], dict[str, Any] | None],
                     answer: Callable[[], np.ndarray | None], max_turns: int = MAX_FOLLOW_UPS + 1) -> int:
    """One wake-word conversation: send the request, and while Alfred's reply is a
    question, record the owner's answer (no wake word) and send that too.

    Args:
        first: The request recorded after the wake word.
        send: Sends a clip, plays the reply; returns Alfred's response, or None on failure.
        answer: Records the owner's answer; None if they said nothing.
        max_turns: Hard cap so a chain of questions can't keep the mic open forever.

    Returns:
        How many clips were sent.
    """
    clip: np.ndarray | None = first
    turns = 0
    while clip is not None and turns < max_turns:
        res = send(clip)
        turns += 1
        if not res or not res.get("follow_up"):
            break
        clip = answer()
    return turns


class AlfredClient:
    """Talks to the orchestrator's ``/api/voice`` endpoints.

    Args:
        base_url: ``http://127.0.0.1:<ORCHESTRATOR_PORT>`` on the laptop, ``http://alfred:8100`` in the Pi container.
        token: ``VOICE_API_TOKEN`` (only valid for ``/api/voice*``).
    """

    def __init__(self, base_url: str, token: str) -> None:
        import httpx

        # One client for the listener's lifetime: keep-alive saves a connection set-up per request.
        # Connecting should be instant (localhost / the Pi's compose network), so a stopped Alfred
        # is reported in seconds; reading allows for Alfred thinking and synthesising a long reply.
        self._http = httpx.Client(base_url=base_url, timeout=httpx.Timeout(120, connect=5),
                                  headers={"Authorization": f"Bearer {token}"})

    def healthy(self) -> bool:
        """True if Alfred answers (``/health`` needs no token)."""
        import httpx

        try:
            return self._http.get("/health", timeout=5).status_code == 200
        except httpx.HTTPError:
            return False

    def listening(self) -> None:
        """Ask Alfred to post "🎙 Listening…" (used when there is no local speaker for a chime)."""
        import httpx

        try:
            self._http.post("/api/voice/listening", timeout=5)
        except httpx.HTTPError:
            pass   # the request itself still goes through; this is only a courtesy

    def ask(self, wav: bytes, has_speaker: bool) -> dict[str, Any]:
        """Send one recorded request; return Alfred's answer.

        Raises:
            httpx.HTTPError: If Alfred is unreachable or refuses the request.
        """
        r = self._http.post("/api/voice", content=wav, headers={
            "Content-Type": "audio/wav", "X-Has-Speaker": "1" if has_speaker else "0"})
        r.raise_for_status()
        return r.json()


def listen(models_dir: Path, client: AlfredClient, wake: WakeConfig, device: int | str | None,
           local_output: bool = True) -> None:
    """The main loop. Runs until Ctrl+C.

    ``local_output=False`` (the Pi, no speaker): no chime; Alfred posts "🎙 Listening…" in Discord instead.
    """
    import httpx

    from .audio_io import Microphone, has_output_device, play
    from .wakeword import SpeechDetector, WakeWord

    ww = WakeWord(models_dir, wake.model, wake.threshold)
    vad = SpeechDetector(models_dir)
    speaker = local_output and has_output_device()
    ding = chime()
    follow_up_cfg = wake.model_copy(update={"start_timeout_s": wake.follow_up_timeout_s})
    with Microphone(device) as mic:
        print(f"Listening for the wake word ({wake.model}). Ctrl+C to stop."
              + ("" if speaker else " No speaker found: replies go to Discord."), flush=True)
        recent: deque[np.ndarray] = deque(maxlen=25)   # last 2 s: the wake word itself
        while True:
            frame = mic.read()
            recent.append(frame)
            if not ww.heard(frame):
                continue
            # How loud the owner's voice arrives, judged from the wake word just spoken.
            gain = auto_gain(max(float(np.abs(f).max()) for f in recent), max_gain=wake.max_gain)
            if wake.chime and speaker:
                play(ding, 22_050)           # frames keep queueing meanwhile and are recorded
            elif not speaker:
                client.listening()           # spec section 11: no speaker -> a Discord "Listening…" note
            pcm, stats = record_request(mic, vad, wake, gain)
            if pcm is None:
                print(f"(nothing heard: gain x{stats['gain']}, loudest {int(stats['level'])}, best speech score "
                      f"{stats['speech']:.2f}, needs {wake.vad_threshold}). Run with --test-mic to check the mic.",
                      flush=True)
            else:
                def send(clip: np.ndarray) -> dict[str, Any] | None:
                    started = time.perf_counter()
                    try:
                        res = client.ask(to_wav(clip, SAMPLE_RATE), speaker)
                    except httpx.HTTPError as exc:
                        print(f"Alfred is unreachable ({type(exc).__name__}). Is Docker running?", flush=True)
                        return None
                    print(f"You: {res.get('heard') or '(unclear)'}\nAlfred: {res.get('reply', '')}  "
                          f"[{time.perf_counter() - started:.1f}s]", flush=True)
                    if res.get("audio_wav_b64"):
                        out, rate = from_wav(base64.b64decode(res["audio_wav_b64"]))
                        play(out, rate)
                    return res

                def answer() -> np.ndarray | None:
                    # Alfred asked a question: listen for the answer without the wake word.
                    mic.drain()              # drop Alfred's own voice
                    if wake.chime and speaker:
                        play(ding, 22_050)
                    clip, _ = record_request(mic, vad, follow_up_cfg, gain)
                    if clip is None:
                        print("(no answer; say the wake word when you need me)", flush=True)
                    return clip

                run_conversation(pcm, send, answer if wake.follow_up else (lambda: None))
            mic.drain()                      # discard anything captured while Alfred spoke
            ww.reset()


def test_mic(models_dir: Path, wake: WakeConfig, device: int | str | None, seconds: float = 15) -> None:
    """Print the mic level, speech probability and wake-word score, to tune thresholds."""
    from .audio_io import Microphone
    from .wakeword import SpeechDetector, WakeWord

    ww, vad = WakeWord(models_dir, wake.model, wake.threshold), SpeechDetector(models_dir)
    print(f"Say the wake word ({wake.model}) and a request a few times. Showing {seconds:.0f}s of audio.\n"
          "Talking normally should reach a level of a few hundred or more; 'boosted speech' is what Alfred\n"
          f"uses (it should pass {wake.vad_threshold} while you talk).")
    with Microphone(device) as mic:
        end, recent = time.time() + seconds, deque(maxlen=25)
        while time.time() < end:
            f = mic.read()
            recent.append(int(np.abs(f).max()))
            gain = auto_gain(max(recent), max_gain=wake.max_gain)
            level, score = int(np.abs(f).max()), ww.score(f)
            mark = "  <== WAKE" if score >= wake.threshold else ""
            print(f"level {level:>5}  boosted speech {vad.prob(apply_gain(f, gain)):.2f} (x{gain:4.1f})  "
                  f"wake {score:.2f}{mark}", flush=True)


def record_bench(models_dir: Path, wake: WakeConfig, device: int | str | None) -> None:
    """Record the benchmark phrases into ``data/voice-bench`` (NN.wav + NN.txt)."""
    from .audio_io import Microphone
    from .bench import PHRASES
    from .wakeword import SpeechDetector

    out = ROOT / "data" / "voice-bench"
    out.mkdir(parents=True, exist_ok=True)
    vad = SpeechDetector(models_dir)
    with Microphone(device) as mic:
        for i, phrase in enumerate(PHRASES, 1):
            input(f"\n[{i}/{len(PHRASES)}] Press Enter, then say:\n    {phrase}\n")
            mic.drain()
            pcm, _ = record_request(mic, vad, wake)
            if pcm is None:
                print("Didn't hear anything; skipped.")
                continue
            (out / f"{i:02d}.wav").write_bytes(to_wav(pcm, SAMPLE_RATE))
            (out / f"{i:02d}.txt").write_text(phrase, encoding="utf-8")
            print(f"Saved {len(pcm) / SAMPLE_RATE:.1f}s.")
    print(f"\nDone. Recordings are in {out} (git-ignored).")


def settings_from(env_file: dict[str, str], environ: dict[str, str]) -> dict[str, Any]:
    """Listener settings: process environment first (the Pi container), then the root ``.env`` (the laptop)."""
    def pick(key: str, default: str = "") -> str:
        return environ.get(key) or env_file.get(key) or default

    device = pick("LISTENER_DEVICE")
    return {
        "url": pick("ALFRED_URL", f"http://127.0.0.1:{pick('ORCHESTRATOR_PORT', '8100')}"),
        "token": pick("VOICE_API_TOKEN"),
        "config": Path(pick("VOICE_CONFIG", str(ROOT / "config" / "voice.yaml"))),
        "models": Path(pick("VOICE_MODELS_DIR", str(ROOT / "data" / "voice-models"))),
        "device": (int(device) if device.isdigit() else device) or None,
        "local_output": pick("LISTENER_LOCAL_OUTPUT", "1") not in {"0", "false", "no"},
    }


def selftest(s: dict[str, Any]) -> int:
    """Check what can be checked without speaking: models, Alfred, token, audio devices. Exit 0 if usable."""
    import httpx

    ok = True
    cfg = load_voice_config(s["config"])
    try:
        from .wakeword import SpeechDetector, WakeWord

        WakeWord(s["models"], cfg.wake.model, cfg.wake.threshold)
        SpeechDetector(s["models"])
        print(f"ok    wake word '{cfg.wake.model}' and speech detector load")
    except (FileNotFoundError, ImportError) as exc:
        print(f"FAIL  models: {exc}")
        ok = False
    client = AlfredClient(s["url"], s["token"])
    if client.healthy():
        print(f"ok    Alfred reachable at {s['url']}")
    else:
        print(f"FAIL  Alfred not reachable at {s['url']}")
        ok = False
    try:
        # An empty body is rejected after authentication: 401 means a bad token, anything else means it was accepted.
        r = client._http.post("/api/voice/listening", headers={"X-Selftest": "1"}, timeout=10)
        good = r.status_code != 401
        print(f"{'ok  ' if good else 'FAIL'}  voice token {'accepted' if good else 'refused (check VOICE_API_TOKEN)'}")
        ok &= good
    except httpx.HTTPError as exc:
        print(f"FAIL  token check: {type(exc).__name__}")
        ok = False
    try:
        import sounddevice as sd

        inputs = [d["name"] for d in sd.query_devices() if d["max_input_channels"] > 0]
        print(f"{'ok  ' if inputs else 'warn'}  {len(inputs)} input device(s){': ' + ', '.join(inputs[:4]) if inputs else ' (plug in the USB mic)'}")
    except (ImportError, OSError) as exc:
        print(f"warn  audio system unavailable here ({type(exc).__name__}); fine on a machine without a mic")
    print("SELFTEST PASSED" if ok else "SELFTEST FAILED")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the chosen mode."""
    import os

    ap = argparse.ArgumentParser(description="Alfred's voice listener")
    ap.add_argument("--test-mic", action="store_true", help="show levels and wake-word scores")
    ap.add_argument("--record-bench", action="store_true", help="record phrases for the STT benchmark")
    ap.add_argument("--selftest", action="store_true", help="check models, Alfred and audio devices, then exit")
    ap.add_argument("--device", default=None, help="input device index or name (python -m sounddevice)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    s = settings_from(read_env(ROOT / ".env"), dict(os.environ))
    if args.device is not None:
        s["device"] = int(args.device) if str(args.device).isdigit() else args.device
    cfg = load_voice_config(s["config"])
    if args.selftest:
        return selftest(s)
    if args.test_mic:
        test_mic(s["models"], cfg.wake, s["device"])
        return 0
    if args.record_bench:
        record_bench(s["models"], cfg.wake, s["device"])
        return 0
    if len(s["token"]) < 24:
        print("VOICE_API_TOKEN is missing (see .env.example).")
        return 1
    try:
        listen(s["models"], AlfredClient(s["url"], s["token"]), cfg.wake, s["device"], s["local_output"])
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
