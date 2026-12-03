"""email agent: read-only inbox triage.

One ``check``:
1. EXAMINE the inbox (read-only) and find messages newer than the last UID
   Alfred passed in ``payload.state`` (first run: the last 24 hours).
2. Fetch them with BODY.PEEK (never marks anything read), parse to short text.
3. Bulk mail with no shipping/billing/security words -> ``ignore`` in code.
4. Everything else -> ONE batched small-model call with structured output.
   No new mail -> no model call at all.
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

from alfred_agent import Agent, GatewayError, TaskRequest, TaskResult, TaskStatus, setup_logging

from .imap_readonly import ReadOnlyIMAP
from .parsing import Mail, parse_message, to_prompt

MAX_PER_CHECK = 25
MAX_FULL_BYTES = 300_000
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
    verdicts: dict[int, dict[str, Any]] = {}
    if to_model:  # no new (non-bulk) mail -> no model call at all
        try:
            resp = await agent.gateway.complete([{"role": "user", "content": to_prompt(to_model)}],
                                                system=agent.skill, tier="small", max_tokens=2048,
                                                json_schema=MODEL_SCHEMA)
            verdicts = {int(v["id"]): v for v in json.loads(resp["text"]).get("emails", []) if "id" in v}
        except (GatewayError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"triage model call failed: {type(exc).__name__}") from exc

    entries = [_entry(m, verdicts.get(m.uid) if m in to_model else {"category": "ignore"}) for m in mails]
    kept = [e for e in entries if e["category"] != "ignore"][:40]
    result = {"kind": "check", "account": user, "checked": len(mails), "ignored": len(entries) - len(kept),
              "state": {"uidvalidity": fetched["uidvalidity"], "last_uid": fetched["last_uid"]}, "emails": kept}
    urgent = sum(1 for e in kept if e["category"] == "urgent")
    speak = f"{len(mails)} new emails, {urgent} urgent." if mails else "No new email."
    return TaskResult(result=result, speakable=speak, confidence=0.85)


app = agent.app
