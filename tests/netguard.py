"""Pytest plugin: tests must not use the network (CLAUDE.md, Tests).

Loaded for the whole suite, ``agents/*/tests`` included, by ``-p tests.netguard``
in ``pytest.ini``. Any socket connection or DNS lookup to a non-loopback address
raises, so a test that forgot to mock Discord, Claude, IMAP or Open-Meteo fails
at once instead of hanging or sending data out. Loopback stays allowed: asyncio's
event loop (a socketpair on Windows) and in-process test servers use it.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any, Iterator

import pytest

_LOCAL_NAMES = {"localhost", "localhost.localdomain", "", None}


def _is_local(host: Any) -> bool:
    """True for loopback addresses, ``localhost`` and non-IP socket families (e.g. AF_UNIX paths)."""
    if isinstance(host, (bytes, bytearray)):
        host = host.decode(errors="replace")
    if host in _LOCAL_NAMES:
        return True
    if not isinstance(host, str):
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail fast (instead of hanging or leaking data) if a test reaches for the network."""
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def _check(address: Any) -> None:
        host = address[0] if isinstance(address, tuple) else None
        if not _is_local(host):
            raise RuntimeError(f"test tried to reach the network ({host!r}); mock the service instead")

    def connect(self: socket.socket, address: Any) -> Any:
        _check(address)
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        _check(address)
        return real_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        _check((host,))
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield
