"""Client for the ``voice`` container, plus the rule that Alfred never speaks unprompted.

Spec section 3: audio is produced **only** in reply to a request. That is
enforced here in code, not left to good intentions:

* :func:`speech_allowed` is a context manager that request handlers (a Discord
  message, the mic endpoint) wrap around their work. It sets a context
  variable for that request only.
* :meth:`SpeechClient.synthesize` raises :class:`SpeakingNotAllowed` unless
  that variable is set. The scheduler (reminders, email checks, the optional
  text briefing) runs in its own task, created at start-up outside any request,
  so it can never produce audio even by mistake.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import contextvars
import logging
from dataclasses import dataclass
from typing import Iterator

import httpx

log = logging.getLogger("alfred.speech")

_REQUEST_SPEECH: contextvars.ContextVar[bool] = contextvars.ContextVar("alfred_request_speech", default=False)


class SpeakingNotAllowed(RuntimeError):
    """Text-to-speech was attempted outside an owner request."""


class SpeechUnavailable(RuntimeError):
    """The voice container is down, refused the input, or has no model loaded."""


@contextlib.contextmanager
def speech_allowed() -> Iterator[None]:
    """Mark the current request as one the owner made, so a spoken reply is allowed."""
    token = _REQUEST_SPEECH.set(True)
    try:
        yield
    finally:
        _REQUEST_SPEECH.reset(token)


def speaking_is_allowed() -> bool:
    """True inside :func:`speech_allowed`."""
    return _REQUEST_SPEECH.get()


@dataclass(frozen=True)
class Audio:
    """Synthesised speech."""

    data: bytes
    format: str            # "wav" | "ogg"
    duration_s: float
    waveform: bytes        # 256 bytes, for Discord voice messages


class SpeechClient:
    """Talks to the voice container on ``net_voice``.

    Args:
        base_url: e.g. ``http://voice:8300``.
        token: The generated ``VOICE_SERVICE_TOKEN``.
        transport: Injectable for tests.
    """

    def __init__(self, base_url: str, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        # One long-lived client: keep-alive to the voice container saves a TCP handshake per call.
        # A short connect timeout makes a stopped container fail in seconds, not after a minute;
        # the read timeout still allows a long reply to be synthesised on a Pi.
        self._http = httpx.AsyncClient(base_url=base_url, transport=transport,
                                       timeout=httpx.Timeout(60, connect=5),
                                       headers={"Authorization": f"Bearer {token}"})

    async def aclose(self) -> None:
        """Close the pooled connections (at shutdown)."""
        await self._http.aclose()

    async def transcribe(self, audio: bytes) -> str:
        """Speech -> text. Works with WAV and with Discord's OGG/Opus voice notes.

        Raises:
            SpeechUnavailable: If the service is unreachable or rejects the audio.
        """
        try:
            r = await self._http.post("/stt", content=audio, headers={"Content-Type": "application/octet-stream"})
        except httpx.HTTPError as exc:
            raise SpeechUnavailable("voice service unreachable") from exc
        if r.status_code != 200:
            raise SpeechUnavailable(f"speech-to-text refused ({r.status_code})")
        try:
            body = r.json()
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            raise SpeechUnavailable("speech-to-text sent a malformed answer") from exc
        log.info("transcribed", extra={"latency_ms": body.get("latency_ms"), "audio_s": body.get("audio_s")})
        return str(body.get("text", "")).strip()

    async def synthesize(self, text: str, fmt: str = "wav") -> Audio:
        """Text -> speech. Only inside :func:`speech_allowed` (spec section 3).

        Raises:
            SpeakingNotAllowed: If called outside an owner request (e.g. from the scheduler).
            SpeechUnavailable: If the service is unreachable or fails.
        """
        if not speaking_is_allowed():
            log.error("refused to speak outside an owner request")
            raise SpeakingNotAllowed("audio is only produced in reply to the owner")
        try:
            r = await self._http.post("/tts", json={"text": text[:4000], "format": fmt})
        except httpx.HTTPError as exc:
            raise SpeechUnavailable("voice service unreachable") from exc
        if r.status_code != 200:
            raise SpeechUnavailable(f"text-to-speech failed ({r.status_code})")
        try:
            # Only OGG answers carry a waveform (Discord voice messages need it).
            return Audio(r.content, fmt, float(r.headers.get("X-Audio-Duration", "0") or 0),
                         base64.b64decode(r.headers.get("X-Waveform", ""), validate=True))
        except (ValueError, binascii.Error) as exc:
            raise SpeechUnavailable("text-to-speech sent malformed headers") from exc

    async def healthy(self) -> bool:
        """True if the voice container answers and has both models loaded."""
        try:
            r = await self._http.get("/health")
            return r.status_code == 200 and r.json().get("status") == "ok"
        except httpx.HTTPError:
            return False
