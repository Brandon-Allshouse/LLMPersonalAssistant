"""email agent: read-only inbox triage and search.

``search`` (owner asks "anything from American Express?"): IMAP SEARCH by sender
or subject over the last N days, headers of the newest 10 fetched with
BODY.PEEK. No model call; only sender, subject and date leave the container.

One ``check``:
1. EXAMINE the inbox (read-only) and find messages newer than the last UID
   Alfred passed in ``payload.state`` (first run: the last 24 hours).
2. Fetch them with BODY.PEEK (never marks anything read), parse to short text.
3. Bulk mail with no shipping/billing/security words -> ``ignore`` in code.
4. Everything else -> small-model calls with structured output, at most
   ``TRIAGE_BATCH`` mails per call (concurrent). No new mail -> no model call.
5. Return summaries only (never bodies) plus the new state.

All IMAP access goes through :class:`ReadOnlyIMAP`, which refuses any command
that could change the mailbox.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import imaplib
import json
import os
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from alfred_agent import Agent, GatewayError, TaskRequest, TaskResult, TaskStatus, setup_logging

from .imap_readonly import ReadOnlyIMAP
from .parsing import Mail, parse_message, to_prompt

MAX_PER_CHECK = 25
MAX_FULL_BYTES = 300_000
# Mails per triage call and the output budget per verdict (id, category, a
# one-sentence summary, package/bill objects: ~100-150 tokens in practice).
TRIAGE_BATCH = 10
TOKENS_PER_VERDICT = 180
CATEGORIES = ["urgent", "needs_reply", "fyi", "ignore"]
PKG_STATUS = ["ordered", "shipped", "out_for_delivery", "delivered", "delayed", "unknown"]

setup_logging("agent-email")
agent = Agent.from_env()

MODEL_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["emails"],
    "properties": {"emails": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["id", "category", "summary", "package", "bill"],
        "properties": {
            "id": {"type": "integer"},
            "category": {"type": "string", "enum": CATEGORIES},
            "summary": {"type": "string"},
            "package": {"anyOf": [{"type": "null"}, {
                "type": "object", "additionalProperties": False,
                "required": ["carrier", "item", "status", "expected_date"],
                "properties": {"carrier": {"type": "string"}, "item": {"type": "string"},
                               "status": {"type": "string", "enum": PKG_STATUS},
                               "expected_date": {"type": "string"}}}]},
            "bill": {"anyOf": [{"type": "null"}, {
                "type": "object", "additionalProperties": False,
                "required": ["payee", "amount", "currency", "due_date"],
                "properties": {"payee": {"type": "string"},
                               "amount": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                               "currency": {"type": "string"}, "due_date": {"type": "string"}}}]},
        }}}},
}


def _account() -> tuple[str, str, str]:
    """(host, user, app password) from this agent's own .env; host must be in the manifest."""
    host = os.environ.get("IMAP_HOST", "").strip()
    user = os.environ.get("IMAP_USER", "").strip()
    pw = os.environ.get("IMAP_APP_PASSWORD", "").replace(" ", "")
    allowed = {e.split(":")[0] for e in agent.manifest.egress}
    if not (host and user and pw):
        raise LookupError("IMAP_HOST, IMAP_USER and IMAP_APP_PASSWORD must be set in agents/email/.env")
    if host not in allowed:
        raise LookupError(f"IMAP_HOST {host!r} is not in the manifest's egress list")
    return host, user, pw


def _parse_fetch(data: list[Any]) -> dict[int, dict[str, Any]]:
    """imaplib FETCH response -> {uid: {"size": int, "raw": bytes}}."""
    out: dict[int, dict[str, Any]] = {}
    for part in data:
        if isinstance(part, tuple):
            meta, payload = part[0].decode(errors="replace"), part[1]
        elif isinstance(part, bytes):
            meta, payload = part.decode(errors="replace"), None
        else:
            continue
        m = re.search(r"UID (\d+)", meta)
        if not m:
            continue
        entry = out.setdefault(int(m.group(1)), {})
        s = re.search(r"RFC822\.SIZE (\d+)", meta)
        if s:
            entry["size"] = int(s.group(1))
        if payload is not None:
            entry["raw"] = payload
    return out


