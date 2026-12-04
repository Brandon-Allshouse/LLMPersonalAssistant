"""Small, dependency-light audio helpers shared by the server and the listener.

Only the standard library and numpy: WAV encode/decode, the chime, the
Discord voice-message waveform, and the silence-based endpointer that decides
when the owner has stopped talking.
"""

from __future__ import annotations

import io
import wave
from dataclasses import dataclass, field

import numpy as np

SAMPLE_RATE = 16_000      # wake word, VAD and Whisper all want 16 kHz mono
FRAME = 1280              # 80 ms at 16 kHz: openWakeWord's native chunk


def to_wav(pcm: np.ndarray, rate: int) -> bytes:
    """16-bit mono PCM samples -> WAV bytes."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.asarray(pcm, dtype=np.int16).tobytes())
    return buf.getvalue()


def from_wav(data: bytes) -> tuple[np.ndarray, int]:
    """WAV bytes -> (int16 mono samples, sample rate).

    Raises:
        ValueError: If the WAV isn't 16-bit mono.
    """
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError("expected 16-bit mono WAV")
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16), w.getframerate()


def auto_gain(reference_peak: float, target: float = 8000, max_gain: float = 30.0) -> float:
    """Digital gain that brings a quiet mic up to a usable level.

    ``reference_peak`` is the loudest sample while the owner said the wake word,
    i.e. how loud their voice actually arrives. Laptop mic arrays often deliver
    speech peaking in the low hundreds, which speech detection treats as silence.
    """
    if reference_peak <= 0:
        return max_gain
    return float(min(max(target / reference_peak, 1.0), max(max_gain, 1.0)))


def apply_gain(pcm: np.ndarray, gain: float) -> np.ndarray:
    """Amplify int16 samples, clipping instead of wrapping around."""
    if gain == 1.0:
        return pcm
    return np.clip(pcm.astype(np.float32) * gain, -32768, 32767).astype(np.int16)


def chime(rate: int = 22_050, volume: float = 0.12) -> np.ndarray:
    """A short, quiet two-note chime (about 0.25 s) as int16 samples."""
    out = []
    for freq, dur in ((880.0, 0.11), (1320.0, 0.14)):
        t = np.arange(int(rate * dur)) / rate
        env = np.minimum(1, np.minimum(t, dur - t) / 0.015)   # 15 ms fade in/out: no clicks
        out.append(np.sin(2 * np.pi * freq * t) * env)
    return (np.concatenate(out) * volume * 32767).astype(np.int16)


def waveform(pcm: np.ndarray, points: int = 256) -> bytes:
    """Discord voice-message waveform: ``points`` peak amplitudes scaled to 0-255."""
    x = np.abs(np.asarray(pcm, dtype=np.float32))
    if x.size == 0:
        return bytes(points)
    chunks = np.array_split(x, points)
    peaks = np.array([c.max() if c.size else 0.0 for c in chunks])
    top = peaks.max() or 1.0
    return bytes(int(v) for v in np.clip(peaks / top * 255, 0, 255))


@dataclass
class Endpointer:
    """Decides when a spoken request has ended, from per-frame speech probabilities.

    Feed it one VAD probability per 80 ms frame. It reports ``"waiting"``
    until speech starts, ``"speaking"`` while it continues, and ``"done"``
    after enough trailing silence, or ``"timeout"`` if nobody spoke (or the
    request ran past ``max_s``, in which case what was heard is kept).

    Args:
        threshold: Probability above which a frame counts as speech.
        silence_end_ms: Trailing silence that ends the request.
        start_timeout_s: How long to wait for speech to begin.
        max_s: Hard cap on recording length (spec: 15 s).
        frame_ms: Frame length.
    """

    threshold: float = 0.5
    silence_end_ms: int = 900
    start_timeout_s: float = 4.0
    max_s: float = 15.0
    frame_ms: int = 80
    _frames: int = field(default=0, init=False)
    _heard: bool = field(default=False, init=False)
    _quiet: int = field(default=0, init=False)

    def feed(self, prob: float) -> str:
        """Add one frame's speech probability; return the state."""
        self._frames += 1
        elapsed_ms = self._frames * self.frame_ms
        if prob >= self.threshold:
            self._heard, self._quiet = True, 0
        elif self._heard:
            self._quiet += self.frame_ms
        if self._heard and self._quiet >= self.silence_end_ms:
            return "done"
        if elapsed_ms >= self.max_s * 1000:
            return "done" if self._heard else "timeout"
        if not self._heard and elapsed_ms >= self.start_timeout_s * 1000:
            return "timeout"
        return "speaking" if self._heard else "waiting"
