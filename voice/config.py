"""Voice settings from ``config/voice.yaml``, validated with pydantic.

Used by both the speech server (STT model, Piper voice) and the native
listener (wake word, recording limits). Unknown keys are rejected so a typo
fails loudly instead of being silently ignored.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

# File names only: these become paths under the models folder.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")


def _safe(name: str) -> str:
    if not _SAFE_NAME.fullmatch(name) or ".." in name:
        raise ValueError(f"{name!r} is not a plain model name")
    return name


class WakeConfig(BaseModel):
    """Wake word and recording limits (native listener)."""

    model_config = ConfigDict(extra="forbid")
    model: str = "alfred"
    threshold: float = Field(default=0.4, gt=0, lt=1)
    max_record_s: float = Field(default=15, gt=1, le=30)
    start_timeout_s: float = Field(default=4, gt=0.5, le=10)
    silence_end_ms: int = Field(default=900, ge=300, le=3000)
    vad_threshold: float = Field(default=0.5, gt=0, lt=1)
    max_gain: float = Field(default=30, ge=1, le=100)   # cap on automatic boost for quiet mics (1 = off)
    chime: bool = True
    follow_up: bool = True              # after a reply that asks a question, listen for the answer (no wake word)
    follow_up_timeout_s: float = Field(default=6, gt=1, le=15)

    @field_validator("model")
    @classmethod
    def _plain(cls, v: str) -> str:
        return _safe(v)


class STTConfig(BaseModel):
    """Speech-to-text settings (speech server)."""

    model_config = ConfigDict(extra="forbid")
    model: str = "base.en"
    beam_size: int = Field(default=1, ge=1, le=5)
    cpu_threads: int = Field(default=4, ge=1, le=16)

    @field_validator("model")
    @classmethod
    def _plain(cls, v: str) -> str:
        return _safe(v)


class TTSConfig(BaseModel):
    """Piper voice choice (speech server)."""

    model_config = ConfigDict(extra="forbid")
    voice: str = "en_GB-alan-medium"
    speaker: str | None = None          # for multi-speaker voices, e.g. "spike"
    length_scale: float = Field(default=1.0, ge=0.5, le=2.0)  # >1 is slower

    @field_validator("voice")
    @classmethod
    def _plain(cls, v: str) -> str:
        return _safe(v)


class VoiceConfig(BaseModel):
    """All of ``config/voice.yaml``."""

    model_config = ConfigDict(extra="forbid")
    wake: WakeConfig = WakeConfig()
    stt: STTConfig = STTConfig()
    tts: TTSConfig = TTSConfig()


def load_voice_config(path: Path) -> VoiceConfig:
    """Load and validate ``voice.yaml``; a missing file gives the defaults.

    Raises:
        pydantic.ValidationError: On unknown keys or out-of-range values.
    """
    if not path.exists():
        return VoiceConfig()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return VoiceConfig.model_validate(data)
