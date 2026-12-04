"""Speech-to-text backends (spec section 11). Runs inside the ``voice`` container.

``local`` uses faster-whisper (CTranslate2, int8 on the CPU) with a model
folder from ``data/voice-models/whisper/<name>``. Audio never leaves the
machine. ``cloud`` is a deliberate placeholder: it needs a provider account,
an API key and an egress rule, and the local benchmark already meets the
spec's 2-second target, so it is not wired up (see README).
"""

from __future__ import annotations

import io
import threading
import time
from dataclasses import dataclass
from pathlib import Path

MAX_AUDIO_S = 120          # Discord voice notes longer than this are refused


class AudioTooLong(ValueError):
    """The audio is longer than :data:`MAX_AUDIO_S`."""


class STTUnavailable(RuntimeError):
    """The configured backend can't run (missing model, or cloud not configured)."""


@dataclass(frozen=True)
class Transcript:
    """One transcription: the text, the audio length, and how long it took."""

    text: str
    audio_s: float
    latency_ms: int


class LocalSTT:
    """faster-whisper on the CPU.

    Args:
        model_dir: Folder with ``model.bin``, ``config.json``, ``tokenizer.json``, ``vocabulary.txt``.
        beam_size: 1 is fastest; a little accuracy for a lot of speed on short commands.
        cpu_threads: CTranslate2 threads.

    Raises:
        STTUnavailable: If the model folder is missing.
    """

    def __init__(self, model_dir: Path, beam_size: int = 1, cpu_threads: int = 4) -> None:
        if not (model_dir / "model.bin").exists():
            raise STTUnavailable(f"no Whisper model in {model_dir} (run tools/voice_models.py)")
        from faster_whisper import WhisperModel  # heavy import, only in the container

        self.name = model_dir.name
        self._model = WhisperModel(str(model_dir), device="cpu", compute_type="int8", cpu_threads=cpu_threads)
        self._beam = beam_size
        self._lock = threading.Lock()   # one transcription at a time; CTranslate2 already uses every thread

    def transcribe(self, audio: bytes) -> Transcript:
        """Transcribe any audio format ffmpeg can decode (WAV, OGG/Opus, MP3, M4A...).

        Raises:
            AudioTooLong: If the audio runs past :data:`MAX_AUDIO_S`.
            ValueError: If the bytes can't be decoded as audio.
        """
        from faster_whisper.audio import decode_audio

        start = time.perf_counter()
        try:
            samples = decode_audio(io.BytesIO(audio), sampling_rate=16_000)
        except Exception as exc:  # PyAV raises many types for malformed input
            raise ValueError("could not decode audio") from exc
        audio_s = len(samples) / 16_000
        if audio_s > MAX_AUDIO_S:
            raise AudioTooLong(f"{audio_s:.0f}s is longer than {MAX_AUDIO_S}s")
        with self._lock:
            segments, _ = self._model.transcribe(samples, language="en", beam_size=self._beam,
                                                 condition_on_previous_text=False, without_timestamps=True,
                                                 vad_filter=audio_s > 20)
            text = " ".join(s.text.strip() for s in segments).strip()
        return Transcript(text, round(audio_s, 2), int((time.perf_counter() - start) * 1000))


def make_stt(backend: str, models_dir: Path, model: str, beam_size: int, cpu_threads: int) -> LocalSTT:
    """Build the configured backend.

    Raises:
        STTUnavailable: For ``cloud`` (not configured) or an unknown backend.
    """
    if backend == "local":
        return LocalSTT(models_dir / "whisper" / model, beam_size, cpu_threads)
    if backend == "cloud":
        raise STTUnavailable("STT_BACKEND=cloud is not configured; local Whisper meets the latency target")
    raise STTUnavailable(f"unknown STT_BACKEND {backend!r}")
