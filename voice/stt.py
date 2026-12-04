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
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .audio import SAMPLE_RATE, from_wav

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
        model_dir: Folder with ``model.bin``, ``config.json``, ``tokenizer.json`` (``vocabulary.txt`` optional).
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

    def _run(self, samples: np.ndarray, vad: bool) -> str:
        """Decode float32 16 kHz samples to text (caller holds no lock; this takes it)."""
        with self._lock:
            # temperature=0.0 turns off Whisper's temperature fallback, which re-decodes a
            # "low-confidence" clip up to five more times: on a far-field mic that fires often
            # and multiplies latency, while for a short command it rarely improves the words.
            segments, _ = self._model.transcribe(samples, language="en", beam_size=self._beam, temperature=0.0,
                                                 condition_on_previous_text=False, without_timestamps=True,
                                                 vad_filter=vad)
            return " ".join(s.text.strip() for s in segments).strip()

    def warm_up(self) -> None:
        """Run one tiny transcription so the first real request doesn't pay CTranslate2's one-off setup."""
        self._run(np.zeros(SAMPLE_RATE, dtype=np.float32), vad=False)

    def transcribe(self, audio: bytes) -> Transcript:
        """Transcribe any audio format ffmpeg can decode (WAV, OGG/Opus, MP3, M4A...).

        The listener's 16 kHz mono 16-bit WAV is read directly (no FFmpeg); anything else
        goes through :func:`decode_capped`, which stops as soon as the audio runs too long.

        Raises:
            AudioTooLong: If the audio runs past :data:`MAX_AUDIO_S`.
            ValueError: If the bytes can't be decoded as audio.

        Security: ``audio`` is untrusted (Discord voice notes). It is only ever parsed by the
        stdlib ``wave`` module or FFmpeg inside this sandboxed container, and decoding is capped.
        """
        start = time.perf_counter()
        samples = wav_16k(audio)
        if samples is None:
            samples = decode_capped(audio)
        audio_s = len(samples) / SAMPLE_RATE
        if audio_s > MAX_AUDIO_S:
            raise AudioTooLong(f"{audio_s:.0f}s is longer than {MAX_AUDIO_S}s")
        text = self._run(samples, vad=audio_s > 20)
        return Transcript(text, round(audio_s, 2), int((time.perf_counter() - start) * 1000))


def wav_16k(audio: bytes) -> np.ndarray | None:
    """Fast path: float32 samples from a 16 kHz, mono, 16-bit PCM WAV; None for anything else.

    This is exactly what the native listener sends, so the common case skips FFmpeg
    (and its resampler) entirely. Any other WAV, or a malformed one, returns None and
    is left to :func:`decode_capped`.
    """
    if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return None
    try:
        pcm, rate = from_wav(audio)
    except (wave.Error, ValueError, EOFError):
        return None
    if rate != SAMPLE_RATE:
        return None
    if len(pcm) > (MAX_AUDIO_S + 1) * SAMPLE_RATE:
        raise AudioTooLong(f"{len(pcm) / SAMPLE_RATE:.0f}s is longer than {MAX_AUDIO_S}s")
    return pcm.astype(np.float32) / 32768.0


def decode_capped(audio: bytes, max_s: float = MAX_AUDIO_S) -> np.ndarray:
    """Decode any FFmpeg-readable audio to float32 16 kHz mono, stopping once it passes ``max_s``.

    faster-whisper's own ``decode_audio`` decodes the whole file before anyone can check its
    length; a tiny low-bitrate Opus file can hold hours of audio, i.e. gigabytes of samples.
    This stops one second past the cap instead, so memory stays bounded.

    Raises:
        AudioTooLong: If the audio runs past ``max_s``.
        ValueError: If the bytes can't be decoded as audio (PyAV raises many types).
    """
    import av  # bundled FFmpeg; only in the container

    limit = int((max_s + 1) * SAMPLE_RATE)
    parts: list[np.ndarray] = []
    total = 0
    try:
        with av.open(io.BytesIO(audio), mode="r", metadata_errors="ignore") as container:
            if not container.streams.audio:
                raise ValueError("no audio stream")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            frames = container.decode(audio=0)
            while True:
                try:
                    frame = next(frames)
                except StopIteration:
                    frame = None
                except av.error.InvalidDataError:
                    continue                 # skip a corrupt packet, as faster-whisper does
                for out in resampler.resample(frame):
                    chunk = out.to_ndarray().reshape(-1)
                    parts.append(chunk)
                    total += chunk.size
                    if total > limit:
                        raise AudioTooLong(f"longer than {max_s:.0f}s")
                if frame is None:
                    break
    except AudioTooLong:
        raise
    except Exception as exc:  # noqa: BLE001 - PyAV raises many types for malformed input
        raise ValueError("could not decode audio") from exc
    if not parts:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(parts).astype(np.float32) / 32768.0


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