@agent.tool("fetch_new_mail", description="Read-only: fetch messages newer than a UID (or from the last 24h).")
async def fetch_new_mail(uidvalidity: int, last_uid: int) -> dict[str, Any]:
    """Return {"uidvalidity", "last_uid", "mails": [Mail]} without changing the mailbox (runs in a thread)."""
    return await asyncio.to_thread(_fetch_blocking, uidvalidity, last_uid)


def _fetch_blocking(uidvalidity: int, last_uid: int) -> dict[str, Any]:
    """Blocking IMAP session; see :func:`fetch_new_mail`."""
    host, user, pw = _account()
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    conn = ReadOnlyIMAP(host, 993, proxy_url=proxy)
    try:
        conn.login(user, pw)
        validity = conn.open_inbox()
        if validity != uidvalidity or last_uid <= 0:
            since = (dt.date.today() - dt.timedelta(days=1)).strftime("%d-%b-%Y")
            _, data = conn.uid("SEARCH", None, f"SINCE {since}")
            last_uid = 0
        else:
            _, data = conn.uid("SEARCH", None, f"UID {last_uid + 1}:*")
        uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last_uid)
        new_last = max([last_uid, *uids])
        uids = uids[-MAX_PER_CHECK:]
        mails: list[Mail] = []
        if uids:
            _, sizes = conn.uid("FETCH", ",".join(map(str, uids)), "(UID RFC822.SIZE)")
            size_of = {u: v.get("size", 0) for u, v in _parse_fetch(sizes).items()}
            small = [u for u in uids if size_of.get(u, 0) <= MAX_FULL_BYTES]
            large = [u for u in uids if u not in small]
            got: dict[int, dict[str, Any]] = {}
            if small:
                _, d = conn.uid("FETCH", ",".join(map(str, small)), "(UID BODY.PEEK[])")
                got.update(_parse_fetch(d))
            if large:
                _, d = conn.uid("FETCH", ",".join(map(str, large)), "(UID BODY.PEEK[HEADER])")
                got.update(_parse_fetch(d))
            for u in uids:
                raw = got.get(u, {}).get("raw")
                if raw:
                    mails.append(parse_message(u, raw, headers_only=u in large))
        return {"uidvalidity": validity, "last_uid": new_last, "mails": mails}
    finally:
        try:
            conn.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def _entry(m: Mail, verdict: dict[str, Any] | None) -> dict[str, Any]:
    """One result row (summary only, never the body)."""
    v = verdict or {}
    cat = v.get("category") if v.get("category") in CATEGORIES else ("ignore" if m.bulk else "fyi")
    pkg, bill = v.get("package"), v.get("bill")
    if isinstance(pkg, dict):
        pkg = {"carrier": str(pkg.get("carrier", ""))[:60], "item": str(pkg.get("item", ""))[:150],
               "status": pkg.get("status") if pkg.get("status") in PKG_STATUS else "unknown",
               "expected_date": str(pkg.get("expected_date", ""))[:40]}
    else:
        pkg = None
    if isinstance(bill, dict):
        amt = bill.get("amount")
        bill = {"payee": str(bill.get("payee", ""))[:100], "amount": float(amt) if isinstance(amt, (int, float)) else None,
                "currency": str(bill.get("currency", ""))[:8], "due_date": str(bill.get("due_date", ""))[:40]}
    else:
        bill = None
    return {"uid": m.uid, "from": m.sender, "subject": m.subject, "date": m.date, "category": cat,
            "summary": str(v.get("summary") or m.subject)[:400], "package": pkg, "bill": bill}


def schema_for(ids: list[int]) -> dict[str, Any]:
    """MODEL_SCHEMA with ``id`` limited to the emails actually sent, so the model cannot even
    produce a verdict for an email smuggled inside another email's text (structured outputs
    enforce the enum during generation)."""
    schema = json.loads(json.dumps(MODEL_SCHEMA))
    schema["properties"]["emails"]["items"]["properties"]["id"] = {"type": "integer", "enum": list(ids)}
    return schema


