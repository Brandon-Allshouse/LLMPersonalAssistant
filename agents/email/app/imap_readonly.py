"""A read-only IMAP client that tunnels through the egress proxy.

Read-only is enforced at the protocol layer, not by convention:

* Every IMAP command passes through ``_command``, which allows only
  CAPABILITY, LOGIN, EXAMINE, SEARCH, FETCH, UID (SEARCH/FETCH only), NOOP and
  LOGOUT. Anything else raises :class:`ReadOnlyViolation` before a byte is sent.
* FETCH may only request ``BODY.PEEK[...]``, ``RFC822.SIZE``, ``UID``,
  ``FLAGS`` or ``INTERNALDATE``: any non-PEEK body fetch (which would set the
  \\Seen flag) is refused.
* Mailboxes are opened with EXAMINE, the read-only form of opening a folder.

The agent's network is internal-only, so the TCP connection is an HTTP
CONNECT tunnel through the egress proxy, which permits only the IMAP host on
port 993. TLS is then negotiated end-to-end with the mail server.
"""

from __future__ import annotations

import imaplib
import re
import socket
import ssl
from urllib.parse import urlparse

ALLOWED_COMMANDS = frozenset({"CAPABILITY", "LOGIN", "EXAMINE", "SEARCH", "FETCH", "UID", "NOOP", "LOGOUT"})
ALLOWED_UID_SUBCOMMANDS = frozenset({"SEARCH", "FETCH"})
# Fetch items that never change mailbox state.
_SAFE_FETCH = re.compile(r"^(UID|FLAGS|INTERNALDATE|RFC822\.SIZE|BODY\.PEEK\[[A-Z0-9.\s()-]*\](<\d+\.\d+>)?)$")


class ReadOnlyViolation(PermissionError):
    """An IMAP command or fetch item that could modify the mailbox was attempted."""


def check_fetch_items(spec: str) -> None:
    """Raise unless every item in a FETCH spec like ``(UID BODY.PEEK[HEADER])`` is read-only."""
    inner = spec.strip()
    if inner.startswith("(") and inner.endswith(")"):
        inner = inner[1:-1]
    # Split on spaces that are outside [...] brackets.
    items, depth, cur = [], 0, ""
    for ch in inner:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == " " and depth == 0:
            if cur:
                items.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        items.append(cur)
    if not items:
        raise ReadOnlyViolation("empty fetch")
    for item in items:
        if not _SAFE_FETCH.match(item.upper()):
            raise ReadOnlyViolation(f"fetch item not allowed: {item}")


def open_tunnel(proxy_url: str, host: str, port: int, timeout: float) -> socket.socket:
    """Open a TCP tunnel to host:port through an HTTP CONNECT proxy.

    Raises:
        OSError: If the proxy is unreachable or refuses (e.g. 403 for a host not
            in this agent's manifest).
    """
    p = urlparse(proxy_url)
    sock = socket.create_connection((p.hostname, p.port or 3128), timeout=timeout)
    try:
        sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(1024)
            if not chunk:
                raise OSError("proxy closed the connection")
            buf += chunk
            if len(buf) > 8192:
                raise OSError("proxy response too large")
        status = buf.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 200 " not in f"{status} ":
            raise OSError(f"proxy refused tunnel: {status[:80]}")
        return sock
    except BaseException:
        sock.close()
        raise


class ReadOnlyIMAP(imaplib.IMAP4_SSL):
    """IMAP4 over TLS, optionally via a CONNECT proxy, refusing any mailbox-changing command.

    Args:
        host: IMAP server (must be allowed by the egress proxy).
        port: Normally 993.
        proxy_url: ``http://egress-proxy:3128``, or None for a direct connection (tests).
        timeout: Socket timeout in seconds.
    """

    def __init__(self, host: str, port: int = 993, proxy_url: str | None = None, timeout: float = 30.0) -> None:
        self._proxy_url = proxy_url
        super().__init__(host, port, ssl_context=ssl.create_default_context(), timeout=timeout)

    def _create_socket(self, timeout):  # type: ignore[no-untyped-def]  # imaplib hook
        if not self._proxy_url:
            return super()._create_socket(timeout)
        raw = open_tunnel(self._proxy_url, self.host, self.port, timeout or 30.0)
        return self.ssl_context.wrap_socket(raw, server_hostname=self.host)

    def _command(self, name, *args):  # type: ignore[no-untyped-def]  # imaplib hook: every command goes here
        upper = str(name).upper()
        if upper not in ALLOWED_COMMANDS:
            raise ReadOnlyViolation(f"IMAP command not allowed: {upper}")
        if upper == "UID":
            sub = str(args[0]).upper() if args else ""
            if sub not in ALLOWED_UID_SUBCOMMANDS:
                raise ReadOnlyViolation(f"UID {sub} not allowed")
            if sub == "FETCH":
                check_fetch_items(str(args[2]) if len(args) > 2 else "")
        if upper == "FETCH":
            check_fetch_items(str(args[1]) if len(args) > 1 else "")
        return super()._command(name, *args)

    def open_inbox(self, mailbox: str = "INBOX") -> int:
        """EXAMINE (read-only open) the mailbox; return its UIDVALIDITY."""
        typ, _ = self.select(mailbox, readonly=True)  # imaplib sends EXAMINE when readonly=True
        if typ != "OK":
            raise imaplib.IMAP4.error(f"could not open {mailbox}")
        _, data = self.response("UIDVALIDITY")
        return int(data[0]) if data and data[0] else 0
