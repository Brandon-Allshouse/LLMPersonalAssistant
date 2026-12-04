"""Speech server: the ``voice`` container's HTTP API (speech-to-text and Piper TTS).

Reachable only on the internal ``net_voice`` network, whose only other member
is the orchestrator. Every route except ``/health`` also needs the bearer
token that ``tools/gen_compose.py`` generates (``VOICE_SERVICE_TOKEN``), so a
compromised agent could not use it even if it found a route.

Inputs are untrusted (Discord voice notes come from the internet, by way of the
owner): request bodies are size-capped, audio is length-capped, and text for
speech is validated and length-capped. FFmpeg's decoders are the main attack
surface, which is why this runs in its own non-root, read-only container with
no internet.
"""

from __future__ import annotations

import base64
import hmac
import logging
import os
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from .config import load_voice_config
from .stt import AudioTooLong, LocalSTT, STTUnavailable, make_stt
from .textclean import speakable
from .tts import PiperTTS, TTSUnavailable

log = logging.getLogger("alfred.voice")

MAX_BODY = 10 * 1024 * 1024     # Discord's own attachment cap is larger; voice notes are far smaller


class TTSBody(BaseModel):
    """``POST /tts``: text to speak and the format wanted."""

    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    format: Literal["wav", "ogg"] = "wav"


async def read_capped(request: Request, limit: int = MAX_BODY) -> bytes:
    """Read the request body, refusing anything over ``limit`` bytes (413)."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status_code=413, detail="too large")
    return bytes(body)


def build_app(token: str, stt: LocalSTT | None, tts: PiperTTS | None) -> FastAPI:
    """Build the API around already-loaded engines (either may be None if its model is missing)."""
    app = FastAPI(title="alfred-voice", docs_url=None, redoc_url=None, openapi_url=None)

    def require_token(authorization: str | None = Header(default=None)) -> None:
        given = (authorization or "").removeprefix("Bearer ")
        if not authorization or not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"status": "ok" if stt and tts else "degraded", "stt": stt.name if stt else None,
                "tts": tts.name if tts else None}

    @app.post("/stt", dependencies=[Depends(require_token)])
    async def transcribe(request: Request) -> dict[str, object]:
        if stt is None:
            raise HTTPException(status_code=503, detail="speech-to-text unavailable")
        audio = await read_capped(request)
        try:
            t = await run_in_threadpool(stt.transcribe, audio)
        except AudioTooLong as exc:
            raise HTTPException(status_code=413, detail="audio too long") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="unreadable audio") from exc
        log.info("transcribed", extra={"audio_s": t.audio_s, "latency_ms": t.latency_ms, "chars": len(t.text)})
        return {"text": t.text, "audio_s": t.audio_s, "latency_ms": t.latency_ms, "model": stt.name}

    @app.post("/tts", dependencies=[Depends(require_token)])
    async def synthesize(body: TTSBody) -> Response:
        if tts is None:
            raise HTTPException(status_code=503, detail="text-to-speech unavailable")
        text = speakable(body.text)
        if not text:
            raise HTTPException(status_code=400, detail="nothing to say")
        speech = await run_in_threadpool(tts.synthesize, text)
        data = await run_in_threadpool(speech.ogg_opus if body.format == "ogg" else speech.wav)
        log.info("synthesised", extra={"chars": len(text), "audio_s": round(speech.duration_s, 2),
                                       "latency_ms": speech.latency_ms, "format": body.format})
        return Response(data, media_type="audio/ogg" if body.format == "ogg" else "audio/wav", headers={
            "X-Audio-Duration": f"{speech.duration_s:.2f}",
            "X-Waveform": base64.b64encode(speech.waveform()).decode()})

    return app


def main() -> None:
    """Load the models named in ``voice.yaml`` and serve on port 8300."""
    from alfred_agent.logs import setup_logging

    setup_logging("voice")
    token = os.environ.get("VOICE_SERVICE_TOKEN", "")
    if len(token) < 24:
        raise RuntimeError("VOICE_SERVICE_TOKEN missing: run tools/gen_compose.py")
    cfg = load_voice_config(Path(os.environ.get("VOICE_CONFIG", "/config/voice.yaml")))
    models = Path(os.environ.get("VOICE_MODELS_DIR", "/models"))
    stt = tts = None
    try:
        stt = make_stt(os.environ.get("STT_BACKEND", "local"), models, cfg.stt.model, cfg.stt.beam_size,
                       cfg.stt.cpu_threads)
    except STTUnavailable as exc:
        log.error("speech-to-text disabled", extra={"error": str(exc)})
    try:
        tts = PiperTTS(models / "piper" / f"{cfg.tts.voice}.onnx", cfg.tts.speaker, cfg.tts.length_scale)
    except TTSUnavailable as exc:
        log.error("text-to-speech disabled", extra={"error": str(exc)})
    log.info("voice service ready", extra={"stt": stt.name if stt else None, "tts": tts.name if tts else None})
    uvicorn.run(build_app(token, stt, tts), host="0.0.0.0", port=8300, log_config=None, server_header=False)  # nosec B104 - container-internal listen; exposure is set by compose networks/ports


if __name__ == "__main__":
    main()
