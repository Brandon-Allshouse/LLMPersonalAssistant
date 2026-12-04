"""Client for Alfred's LLM gateway.

Agents never hold Claude credentials. Every model call goes to the gateway that
Alfred exposes on the agent's private network, authenticated with this agent's
own gateway token. The gateway enforces the model tier, ``max_tokens`` cap,
budgets and rate limits (spec section 8); this client only carries text.
"""

from __future__ import annotations

from typing import Any

import httpx


class GatewayError(RuntimeError):
    """Raised when the gateway refuses or fails a model call."""


class GatewayClient:
    """Minimal async client for ``POST /v1/complete`` on the gateway.

    Args:
        base_url: Gateway URL on the agent network, e.g. ``http://alfred:8200``.
        token: This agent's gateway token. Never logged.
        agent: Agent name, sent for audit purposes (the gateway trusts the
            token, not this field).
        timeout: Request timeout in seconds.
    """

    def __init__(self, base_url: str, token: str, agent: str, timeout: float = 60.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._agent = agent
        self._timeout = timeout

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        tier: str | None = None,
        max_tokens: int | None = None,
        cache_key: str | None = None,
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ask the gateway for one model completion.

        Args:
            messages: ``[{"role": "user"|"assistant", "content": str}, ...]``.
            system: System prompt (usually the agent's ``skill.md``).
            tier: ``small`` or ``strong``; the gateway caps it to the manifest.
            max_tokens: Requested cap; the gateway applies its own lower cap.
            cache_key: Optional key the gateway may use to reuse a recent answer.
            json_schema: Optional JSON Schema; the reply ``text`` is then
                guaranteed to be JSON matching it (structured output).

        Returns:
            The gateway's JSON response (``{"text": ..., "usage": {...}}``).

        Raises:
            GatewayError: On refusal (budget, rate limit, auth), transport
                failure, or a reply that is not JSON with a string ``text``.

        Security: the token goes only in the ``Authorization`` header and is
        never put in an exception message; ``trust_env=False`` keeps the call
        off the egress proxy.
        """
        body: dict[str, Any] = {"messages": messages}
        if system is not None:
            body["system"] = system
        if tier is not None:
            body["tier"] = tier
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if cache_key is not None:
            body["cache_key"] = cache_key
        if json_schema is not None:
            body["json_schema"] = json_schema
        headers = {"Authorization": f"Bearer {self._token}", "X-Alfred-Agent": self._agent}
        # trust_env=False: the gateway is on the private network and must never
        # be reached through the egress proxy.
        async with httpx.AsyncClient(timeout=self._timeout, trust_env=False) as client:
            try:
                resp = await client.post(f"{self._base_url}/v1/complete", json=body, headers=headers)
            except httpx.HTTPError as exc:
                raise GatewayError(f"gateway unreachable: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise GatewayError(f"gateway refused call: HTTP {resp.status_code}")
        # Validate the shape at the boundary so callers can rely on resp["text"]
        # being a string instead of each one guarding against odd replies.
        try:
            data = resp.json()
        except ValueError as exc:
            raise GatewayError("gateway returned invalid JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("text"), str):
            raise GatewayError("gateway reply has no text")
        return data
