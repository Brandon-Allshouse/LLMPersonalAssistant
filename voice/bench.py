"""Speech-to-text benchmark (spec section 11): latency and accuracy per Whisper model.

Run inside the voice container (it has the models and libraries)::

    docker compose run --rm --no-deps voice python -m voice.bench

Test audio comes from two places:

* **Real recordings** in ``/bench`` (``data/voice-bench``): ``NN.wav`` with the
  words actually read in ``NN.txt``. Make them with
  ``python -m voice.main --record-bench`` on the laptop. These are what count.
* **Synthetic** phrases spoken by the Piper voice: clean audio, so a floor for
  latency and an optimistic view of accuracy. Used when there are no recordings.

Accuracy is word error rate (WER) after lower-casing and dropping punctuation.
"""

from __future__ import annotations

import argparse
import re
import statistics
import sys
from pathlib import Path

from .config import load_voice_config
from .stt import LocalSTT, STTUnavailable

PHRASES = [
    "What's the weather like today?",
    "Remind me to call Mom at five thirty.",
    "Add eggs and milk to the shopping list.",
    "Good morning, Alfred.",
    "Will it rain this afternoon?",
    "Give me a recipe for chicken parmesan for four people.",
    "What's on my shopping list?",
    "Remind me to take the bins out every Tuesday at seven.",
    "Do I have any urgent emails?",
    "What should I wear today?",
]

TARGET_MS = 2000


_NUMBERS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty".split())}
_NUMBERS.update({"thirty": "30", "forty": "40", "fifty": "50"})
# Spellings that are the same word for our purposes (a British voice says "Mum").
_SAME = {"mum": "mom", "o'clock": ""}


def words(text: str) -> list[str]:
    """Normalised words: lower case, no punctuation, numbers as digits ("five thirty" == "5:30")."""
    t = re.sub(r"(\d)[.:](\d)", r"\1 \2", text.lower().replace("-", " "))
    out = []
    for w in re.sub(r"[^a-z0-9' ]+", " ", t).split():
        w = _SAME.get(w, _NUMBERS.get(w, w))
        if w:
            out.append(w)
    return out


def wer(ref: str, hyp: str) -> float:
    """Word error rate: word-level edit distance / reference length."""
    r, h = words(ref), words(hyp)
    if not r:
        return 0.0 if not h else 1.0
    prev = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        cur = [i]
        for j, hw in enumerate(h, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (rw != hw)))
        prev = cur
    return prev[-1] / len(r)


def load_recordings(folder: Path) -> list[tuple[str, bytes]]:
    """(reference text, WAV bytes) pairs from ``NN.wav`` + ``NN.txt`` files."""
    out = []
    for wav in sorted(folder.glob("*.wav")):
        txt = wav.with_suffix(".txt")
        if txt.exists():
            out.append((txt.read_text(encoding="utf-8").strip(), wav.read_bytes()))
    return out


def synthetic(models: Path, voice: str, speaker: str | None) -> list[tuple[str, bytes]]:
    """The fixed phrases spoken by the configured Piper voice."""
    from .tts import PiperTTS

    tts = PiperTTS(models / "piper" / f"{voice}.onnx", speaker)
    return [(p, tts.synthesize(p).wav()) for p in PHRASES]


def run(models: Path, model_names: list[str], clips: list[tuple[str, bytes]], threads: int) -> list[dict]:
    """Transcribe every clip with every model; return one summary row per model."""
    rows = []
    for name in model_names:
        try:
            stt = LocalSTT(models / "whisper" / name, beam_size=1, cpu_threads=threads)
        except STTUnavailable as exc:
            print(f"  skip {name}: {exc}")
            continue
        stt.transcribe(clips[0][1])            # warm-up: first call pays one-off costs
        lat, errs = [], []
        for ref, audio in clips:
            t = stt.transcribe(audio)
            lat.append(t.latency_ms)
            errs.append(wer(ref, t.text))
            print(f"  [{name}] {t.latency_ms:>5} ms  WER {errs[-1]:.0%}  {t.text!r}")
        rows.append({"model": name, "median_ms": int(statistics.median(lat)), "max_ms": max(lat),
                     "wer": statistics.mean(errs)})
    return rows


def main(argv: list[str] | None = None) -> int:
    """Run the benchmark and print a table with a recommendation."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--models", nargs="*", default=["base.en", "small.en"])
    ap.add_argument("--threads", type=int, default=4)
    args = ap.parse_args(argv)
    models = Path("/models")
    cfg = load_voice_config(Path("/config/voice.yaml"))
    clips = load_recordings(Path("/bench"))
    source = f"{len(clips)} real recording(s)"
    if not clips:
        clips, source = synthetic(models, cfg.tts.voice, cfg.tts.speaker), "synthetic Piper phrases"
    print(f"Benchmarking on {source}\n")
    rows = run(models, args.models, clips, args.threads)
    print(f"\n{'model':<10}{'median':>9}{'max':>9}{'WER':>7}")
    for r in rows:
        print(f"{r['model']:<10}{r['median_ms']:>7}ms{r['max_ms']:>7}ms{r['wer']:>7.0%}")
    ok = [r for r in rows if r["median_ms"] < TARGET_MS]
    if ok:
        best = min(ok, key=lambda r: (round(r["wer"], 2), r["median_ms"]))
        print(f"\nRecommended: {best['model']} (under {TARGET_MS} ms with the lowest error rate).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

