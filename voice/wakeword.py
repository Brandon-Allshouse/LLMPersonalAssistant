"""Wake word and voice-activity detection for the native listener (openWakeWord, local only).

Both models run on the laptop's CPU through onnxruntime. Nothing is sent
anywhere while waiting for the wake word: audio frames are scored and thrown
away. Only the request recorded *after* the wake word leaves this process,
and only to Alfred on ``127.0.0.1``.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np


class WakeWord:
    """Scores 80 ms frames for the wake word.

    Args:
        models_dir: ``data/voice-models`` (expects a ``wakeword/`` folder inside).
        model_name: e.g. ``alfred`` or ``hey_jarvis_v0.1`` (``<name>.onnx`` must exist).
        threshold: Score at or above which the wake word counts as heard.

    Raises:
        FileNotFoundError: If a model file is missing (run tools/voice_models.py).
    """

    def __init__(self, models_dir: Path, model_name: str, threshold: float) -> None:
        folder = models_dir / "wakeword"
        paths = [folder / f"{model_name}.onnx", folder / "melspectrogram.onnx", folder / "embedding_model.onnx"]
        for p in paths:
            if not p.exists():
                raise FileNotFoundError(f"{p} is missing: run tools/voice_models.py")
        from openwakeword.model import Model

        self._model = Model(wakeword_models=[str(paths[0])], inference_framework="onnx",
                            melspec_model_path=str(paths[1]), embedding_model_path=str(paths[2]))
        self.threshold = threshold

    def score(self, frame: np.ndarray) -> float:
        """Highest wake-word score for this frame (0..1)."""
        return float(max(self._model.predict(frame).values()))

    def heard(self, frame: np.ndarray) -> bool:
        """True when this frame crosses the threshold."""
        return self.score(frame) >= self.threshold

    def reset(self) -> None:
        """Forget buffered audio (after a request, so the reply can't re-trigger it)."""
        self._model.reset()


class SpeechDetector:
    """Silero VAD: probability that a frame contains speech."""

    def __init__(self, models_dir: Path) -> None:
        path = models_dir / "wakeword" / "silero_vad.onnx"
        if not path.exists():
            raise FileNotFoundError(f"{path} is missing: run tools/voice_models.py")
        from openwakeword.vad import VAD

        self._vad = VAD(model_path=str(path))

    def prob(self, frame: np.ndarray) -> float:
        """Speech probability for one 1280-sample frame (scored as two 40 ms halves)."""
        return float(self._vad.predict(frame, frame_size=640))

    def reset(self) -> None:
        """Clear the model's state before a new recording."""
        self._vad.reset_states()