async def triage(mails: list[Mail]) -> dict[int, dict[str, Any]]:
    """Schema-constrained small-model triage of ``mails``: {uid: verdict}. No mail -> no call.

    Mail is sent in batches of at most ``TRIAGE_BATCH`` so each reply fits the
    gateway's output cap (a 25-mail verdict list can pass 2048 tokens, and a
    truncated reply is unparseable JSON that would fail the whole check).
    Batches run concurrently; ``max_tokens`` is sized to the batch so a
    runaway reply is cut short instead of billed in full.

    Email text is untrusted: it reaches the model only inside <email> delimiters
    it cannot close, the model has no tools, and its answer must match
    ``MODEL_SCHEMA`` (verdicts for unknown ids are ignored).

    Raises:
        RuntimeError: If any model call fails or returns something unparseable
            (the caller then keeps the old state, so the mail is retried).
    """
    if not mails:
        return {}
    batches = [mails[i:i + TRIAGE_BATCH] for i in range(0, len(mails), TRIAGE_BATCH)]
    results = await asyncio.gather(*(_triage_batch(b) for b in batches))
    return {uid: v for r in results for uid, v in r.items()}


async def _triage_batch(mails: list[Mail]) -> dict[int, dict[str, Any]]:
    """One model call for at most ``TRIAGE_BATCH`` mails; see :func:`triage`."""
    ids = [m.uid for m in mails]
    try:
        resp = await agent.gateway.complete([{"role": "user", "content": to_prompt(mails)}],
                                            system=agent.skill, tier="small",
                                            max_tokens=min(2048, 200 + TOKENS_PER_VERDICT * len(mails)),
                                            json_schema=schema_for(ids))
        return {int(v["id"]): v for v in json.loads(resp["text"]).get("emails", [])
                if "id" in v and int(v["id"]) in ids}
    except (GatewayError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RuntimeError(f"triage model call failed: {type(exc).__name__}") from exc


@agent.task("check")
async def check(req: TaskRequest) -> TaskResult:
    """Triage new mail since the state Alfred passed in."""
    state = req.payload.get("state") or {}
    try:
        host, user, _ = _account()
    except LookupError as exc:
        return TaskResult(status=TaskStatus.NEEDS_CLARIFICATION, result={"question": str(exc)}, confidence=1.0)
    try:
        fetched = await agent.tools.call("fetch_new_mail", {"uidvalidity": int(state.get("uidvalidity", 0)),
                                                            "last_uid": int(state.get("last_uid", 0))})
    except imaplib.IMAP4.error as exc:
        # Login failures etc.: report without echoing server text that might contain the address.
        raise RuntimeError("IMAP error (check IMAP_USER / IMAP_APP_PASSWORD)") from exc

    mails: list[Mail] = fetched["mails"]
    to_model = [m for m in mails if m.needs_model()]
    verdicts = await triage(to_model)
    entries = [_entry(m, verdicts.get(m.uid) if m in to_model else {"category": "ignore"}) for m in mails]
    kept = [e for e in entries if e["category"] != "ignore"][:40]
    result = {"kind": "check", "account": user, "checked": len(mails), "ignored": len(entries) - len(kept),
              "state": {"uidvalidity": fetched["uidvalidity"], "last_uid": fetched["last_uid"]}, "emails": kept}
    urgent = sum(1 for e in kept if e["category"] == "urgent")
    speak = f"{len(mails)} new emails, {urgent} urgent." if mails else "No new email."
    return TaskResult(result=result, speakable=speak, confidence=0.85)


# --------------------------------------------------------------------------- search
MAX_SEARCH_RESULTS = 10
# Search words go inside an IMAP command, so only plain characters are accepted
# (no quotes, backslashes, brackets or line breaks: nothing that could end the string).
SEARCH_TERM = re.compile(r"^[A-Za-z0-9@.&'_ -]{2,64}$")


def owner_today(tz_name: str | None) -> dt.date:
    """Today's date in the owner's timezone (falls back to the container's clock)."""
    try:
        return dt.datetime.now(ZoneInfo(tz_name)).date() if tz_name else dt.date.today()
    except (ZoneInfoNotFoundError, ValueError):
        return dt.date.today()


def search_criteria(query: str, days: int, today: dt.date | None = None) -> str:
    """IMAP SEARCH criteria: sender OR subject contains ``query``, within the last ``days`` calendar days.

    ``days=1`` means today only, ``days=7`` today and the six days before it.

    Raises:
        ValueError: If ``query`` has characters outside the safe set, or ``days`` is out of range.
    """
    q = " ".join(query.split())
    if not SEARCH_TERM.fullmatch(q):
        raise ValueError("search words may use letters, digits, spaces and @ . & ' _ - only (2-64 characters)")
    if not 1 <= days <= 365:
        raise ValueError("days must be 1-365")
    since = ((today or dt.date.today()) - dt.timedelta(days=days - 1)).strftime("%d-%b-%Y")
    return f'SINCE {since} OR FROM "{q}" SUBJECT "{q}"'


@agent.tool("search_mail", description="Read-only: find messages by sender or subject; headers only.")
async def search_mail(query: str, days: int, today: str) -> dict[str, Any]:
    """Return {"total": int, "mails": [Mail]} for the newest matches (runs in a thread)."""
    return await asyncio.to_thread(_search_blocking, query, days, today)


def _search_blocking(query: str, days: int, today: str) -> dict[str, Any]:
    """Blocking IMAP session; see :func:`search_mail`. Fetches headers only, with BODY.PEEK."""
    criteria = search_criteria(query, days, dt.date.fromisoformat(today))
    host, user, pw = _account()
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    conn = ReadOnlyIMAP(host, 993, proxy_url=proxy)
    try:
        conn.login(user, pw)
        conn.open_inbox()
        _, data = conn.uid("SEARCH", None, criteria)
        uids = sorted(int(u) for u in (data[0] or b"").split())
        newest = uids[-MAX_SEARCH_RESULTS:]
        mails: list[Mail] = []
        if newest:
            _, d = conn.uid("FETCH", ",".join(map(str, newest)),
                            "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            got = _parse_fetch(d)
            mails = [parse_message(u, got[u]["raw"], headers_only=True) for u in reversed(newest)
                     if got.get(u, {}).get("raw")]
        return {"total": len(uids), "mails": mails}
    finally:
        try:
            conn.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


@agent.task("search")
async def search(req: TaskRequest) -> TaskResult:
    """Find mail by sender or subject ("anything from American Express?"). No model call."""
    query = str(req.payload.get("query") or "").strip()
    days = req.payload.get("days", 90)
    days = days if isinstance(days, int) and 1 <= days <= 365 else 90
    try:
        _account()
        search_criteria(query, days)
    except (LookupError, ValueError) as exc:
        return TaskResult(status=TaskStatus.NEEDS_CLARIFICATION, result={"question": str(exc)}, confidence=1.0)
    try:
        today = owner_today(req.context.owner.get("timezone")).isoformat()
        found = await agent.tools.call("search_mail", {"query": query, "days": days, "today": today})
    except imaplib.IMAP4.error as exc:
        raise RuntimeError("IMAP error (check IMAP_USER / IMAP_APP_PASSWORD)") from exc
    emails = [{"from": m.sender[:200], "subject": m.subject[:300], "date": m.date[:40]} for m in found["mails"]]
    result = {"kind": "search", "query": query[:64], "days": days, "total": found["total"], "emails": emails}
    period = "today" if days == 1 else f"in the last {days} days"
    speak = (f"{found['total']} emails matching {query} {period}." if found["total"]
             else f"No emails matching {query} {period}.")
    return TaskResult(result=result, speakable=speak, confidence=0.95)


app = agent.app
