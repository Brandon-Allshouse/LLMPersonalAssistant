"""Native voice listener: "Hey Alfred" -> record one request -> Alfred -> play the reply.

Runs on the Windows laptop outside Docker (spec section 4)::

    .venv\\Scripts\\python -m voice.main                 # listen
    .venv\\Scripts\\python -m voice.main --test-mic      # show mic levels and wake-word scores
    .venv\\Scripts\\python -m voice.main --record-bench  # record phrases for the STT benchmark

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
    def read(self, timeout: float = 5.0) -> np.ndarray: ...


class SpeechProb(Protocol):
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
    """Talks to the orchestrator's ``/api/voice`` on localhost.

    Args:
        port: ``ORCHESTRATOR_PORT``.
        token: ``VOICE_API_TOKEN`` (only valid for ``/api/voice``).
    """

    def __init__(self, port: int, token: str) -> None:
        import httpx

        self._http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=120,
                                  headers={"Authorization": f"Bearer {token}"})

    def ask(self, wav: bytes, has_speaker: bool) -> dict[str, Any]:
        """Send one recorded request; return Alfred's answer.

        Raises:
            httpx.HTTPError: If Alfred is unreachable or refuses the request.
        """
        r = self._http.post("/api/voice", content=wav, headers={
            "Content-Type": "audio/wav", "X-Has-Speaker": "1" if has_speaker else "0"})
        r.raise_for_status()
        return r.json()


def listen(models_dir: Path, client: AlfredClient, wake: WakeConfig, device: int | None) -> None:
    """The main loop. Runs until Ctrl+C."""
    import httpx

    from .audio_io import Microphone, has_output_device, play
    from .wakeword import SpeechDetector, WakeWord

    ww = WakeWord(models_dir, wake.model, wake.threshold)
    vad = SpeechDetector(models_dir)
    speaker = has_output_device()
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


def test_mic(models_dir: Path, wake: WakeConfig, device: int | None, seconds: float = 15) -> None:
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


def record_bench(models_dir: Path, wake: WakeConfig, device: int | None) -> None:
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


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the chosen mode."""
    ap = argparse.ArgumentParser(description="Alfred's native voice listener")
    ap.add_argument("--test-mic", action="store_true", help="show levels and wake-word scores")
    ap.add_argument("--record-bench", action="store_true", help="record phrases for the STT benchmark")
    ap.add_argument("--device", type=int, default=None, help="input device index (python -m sounddevice)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    cfg = load_voice_config(ROOT / "config" / "voice.yaml")
    models = ROOT / "data" / "voice-models"
    if args.test_mic:
        test_mic(models, cfg.wake, args.device)
        return 0
    if args.record_bench:
        record_bench(models, cfg.wake, args.device)
        return 0
    env = read_env(ROOT / ".env")
    token = env.get("VOICE_API_TOKEN", "")
    if len(token) < 24:
        print("VOICE_API_TOKEN is missing from .env (see .env.example).")
        return 1
    try:
        listen(models, AlfredClient(int(env.get("ORCHESTRATOR_PORT", "8100")), token), cfg.wake, args.device)
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
