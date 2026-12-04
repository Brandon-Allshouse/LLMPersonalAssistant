"""Turn Discord-formatted text into something Piper can read aloud.

Alfred's replies are written for Discord: markdown, links, emoji, bullet
lists. Read literally, that sounds terrible ("asterisk asterisk"). This module
strips the formatting, drops URLs, and caps the length at a sentence boundary
so a long reply can't tie up the speaker for minutes.
"""

from __future__ import annotations

import re
import unicodedata

MAX_SPOKEN_CHARS = 900

_MD_LINK = re.compile(r"\[([^\]]{0,300})\]\(<?[^)>\s]{0,2000}>?\)")
_URL = re.compile(r"<?https?://\S+>?")
_MARKS = re.compile(r"(\*\*|__|~~|`{1,3}|\|\|)")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d{1,3}[.)])\s+", re.M)
_SPACES = re.compile(r"[ \t]+")


def _no_symbols(text: str) -> str:
    """Drop emoji and other pictographs (Unicode 'So'/'Sk' symbols, variation selectors)."""
    text = unicodedata.normalize("NFC", text)   # keep accented letters as single letters
    return "".join(ch for ch in text if unicodedata.category(ch) not in {"So", "Sk", "Cs", "Co", "Mn"}
                   or ch.isalnum())


def speakable(text: str, limit: int = MAX_SPOKEN_CHARS) -> str:
    """Plain spoken text from a Discord message.

    Args:
        text: Markdown text (untrusted model output is fine: nothing here executes it).
        limit: Maximum characters; longer text is cut at the last sentence end before it.

    Returns:
        Text with links reduced to their titles, URLs removed, markdown marks,
        headings, bullets and emoji stripped, and lines joined into sentences.
    """
    t = _MD_LINK.sub(r"\1", text)
    t = _URL.sub("", t)
    t = _HEADING.sub("", t)
    t = _BULLET.sub("", t)
    t = _MARKS.sub("", t)
    for sym, word in (("°F", " degrees"), ("°C", " degrees"), ("°", " degrees"), ("→", " to "), (" · ", ", "),
                      ("·", ", "), ("&", " and ")):
        t = t.replace(sym, word)
    t = _no_symbols(t)
    lines = [ln.strip(" ,") for ln in t.splitlines()]
    t = " ".join(ln if ln.endswith((".", "!", "?", ":", ";")) else ln + "." for ln in lines if ln)
    t = _SPACES.sub(" ", t).strip()
    if len(t) > limit:
        cut = max(t.rfind(p, 0, limit) for p in (". ", "! ", "? "))
        t = t[:cut + 1] if cut > limit // 3 else t[:limit].rsplit(" ", 1)[0] + "."
    return t
