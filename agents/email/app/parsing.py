"""Turn raw RFC 822 messages into short, safe text for the model, and pre-filter bulk mail.

Bodies are reduced to plain text and trimmed (spec: ~2k tokens max; we use
less to keep the batched call cheap). Bulk mail with no shipping/billing words
is marked ``ignore`` in code and never sent to the model at all.
"""

from __future__ import annotations

import email
import email.policy
import html
import re
from dataclasses import dataclass
from email.message import EmailMessage
from html.parser import HTMLParser

BODY_CHARS = 2000
BULK_BODY_CHARS = 800
_DELIM = re.compile(r"<\s*(/?)\s*email", re.I)
KEYWORDS = re.compile(r"\b(order|ship|shipped|shipping|deliver|delivery|package|tracking|out for delivery|bill|invoice|"
                      r"payment|due|statement|receipt|autopay|overdue|refund|appointment|security|verify|password|"
                      r"sign[- ]in)\b", re.I)


class _TextExtractor(HTMLParser):
    """Collect visible text from HTML, skipping script/style."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):  # noqa: D102
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):  # noqa: D102
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):  # noqa: D102
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    """Visible text of an HTML document."""
    p = _TextExtractor()
    try:
        p.feed(markup)
    except Exception:  # noqa: BLE001 - malformed HTML: fall back to stripping tags
        return html.unescape(re.sub(r"<[^>]+>", " ", markup))
    return html.unescape("".join(p.parts))


def clean_text(text: str, limit: int = BODY_CHARS) -> str:
    """Collapse whitespace, drop long URLs, trim."""
    text = re.sub(r"https?://\S{40,}", "[link]", text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:limit]


@dataclass
class Mail:
    """What the agent keeps from one message."""

    uid: int
    sender: str
    subject: str
    date: str
    body: str
    bulk: bool

    def needs_model(self) -> bool:
        """Bulk mail without shipping/billing/security words is ignored without a model call."""
        return not self.bulk or bool(KEYWORDS.search(f"{self.subject}\n{self.body[:600]}"))


def parse_message(uid: int, raw: bytes, headers_only: bool = False) -> Mail:
    """Parse one message (full, or headers only for very large mail)."""
    msg: EmailMessage = email.message_from_bytes(raw, policy=email.policy.default)  # type: ignore[assignment]
    body = ""
    if not headers_only:
        part = msg.get_body(preferencelist=("plain", "html"))
        if part is not None:
            try:
                content = part.get_content()
            except (LookupError, ValueError):
                content = ""
            body = html_to_text(content) if part.get_content_type() == "text/html" else str(content)
    bulk = bool(msg.get("List-Unsubscribe")) or str(msg.get("Precedence", "")).lower() in {"bulk", "list", "junk"}
    return Mail(uid=uid, sender=str(msg.get("From", ""))[:200], subject=str(msg.get("Subject", ""))[:300],
                date=str(msg.get("Date", ""))[:40], body=clean_text(body), bulk=bulk)


def neutralise(text: str) -> str:
    """Defang anything that could open or close an ``<email>`` block (any case, stray spaces).

    Security: untrusted mail text must not be able to end its own block and
    start a forged one (``</EMAIL>``, ``< /email>`` and so on).
    """
    return _DELIM.sub(lambda m: "‹" + m.group(1) + "email", text)


def to_prompt(mails: list[Mail]) -> str:
    """The batched model input: one ``<email id=...>`` block per mail.

    Untrusted text cannot forge a delimiter (see :func:`neutralise`). Bulk mail
    only reaches the model because of a shipping/billing keyword, and the facts
    it needs sit near the top, so its body is cut to ``BULK_BODY_CHARS`` to keep
    the call cheap.
    """
    def esc(s: str) -> str:
        return neutralise(s)

    blocks = [f'<email id="{m.uid}" bulk="{"yes" if m.bulk else "no"}">\nFrom: {esc(m.sender)}\n'
              f"Subject: {esc(m.subject)}\nDate: {esc(m.date)}\n\n"
              f"{esc(m.body[:BULK_BODY_CHARS] if m.bulk else m.body)}\n</email>" for m in mails]
    return "Triage these emails.\n\n" + "\n\n".join(blocks)
