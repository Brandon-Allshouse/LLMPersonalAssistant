"""Voice requests: reply-channel matching for the mic and Discord voice messages (spec section 8.4).

* **Mic** (the native listener posts to ``/api/voice``): transcribe, post
  "🎙 Heard: …" and the reply text to Discord, and speak the reply on the
  configured output: the laptop speakers (``AUDIO_OUTPUT=local``), a Discord
  voice message (``discord``), or both. With no local speaker, Discord is used.
* **Discord voice message**: transcribe, reply with text plus a voice message.
* **Discord text**: text only, unless the owner asks Alfred to "say it".

Every path here runs inside :func:`app.speech.speech_allowed`, set by the
request handler; nothing in this module is reachable from the scheduler.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Protocol

from .audit import AuditLog
from .router import Alfred, Reply
from .speech import Audio, SpeakingNotAllowed, SpeechClient, SpeechUnavailable

log = logging.getLogger("alfred.voice")

AUDIO_OUTPUTS = {"local", "discord", "both"}

# "say it", "say that again", "read it out loud please"
SAY_IT_ONLY = re.compile(r"^\s*(?:please\s+)?(?:say|read)\s+(?:it|that)(?:\s+(?:again|out\s+loud|aloud))?"
                         r"(?:,?\s*please)?\s*[.!]?\s*$", re.I)
# "... and say it", "..., out loud"
SAY_IT_SUFFIX = re.compile(r"[\s,;.]*(?:and\s+)?(?:say\s+it(?:\s+out\s+loud|\s+aloud)?|out\s+loud)\s*[.!?]?\s*$", re.I)


def wants_speech(text: str) -> tuple[str, bool, bool]:
    """Detect a request to hear the answer.

    Returns:
        ``(text_without_the_request, speak, repeat_last)``. ``repeat_last`` means
        the whole message was "say it": speak the previous reply instead.
    """
    if SAY_IT_ONLY.match(text):
        return "", True, True
    stripped = SAY_IT_SUFFIX.sub("", text)
    if stripped != text and stripped.strip():
        return stripped.strip(), True, False
    return text, False, False


def outputs(audio_output: str, has_speaker: bool) -> tuple[bool, bool]:
    """Where a mic reply is spoken: ``(laptop_speaker, discord_audio)``."""
    local = audio_output in {"local", "both"} and has_speaker
    discord = audio_output in {"discord", "both"} or (audio_output == "local" and not has_speaker)
    return local, discord


def asks_question(spoken: str) -> bool:
    """True when the spoken reply ends with a question, so the owner can answer without the wake word."""
    return spoken.rstrip().rstrip("\"'”)").rstrip().endswith("?")


def spoken_text(reply: Reply) -> str:
    """What to say aloud: the reply's speakable line if it has one, else its text."""
    return (reply.speakable or reply.text).strip()


class DiscordOut(Protocol):
    """What the voice handler needs from the Discord bot."""

    async def send_text(self, text: str) -> None: ...
    async def send_reply(self, reply: Reply) -> None: ...
    async def send_voice(self, audio: Audio) -> None: ...


@dataclass
class MicResult:
    """What ``/api/voice`` returns to the native listener."""

    heard: str
    reply: str
    wav: bytes | None = None
    follow_up: bool = False     # Alfred asked a question: the listener records the answer without the wake word


class VoiceHandler:
    """Runs voice requests end to end.

    Args:
        speech: Client for the voice container (None if it isn't configured).
        alfred: Conversation core.
        audio_output: ``AUDIO_OUTPUT`` (local | discord | both).
        audit: Audit log (records sizes and timings, never audio or transcripts).
    """

    def __init__(self, speech: SpeechClient | None, alfred: Alfred, audio_output: str, audit: AuditLog) -> None:
        if audio_output not in AUDIO_OUTPUTS:
            raise ValueError(f"AUDIO_OUTPUT must be one of {sorted(AUDIO_OUTPUTS)}")
        self.speech = speech
        self.alfred = alfred
        self.audio_output = audio_output
        self.audit = audit
        self.discord: DiscordOut | None = None

    async def transcribe(self, audio: bytes) -> str | None:
        """Speech -> text, or None if the voice service can't help."""
        if self.speech is None:
            return None
        try:
            return await self.speech.transcribe(audio)
        except SpeechUnavailable as exc:
            log.warning("transcription failed", extra={"error": str(exc)})
            return None

    async def speak(self, text: str, fmt: str) -> Audio | None:
        """Text -> audio, or None if the voice service can't help.

        Raises:
            SpeakingNotAllowed: Outside an owner request (never swallowed).
        """
        if self.speech is None or not text:
            return None
        try:
            return await self.speech.synthesize(text, fmt)
        except SpeechUnavailable as exc:
            log.warning("speech synthesis failed", extra={"error": str(exc)})
            return None

    async def handle_mic(self, wav: bytes, has_speaker: bool) -> MicResult:
        """One request from the laptop mic. The caller wraps this in ``speech_allowed()``."""
        text = await self.transcribe(wav)
        self.audit.record("voice_request", "owner", via="mic", bytes=len(wav), understood=bool(text))
        if text is None:
            return MicResult("", f"My hearing has failed me, {self.alfred.address}. The voice service isn't answering.")
        if not text:
            reply = Reply(f"I'm afraid I didn't catch that, {self.alfred.address}.")
        else:
            if self.discord:
                await self.discord.send_text(f"🎙 Heard: {text}")
            reply = await self.alfred.respond(text, channel="voice")
            if self.discord:
                await self.discord.send_reply(reply)
        local, to_discord = outputs(self.audio_output, has_speaker)
        wav_out = None
        if local:
            audio = await self.speak(spoken_text(reply), "wav")
            wav_out = audio.data if audio else None
        if to_discord and self.discord and text:
            audio = await self.speak(spoken_text(reply), "ogg")
            if audio:
                await self.discord.send_voice(audio)
        return MicResult(text, reply.text, wav_out, follow_up=bool(text) and asks_question(spoken_text(reply)))


__all__ = ["VoiceHandler", "MicResult", "wants_speech", "outputs", "spoken_text", "asks_question",
           "SpeakingNotAllowed"]
