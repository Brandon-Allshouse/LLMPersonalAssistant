# Email agent image (template + SMTP removal). Built from the repo root with --build-arg AGENT=email.
# Multi-arch (amd64 + arm64) via the python:3.11-slim base.
FROM python:3.11-slim

ARG AGENT
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/opt/sdk \
    AGENT_DIR=/agent

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin agent

COPY sdk/requirements.txt /tmp/sdk-requirements.txt
COPY agents/${AGENT}/requirements.txt /tmp/agent-requirements.txt
RUN pip install --upgrade pip==26.3 setuptools==84.2.1 && pip install -r /tmp/sdk-requirements.txt -r /tmp/agent-requirements.txt && rm /tmp/*.txt

COPY sdk/alfred_agent /opt/sdk/alfred_agent
# Read-only email: remove the stdlib SMTP client so this image cannot send mail at all.
RUN rm -f /usr/local/lib/python3.11/smtplib.py /usr/local/lib/python3.11/__pycache__/smtplib.*
WORKDIR /agent
COPY agents/${AGENT}/agent.yaml agents/${AGENT}/skill.md agents/${AGENT}/*.json /agent/
COPY agents/${AGENT}/app /agent/app

USER 10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
