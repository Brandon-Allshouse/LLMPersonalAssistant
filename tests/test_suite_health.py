"""Suite and documentation health: the no-network guard works, and ``.env.example``
lists every root setting the code and compose files read (so the README checklist
and bootstrap scripts never point at a setting nobody documented).
"""

from __future__ import annotations

import re
import socket
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Set by compose for the containers themselves (internal wiring, not owner settings).
INTERNAL = re.compile(r"^ALFRED_")


def test_network_is_blocked_but_loopback_works() -> None:
    with pytest.raises(RuntimeError, match="reach the network"):
        socket.create_connection(("192.0.2.1", 443), timeout=0.1)   # TEST-NET-1: never routable anyway
    with pytest.raises(RuntimeError, match="reach the network"):
        socket.getaddrinfo("example.com", 443)
    a, b = socket.socketpair()                                       # what asyncio needs on Windows
    a.sendall(b"ok")
    assert b.recv(2) == b"ok"
    a.close()
    b.close()


def _documented() -> set[str]:
    """Keys in .env.example, set or commented out (``# KEY=``)."""
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    return set(re.findall(r"^(?:#\s*)?([A-Z][A-Z0-9_]+)=", text, re.M))


def test_env_example_lists_every_root_setting() -> None:
    wanted: set[str] = set()
    for name in ("compose.base.yml", "compose.pi.yml", "docker-compose.yml"):
        wanted |= set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", (ROOT / name).read_text(encoding="utf-8")))
    config = (ROOT / "orchestrator" / "app" / "config.py").read_text(encoding="utf-8")
    wanted |= set(re.findall(r"environ\.get\(\"([A-Z][A-Z0-9_]*)\"", config))
    wanted = {k for k in wanted if not INTERNAL.match(k)}
    missing = wanted - _documented()
    assert not missing, f".env.example is missing {sorted(missing)}"


def test_env_example_holds_placeholders_only() -> None:
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Z0-9_]*(TOKEN|KEY|SECRET|PASSWORD)[A-Z0-9_]*)=(.*)$", line)
        if m:
            value = m.group(3)
            assert value == "" or value.startswith("replace-with"), f"{m.group(1)} must be a placeholder"
