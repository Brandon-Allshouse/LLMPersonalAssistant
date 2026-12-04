"""SDK boundary checks added in the agent audit: payload validation, gateway reply
validation and log redaction of URL-borne secrets. No network: the gateway's
HTTP transport is replaced with ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from alfred_agent import Agent, GatewayClient, GatewayError, TaskResult, redact

SECRET = "s3cret-for-tests"
AUTH = {"Authorization": f"Bearer {SECRET}"}
PAYLOAD_SCHEMA = {"type": "object", "required": ["text"],
                  "properties": {"text": {"type": "string", "maxLength": 20},
                                 "day": {"type": "string", "enum": ["today", "tomorrow"]}}}


def _client(make_agent, seen: list) -> TestClient:
    agent = Agent(make_agent(payload_schema=PAYLOAD_SCHEMA), name="demo", task_secret=SECRET)

    @agent.task("do")
    def handler(req):
        seen.append(req.payload)
        return TaskResult(result={"value": 1})

    return TestClient(agent.app)


@pytest.mark.parametrize("payload,field", [({"text": 5}, "text"), ({"text": "x", "day": "someday"}, "day"),
                                           ({"text": "y" * 21}, "text")])
def test_payload_breaking_schema_rejected_before_handler(make_agent, payload, field) -> None:
    seen: list = []
    r = _client(make_agent, seen).post("/task", json={"task_id": "a", "type": "do", "payload": payload},
                                       headers=AUTH).json()
    assert r["status"] == "needs_clarification" and field in r["result"]["question"]
    assert seen == [], "handler never ran"
    assert "someday" not in r["result"]["question"], "the rejected value is not echoed back"


def test_valid_payload_and_missing_required_reach_handler(make_agent) -> None:
    """``required`` is left to the handler (the router may name a field differently)."""
    seen: list = []
    client = _client(make_agent, seen)
    for payload in ({"text": "hi", "day": "today"}, {"task": "stretch"}):
        r = client.post("/task", json={"task_id": "a", "type": "do", "payload": payload}, headers=AUTH).json()
        assert r["status"] == "ok"
    assert len(seen) == 2


def _gateway(monkeypatch, handler) -> GatewayClient:
    real = httpx.AsyncClient

    def fake(*args, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*args, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", fake)
    return GatewayClient("http://alfred:8200", "tok-123456789", "demo")


def test_gateway_sends_token_and_returns_text(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer tok-123456789"
        assert request.url.path == "/v1/complete"
        return httpx.Response(200, json={"text": "hello", "usage": {}})

    out = asyncio.run(_gateway(monkeypatch, handler).complete([{"role": "user", "content": "x"}], max_tokens=10))
    assert out["text"] == "hello"


@pytest.mark.parametrize("response", [httpx.Response(200, text="not json"), httpx.Response(200, json=["x"]),
                                      httpx.Response(200, json={"usage": {}}), httpx.Response(429, json={}),
                                      httpx.Response(200, json={"text": None})])
def test_gateway_malformed_or_refused_reply_is_gateway_error(monkeypatch, response) -> None:
    gw = _gateway(monkeypatch, lambda request: response)
    with pytest.raises(GatewayError) as exc:
        asyncio.run(gw.complete([{"role": "user", "content": "x"}]))
    assert "tok-123456789" not in str(exc.value)


def test_gateway_unreachable_is_gateway_error(monkeypatch) -> None:
    def handler(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(GatewayError):
        asyncio.run(_gateway(monkeypatch, handler).complete([{"role": "user", "content": "x"}]))


def test_redacts_url_secrets() -> None:
    ics = "Client error for url 'https://calendar.google.com/calendar/ical/me%40x.com/private-0123abcd4567ef89/basic.ics'"
    out = redact(ics)
    assert "0123abcd4567ef89" not in out and "/private-[REDACTED]/basic.ics" in out
    out = redact("proxy http://user:hunter2@proxy:3128 refused")
    assert "hunter2" not in out and "http://[REDACTED]@proxy:3128" in out
    assert redact("https://feeds.npr.org/1001/rss.xml") == "https://feeds.npr.org/1001/rss.xml"
