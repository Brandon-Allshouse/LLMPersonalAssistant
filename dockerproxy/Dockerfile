# Alfred's Docker proxy: four fixed operations on the Docker API, nothing passed through.
# Built from the repo root. Runs as a non-root user that is in the socket's group
# (DOCKER_GID: 0 on Docker Desktop, the "docker" group on the Pi).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/opt/sdk:/srv

RUN useradd --uid 10001 --create-home --home-dir /home/alfred --shell /usr/sbin/nologin alfred
COPY sdk/requirements.txt /tmp/sdk-requirements.txt
RUN pip install --upgrade pip==26.3 setuptools==84.2.1 && pip install -r /tmp/sdk-requirements.txt && rm /tmp/*.txt
COPY sdk/alfred_agent /opt/sdk/alfred_agent
COPY dockerproxy/__init__.py dockerproxy/app.py /srv/dockerproxy/

WORKDIR /srv
USER 10001
EXPOSE 8400
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8400/health', timeout=3)"]
CMD ["python", "-m", "dockerproxy.app"]
