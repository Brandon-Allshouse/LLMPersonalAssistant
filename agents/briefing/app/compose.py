"""Assemble the briefing text in code; only the spoken summary and plan come from the model.

Keeping the sections deterministic means the model never retypes data (cheaper)
and can't misquote an amount or a time.
"""

from __future__ import annotations

from typing import Any


def _money(b: dict[str, Any]) -> str:
    amt = b.get("amount")
    cur = b.get("currency") or "USD"
    return (f"${amt:,.2f}" if cur == "USD" else f"{amt:,.2f} {cur}") if isinstance(amt, (int, float)) else "amount n/a"


def render_text(data: dict[str, Any], headlines: list[dict[str, str]], events: list[dict[str, Any]],
                overview: str, plan: list[dict[str, str]], notes: list[str]) -> str:
    """The full Discord briefing (markdown)."""
    parts: list[str] = []
    if overview:
        parts.append(f"_{overview}_")

    w = data.get("weather") or {}
    if w:
        lines = [x for x in (w.get("today"), w.get("rain")) if x]
        if lines:
            parts.append("**☀️ Weather**\n" + "\n".join(lines))

    today = [f"• {e['start']}{'–' + e['end'] if e.get('end') else ''} {e['title']}"
             + (f" ({e['location']})" if e.get("location") else "") for e in events]
    today += [f"• ⏰ {r['time']} {r['text']}" for r in data.get("reminders", [])]
    if today:
        parts.append("**📅 Today**\n" + "\n".join(today))

    mail = data.get("email") or {}
    inbox: list[str] = []
    inbox += [f"• ❗ **{m['from']}**: {m['summary']}" for m in mail.get("urgent", [])]
    inbox += [f"• ↩️ {m['from']}: {m['summary']}" for m in mail.get("needs_reply", [])[:5]]
    inbox += [f"• 📦 {p.get('item') or 'Package'} ({p.get('carrier') or '?'}): {p.get('status', '').replace('_', ' ')}"
              + (f", expected {p['expected_date']}" if p.get("expected_date") else "") for p in mail.get("packages", [])]
    inbox += [f"• 💵 {b.get('payee') or 'Bill'}: {_money(b)}" + (f" due {b['due_date']}" if b.get("due_date") else "")
              for b in mail.get("bills", [])]
    if inbox:
        parts.append("**📧 Inbox**\n" + "\n".join(inbox))
    elif mail.get("checked"):
        parts.append("**📧 Inbox**\nNothing urgent.")

    if data.get("health"):
        parts.append("**⚠️ System health**\n" + "\n".join(f"• {h}" for h in data["health"]))

    if headlines:
        # <url> stops Discord from unfurling a preview for every link.
        parts.append("**📰 Headlines**\n" + "\n".join(
            f"• [{h['title']}](<{h['link']}>) · {h['source']}" if h.get("link") else f"• {h['title']} · {h['source']}"
            for h in headlines))

    if plan:
        parts.append("**🗒️ Suggested plan** (just a suggestion)\n" + "\n".join(f"• {p['time']}: {p['item']}"
                                                                             for p in plan))

    footer = []
    if isinstance(data.get("cost_yesterday"), (int, float)):
        footer.append(f"AI spend yesterday: ${data['cost_yesterday']:.4f}")
    if data.get("shopping_items"):
        footer.append(f"{data['shopping_items']} item(s) on the shopping list")
    footer += notes
    if footer:
        parts.append("-# " + " · ".join(footer))
    return "\n\n".join(parts)[:6000]
