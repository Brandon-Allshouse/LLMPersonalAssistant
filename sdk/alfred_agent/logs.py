"""Structured JSON logging with secret redaction.

Every container logs one JSON object per line to stdout; Docker caps the log
size. Values that look like credentials are masked before they are written,
as a backstop in case a secret ends up in a log message by mistake.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time

_STD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}

# Bearer tokens, Discord bot tokens, Anthropic keys, generic key=value secrets,
# passwords in URLs (scheme://user:pass@host) and the secret part of private
# calendar feed URLs (Google's .../private-<hex>/basic.ics), which an HTTP
# error message would otherwise carry into the log verbatim.
_PATTERNS = [
    re.compile(r"(://)[^/\s:@]+:[^/\s@]+(?=@)"),
    re.compile(r"(/private-)[A-Za-z0-9]{12,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),
    re.compile(r"(?i)((?:token|secret|password|api_key|apikey)\s*[=:]\s*)\S+"),
]


def redact(text: str) -> str:
    """Return ``text`` with anything that looks like a credential masked.

    Args:
        text: Any string about to be logged or stored in the audit log.

    Returns:
        The same text with each credential-shaped span replaced by
        ``[REDACTED]`` (a leading label such as ``Bearer `` is kept).

    Security: a best-effort backstop, not a substitute for never logging
    secrets in the first place.
    """
    for pat in _PATTERNS:
        text = pat.sub(lambda m: (m.group(1) if m.groups() else "") + "[REDACTED]", text)
    return text


class JsonFormatter(logging.Formatter):
    """Format records as single-line JSON, redacting secrets."""

    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:  # noqa: D102 - see class
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + "Z",
            "level": record.levelname.lower(),
            "service": self.service,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _STD_ATTRS and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return redact(json.dumps(entry, default=str))


def setup_logging(service: str) -> None:
    """Route the root logger to stdout as redacted JSON. Level from ``LOG_LEVEL``."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    # Per-request HTTP client logs (health polls every 30s) are noise at INFO.
    for noisy in ("httpx", "httpx2", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
