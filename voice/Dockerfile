# Alfred speech server (speech-to-text + Piper TTS). Built from the repo root.
# Multi-arch via python:3.11-slim (faster-whisper, PyAV and Piper ship arm64 wheels).
# Models are NOT baked in: data/voice-models is mounted read-only at /models.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/opt/sdk:/srv \
    HF_HUB_OFFLINE=1

RUN useradd --uid 10001 --create-home --home-dir /home/alfred --shell /usr/sbin/nologin alfred

COPY sdk/requirements.txt /tmp/sdk-requirements.txt
COPY voice/requirements.txt /tmp/voice-requirements.txt
RUN pip install --upgrade pip==26.3 setuptools==84.2.1 && pip install -r /tmp/sdk-requirements.txt -r /tmp/voice-requirements.txt && rm /tmp/*.txt

COPY sdk/alfred_agent /opt/sdk/alfred_agent
COPY voice/__init__.py voice/config.py voice/audio.py voice/textclean.py voice/stt.py voice/tts.py \
     voice/server.py voice/bench.py voice/samples.py /srv/voice/

WORKDIR /srv
USER 10001
EXPOSE 8300
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8300/health', timeout=3)"]
CMD ["python", "-m", "voice.server"]
