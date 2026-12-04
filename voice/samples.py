"""Voice audition (spec section 2): the same sentence in every downloaded en_GB male voice.

Run inside the voice container, writing to ``data/voice-samples``::

    docker compose run --rm --no-deps -v ./data/voice-samples:/out voice python -m voice.samples

Listen, pick one, and put its name (and speaker, for multi-speaker voices)
in ``config/voice.yaml`` under ``tts``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .tts import PiperTTS, TTSUnavailable

SENTENCE = ("Good evening, Master Brandon. Light rain is expected after four, so an umbrella would be wise. "
            "I've added eggs to the shopping list.")

# Male speakers inside multi-speaker voices (single-speaker voices use None).
MALE_SPEAKERS: dict[str, list[str | None]] = {
    "en_GB-alan-medium": [None],
    "en_GB-northern_english_male-medium": [None],
    "en_GB-semaine-medium": ["spike", "obadiah"],
    "en_GB-vctk-medium": ["p232", "p243", "p254", "p258"],
}


def main() -> int:
    """Write ``<voice>[_<speaker>].wav`` for each candidate into ``/out``."""
    models, out = Path("/models/piper"), Path("/out")
    out.mkdir(exist_ok=True)
    for voice, speakers in MALE_SPEAKERS.items():
        for spk in speakers:
            try:
                tts = PiperTTS(models / f"{voice}.onnx", spk)
            except TTSUnavailable as exc:
                print(f"skip {voice} {spk or ''}: {exc}")
                continue
            speech = tts.synthesize(SENTENCE)
            name = voice + (f"_{spk}" if spk else "") + ".wav"
            (out / name).write_bytes(speech.wav())
            print(f"{name:<45} {speech.duration_s:4.1f}s  (took {speech.latency_ms} ms)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
