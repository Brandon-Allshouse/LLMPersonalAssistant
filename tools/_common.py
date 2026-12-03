"""Shared paths and helpers for the host-side tools in ``tools/``.

The tools run on the host (Windows or the Pi) with the packages in
``tools/requirements.txt``; they import the SDK's manifest loader directly so
host and container validate manifests identically.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS_DIR = ROOT / "agents"
RUNTIME_DIR = ROOT / "data" / "runtime"

sys.path.insert(0, str(ROOT / "sdk"))

AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
# Names that would collide with core services, networks or hostnames.
RESERVED_NAMES = frozenset({"alfred", "orchestrator", "egress", "egress_proxy", "proxy", "voice",
                            "status", "template", "base", "all", "default"})


def validate_agent_name(name: str) -> None:
    """Raise ``ValueError`` unless ``name`` is a legal, unreserved agent name."""
    if not AGENT_NAME_RE.fullmatch(name):
        raise ValueError(f"agent name {name!r} must match {AGENT_NAME_RE.pattern}")
    if name in RESERVED_NAMES:
        raise ValueError(f"agent name {name!r} is reserved")
