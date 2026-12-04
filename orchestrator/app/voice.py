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

import asyncio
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
        """One request from the laptop mic. The caller wraps this in ``speech_allowed()``.

        Latency: the owner is waiting at the speaker, so independent steps overlap. The
        "Heard" note goes to Discord while Alfred thinks, and the laptop's WAV is synthesised
        while the reply (and its voice message) go to Discord. Discord still shows them in
        order: Heard, reply, voice message. Tasks inherit the request's context, so the
        :func:`speech_allowed` mark carries into them.

        Args:
            wav: The recorded request (untrusted bytes; only the voice container decodes them).
            has_speaker: Whether the listener can play a reply locally.

        Returns:
            What was heard, the reply text, the WAV to play (if any) and whether Alfred asked a question.

        Raises:
            SpeakingNotAllowed: If called outside :func:`speech_allowed`.
        """
        text = await self.transcribe(wav)
        self.audit.record("voice_request", "owner", via="mic", bytes=len(wav), understood=bool(text))
        if text is None:
            return MicResult("", f"My hearing has failed me, {self.alfred.address}. The voice service isn't answering.")
        if not text:
            reply = Reply(f"I'm afraid I didn't catch that, {self.alfred.address}.")
        else:
            heard = asyncio.ensure_future(self.discord.send_text(f"🎙 Heard: {text}")) if self.discord else None
            try:
                reply = await self.alfred.respond(text, channel="voice")
            finally:
                if heard is not None:
                    await heard          # surfaces a send failure, and keeps "Heard" before the reply
        local, to_discord = outputs(self.audio_output, has_speaker)
        spoken = spoken_text(reply)

        async def laptop() -> bytes | None:
            audio = await self.speak(spoken, "wav") if local else None
            return audio.data if audio else None

        async def discord() -> None:
            if not (self.discord and text):
                return
            await self.discord.send_reply(reply)
            if to_discord:
                audio = await self.speak(spoken, "ogg")
                if audio:
                    await self.discord.send_voice(audio)

        wav_out, _ = await asyncio.gather(laptop(), discord())
        return MicResult(text, reply.text, wav_out, follow_up=bool(text) and asks_question(spoken))


    async def handle_talk(self, audio: bytes) -> "TalkResult":
        """One request from the talk page (the phone is both mic and speaker). Caller wraps in ``speech_allowed()``.

        Raises:
            SpeakingNotAllowed: If called outside :func:`speech_allowed`.

        The page shows the conversation itself, so nothing is mirrored to Discord, except a reply
        with cards (a recipe, an approval), whose buttons only exist in Discord.
        """
        text = await self.transcribe(audio)
        self.audit.record("voice_request", "owner", via="talk", bytes=len(audio), understood=bool(text))
        if text is None:
            return TalkResult("", f"My hearing has failed me, {self.alfred.address}. The voice service isn't answering.")
        if not text:
            reply = Reply(f"I'm afraid I didn't catch that, {self.alfred.address}.")
        else:
            reply = await self.alfred.respond(text, channel="voice")
        in_discord = bool(reply.cards and self.discord)

        async def cards() -> None:
            if in_discord and self.discord:
                await self.discord.send_reply(reply)

        # The cards go to Discord while the reply is synthesised: the owner is waiting for the audio.
        audio_out, _ = await asyncio.gather(self.speak(spoken_text(reply), "wav"), cards())
        return TalkResult(text, reply.text, audio_out.data if audio_out else None,
                          follow_up=bool(text) and asks_question(spoken_text(reply)), details_in_discord=in_discord)


@dataclass
class TalkResult:
    """What ``/talk/ask`` returns to the talk page."""

    heard: str
    reply: str
    wav: bytes | None = None
    follow_up: bool = False
    details_in_discord: bool = False


__all__ = ["VoiceHandler", "MicResult", "TalkResult", "wants_speech", "outputs", "spoken_text", "asks_question",
           "SpeakingNotAllowed"]
