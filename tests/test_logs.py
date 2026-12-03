"""Log redaction backstop."""

from __future__ import annotations

from alfred_agent.logs import redact


def test_redacts_common_secret_shapes() -> None:
    fake_discord = "MTAxMDEwMTAxMDEwMTAxMDEw.AbCdEf.abcdefghijklmnopqrstuvwxyz0123"
    for raw in [
        "Authorization: Bearer abcdefghijklmnop",
        f"token {fake_discord}",
        "key sk-ant-api03-abcdefghijklmnop",
        "password=hunter2 next",
        "IMAP_APP_PASSWORD: abcd efgh",
    ]:
        out = redact(raw)
        assert "[REDACTED]" in out, raw
    assert fake_discord not in redact(fake_discord)
    assert "hunter2" not in redact("password=hunter2")


def test_leaves_normal_text() -> None:
    assert redact("Rain at four, umbrella advised.") == "Rain at four, umbrella advised."
