"""Microphone and speaker access through ``sounddevice`` (PortAudio).

The same code works natively on Windows and, later, in the Pi's voice
container with ``/dev/snd``. The microphone is opened at 16 kHz mono in 80 ms
blocks, which is what the wake word, VAD and Whisper all expect.
"""

from __future__ import annotations

import queue

import numpy as np

from .audio import FRAME, SAMPLE_RATE


class Microphone:
    """A running input stream delivering 80 ms int16 frames through a queue.

    Use as a context manager. Frames that arrive while the queue is full are
    dropped (the listener is busy), never blocking the audio thread.

    Args:
        device: PortAudio device index or name; None for the system default.
    """

    def __init__(self, device: int | str | None = None) -> None:
        import sounddevice as sd

        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=400)   # ~32 s of audio
        self._stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=FRAME,
                                      device=device, callback=self._callback)

    def _callback(self, indata, frames, time_info, status) -> None:  # noqa: ANN001 - PortAudio signature
        try:
            self._q.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass

    def __enter__(self) -> "Microphone":
        self._stream.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stream.stop()
        self._stream.close()

    def read(self, timeout: float = 5.0) -> np.ndarray:
        """Next 80 ms frame.

        Raises:
            TimeoutError: If the microphone delivered nothing for ``timeout`` seconds.
        """
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError("no audio from the microphone") from None

    def drain(self) -> None:
        """Throw away queued frames (e.g. Alfred's own voice captured during playback)."""
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                return


def has_output_device() -> bool:
    """True if there's a default output device to play replies on."""
    import sounddevice as sd

    try:
        return bool(sd.query_devices(kind="output"))
    except (sd.PortAudioError, ValueError):
        return False


def play(pcm: np.ndarray, rate: int, device: int | str | None = None) -> None:
    """Play int16 mono samples and wait until they finish."""
    import sounddevice as sd

    sd.play(pcm, rate, device=device)
    sd.wait()
