"""Piper text-to-speech with the owner's chosen en_GB voice. Runs in the ``voice`` container.

Produces raw samples, then WAV (for the laptop speakers) or OGG/Opus (for
Discord voice messages, which must be Opus in an Ogg container at 48 kHz).
"""

from __future__ import annotations

import io
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .audio import to_wav, waveform


class TTSUnavailable(RuntimeError):
    """The Piper voice files are missing or the speaker name is unknown."""


@dataclass(frozen=True)
class Speech:
    """Synthesised audio and its metadata."""

    pcm: np.ndarray
    rate: int
    latency_ms: int

    @property
    def duration_s(self) -> float:
        return len(self.pcm) / self.rate

    def wav(self) -> bytes:
        return to_wav(self.pcm, self.rate)

    def ogg_opus(self) -> bytes:
        return to_ogg_opus(self.pcm, self.rate)

    def waveform(self) -> bytes:
        return waveform(self.pcm)


class PiperTTS:
    """One loaded Piper voice.

    Args:
        voice_path: ``<voice>.onnx``; its ``.onnx.json`` config must sit beside it.
        speaker: Speaker name for multi-speaker voices (e.g. ``spike`` in semaine), or None.
        length_scale: Speaking pace; above 1 is slower.

    Raises:
        TTSUnavailable: If the files are missing or the speaker isn't in the voice.
    """

    def __init__(self, voice_path: Path, speaker: str | None = None, length_scale: float = 1.0) -> None:
        cfg_path = voice_path.with_suffix(".onnx.json")
        if not voice_path.exists() or not cfg_path.exists():
            raise TTSUnavailable(f"Piper voice {voice_path.name} not found (run tools/voice_models.py)")
        from piper_tts import PiperVoice, SynthesisConfig  # heavy import, only in the container

        speakers = json.loads(cfg_path.read_text(encoding="utf-8")).get("speaker_id_map") or {}
        if speaker is not None and speaker not in speakers:
            raise TTSUnavailable(f"speaker {speaker!r} is not in {voice_path.name}")
        self.name = voice_path.stem + (f":{speaker}" if speaker else "")
        self._voice = PiperVoice.load(str(voice_path), config_path=str(cfg_path))
        self._syn = SynthesisConfig(speaker_id=speakers.get(speaker) if speaker else None,
                                    length_scale=length_scale)
        self._lock = threading.Lock()

    def synthesize(self, text: str) -> Speech:
        """Speak ``text`` (plain text; see :func:`voice.textclean.speakable`)."""
        start = time.perf_counter()
        with self._lock:
            chunks = list(self._voice.synthesize(text, syn_config=self._syn))
        if not chunks:
            return Speech(np.zeros(0, dtype=np.int16), 22_050, 0)
        pcm = np.concatenate([c.audio_int16_array for c in chunks])
        return Speech(pcm, chunks[0].sample_rate, int((time.perf_counter() - start) * 1000))


def to_ogg_opus(pcm: np.ndarray, rate: int, bitrate: int = 32_000) -> bytes:
    """Encode int16 mono samples as OGG/Opus at 48 kHz (what Discord voice messages use)."""
    import av  # bundled FFmpeg with libopus

    buf = io.BytesIO()
    with av.open(buf, "w", format="ogg") as out:
        stream = out.add_stream("libopus", rate=48_000)
        stream.codec_context.layout = "mono"
        stream.codec_context.bit_rate = bitrate
        resampler = av.AudioResampler(format="s16", layout="mono", rate=48_000)
        frame = av.AudioFrame.from_ndarray(np.asarray(pcm, dtype=np.int16).reshape(1, -1), format="s16",
                                           layout="mono")
        frame.sample_rate = rate
        frames = resampler.resample(frame) + resampler.resample(None)
        for f in frames:
            for packet in stream.encode(f):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
    return buf.getvalue()
