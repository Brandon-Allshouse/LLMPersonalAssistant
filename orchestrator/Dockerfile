# Alfred orchestrator image. Built from the repo root. Multi-arch via python:3.11-slim.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/opt/sdk:/srv

RUN useradd --uid 10001 --create-home --home-dir /home/alfred --shell /usr/sbin/nologin alfred
# A new named volume mounted at /data inherits this ownership.
RUN mkdir -p /data && chown alfred:alfred /data

COPY sdk/requirements.txt /tmp/sdk-requirements.txt
COPY orchestrator/requirements.txt /tmp/orch-requirements.txt
RUN pip install --upgrade pip==26.3 setuptools==84.2.1 && pip install -r /tmp/sdk-requirements.txt -r /tmp/orch-requirements.txt && rm /tmp/*.txt

COPY sdk/alfred_agent /opt/sdk/alfred_agent
COPY orchestrator/app /srv/app
COPY orchestrator/skill.md /srv/skill.md

WORKDIR /srv
USER 10001
EXPOSE 8100 8200
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8100/health', timeout=3)"]
CMD ["python", "-m", "app.main"]
