"""The LLM gateway: the ONLY component that can reach Claude (spec section 8).

Callers are agents (via ``POST /v1/complete`` on their private network, with
their own gateway token) and Alfred himself (routing and replies). The gateway:

* maps a *tier* (``small``/``strong``) to a model from ``config/models.yaml``,
  and never lets an agent exceed the tier in its manifest;
* caps ``max_tokens`` to the tier's limit;
* enforces budgets and caps via :class:`~app.costs.UsageTracker`, plus a
  per-agent per-minute rate limit;
* records usage, cost and an audit entry for every call;
* turns Anthropic spend-limit / billing errors into one friendly owner alert;
* optionally caches answers for agents that send a ``cache_key``.

Cost settings (see ``shared/prompt-caching.md`` in the Claude API docs):

* the system prompt always carries an explicit ``cache_control`` breakpoint, so
  tools + system (rendered in that order) are a guaranteed cache read point
  even when the conversation tail changes (Alfred's history window slides);
* top-level automatic caching is added only for conversations that continue
  (tool loops, multi-turn history). A one-shot agent prompt ends in unique
  data that is never read back, so caching its tail would only pay the 1.25x
  cache-write premium;
* each tier sets thinking/effort (Haiku: thinking off, effort low).

Security: the gateway is the only holder of the API key; callers never choose
a model ID, only a tier clamped to their manifest. Error details from the
Anthropic SDK are reduced to a short kind before anything reaches the owner.

Backend: ``api`` (Anthropic API key). The spec's ``subscription`` backend
(Claude Pro login through the Agent SDK) is not built: the Agent SDK docs say
third-party products must use API keys, not claude.ai login.
"""

from __future__ import annotations

import collections
import dataclasses
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import anthropic
from pydantic import BaseModel, ConfigDict, Field

from .audit import AuditLog
from .costs import BudgetExceeded, Notify, Usage, UsageTracker

log = logging.getLogger("alfred.gateway")

Tier = Literal["small", "strong"]
MAX_ANSWER_CACHE = 256  # entries; answers are small, this just bounds memory


class GatewayUnavailable(RuntimeError):
    """The backend cannot serve calls right now (no key, spend limit, outage)."""


class RateLimited(RuntimeError):
    """The caller exceeded its per-minute rate limit."""


class TierNotAllowed(PermissionError):
    """The caller may not use the model at all (manifest ``model_tier: none``)."""


# ------------------------------------------------------------------ wire models
class ChatMessage(BaseModel):
    """One plain-text turn from an agent."""

    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=40_000)


class CompletionRequest(BaseModel):
    """``POST /v1/complete`` body sent by agents (see ``alfred_agent.gateway``)."""

    model_config = ConfigDict(extra="forbid")
    messages: list[ChatMessage] = Field(min_length=1, max_length=40)
    system: str | None = Field(default=None, max_length=40_000)
    tier: Tier | None = None
    max_tokens: int | None = Field(default=None, ge=1, le=8192)
    cache_key: str | None = Field(default=None, max_length=200)
    # Structured output: the model's reply is guaranteed to be JSON matching this schema.
    json_schema: dict[str, Any] | None = None


@dataclass
class LLMResult:
    """What one gateway call returns."""

    text: str
    content: list[dict[str, Any]]
    stop_reason: str | None
    model: str
    usage: Usage
    usd: float
    cached_answer: bool = False

    def public(self) -> dict[str, Any]:
        """JSON response for agents (no raw blocks)."""
        return {"text": self.text, "stop_reason": self.stop_reason, "model": self.model,
                "usage": self.usage.__dict__, "cached": self.cached_answer}


# ------------------------------------------------------------------- backends
class Backend(Protocol):
    """A model provider. Returns an Anthropic ``Message``-like object."""

    async def create(self, **kwargs: Any) -> Any:
        """Send one ``messages.create`` request built by :class:`LLMGateway`."""
        ...


class AnthropicBackend:
    """Anthropic API with an API key (``LLM_BACKEND=api``).

    Args:
        api_key: Key from the Claude Console. Held only in the orchestrator.
    """

    def __init__(self, api_key: str) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=2, timeout=60.0)

    async def create(self, **kwargs: Any) -> Any:
        """Call ``messages.create`` with the gateway-built arguments."""
        return await self._client.messages.create(**kwargs)


def classify_error(exc: Exception) -> tuple[str, str]:
    """Map an Anthropic SDK error to (kind, owner-facing message).

    kind is ``limit`` (spend cap / credits / billing: alert the owner), ``auth``,
    ``transient`` (rate limit, overload, network), or ``request`` (our bug).
    """
    if isinstance(exc, (anthropic.EnforcedSpendLimitReachedError, anthropic.ContractSpendLimitReachedError)):
        return "limit", ("The Anthropic Console spending limit has been reached, so I can't think "
                         "for now. Raise the limit or wait for it to reset.")
    if isinstance(exc, anthropic.PaymentRequiredError):
        return "limit", "The Anthropic account is out of credit. Please top it up in the Console."
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return "auth", "The Anthropic API key was rejected. Please check ANTHROPIC_API_KEY in .env."
    if isinstance(exc, anthropic.RateLimitError):
        retry = exc.response.headers.get("retry-after") if exc.response is not None else None
        when = f" Try again in about {retry} seconds." if retry else ""
        return "transient", f"Anthropic is rate-limiting requests.{when}"
    if isinstance(exc, (anthropic.InternalServerError, anthropic.APIConnectionError)):
        return "transient", "Anthropic is unavailable or overloaded at the moment."
    return "request", "The model request failed."


# -------------------------------------------------------------------- gateway
@dataclass
class _RateWindow:
    """Monotonic timestamps of one caller's calls in the last minute."""

    hits: collections.deque = field(default_factory=collections.deque)


class LLMGateway:
    """Tier mapping, caps, accounting and the actual model call.

    Args:
        backend: Model provider, or ``None`` if unconfigured (calls then fail
            with :class:`GatewayUnavailable`).
        models: Parsed ``config/models.yaml``.
        tracker: Usage tracker enforcing ``config/budget.yaml``.
        audit: Audit log.
        notify: Coroutine sending a text alert to the owner.
        rate_limit_per_minute: Per-caller call limit (Alfred himself is exempt).
    """

    def __init__(self, backend: Backend | None, models: dict[str, Any], tracker: UsageTracker,
                 audit: AuditLog, notify: Notify, rate_limit_per_minute: int = 10) -> None:
        self._backend = backend
        self._models = models
        self._tracker = tracker
        self._audit = audit
        self._notify = notify
        self._rate = rate_limit_per_minute
        self._windows: dict[str, _RateWindow] = collections.defaultdict(_RateWindow)
        self._answer_cache: dict[str, tuple[float, LLMResult]] = {}
        self._limit_alerted_at = 0.0

    @property
    def enabled(self) -> bool:
        """True when a backend is configured."""
        return self._backend is not None

    def tier_config(self, tier: str) -> dict[str, Any]:
        """The ``tiers.<tier>`` block from models.yaml."""
        return self._models["tiers"][tier]

    @staticmethod
    def effective_tier(requested: str | None, manifest_tier: str) -> str:
        """Clamp a requested tier to the manifest's tier.

        Raises:
            TierNotAllowed: If the manifest says ``none``.
        """
        if manifest_tier == "none":
            raise TierNotAllowed("this agent may not call the model")
        if manifest_tier == "small":
            return "small"
        return requested or manifest_tier

    def _check_rate(self, caller: str) -> None:
        """Sliding one-minute window per caller.

        Raises:
            RateLimited: If ``caller`` already made ``rate_limit_per_minute`` calls.
        """
        if caller == "alfred":
            return
        now, window = time.monotonic(), self._windows[caller].hits
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self._rate:
            raise RateLimited(caller)
        window.append(now)

    def _build_kwargs(self, tier: str, system: str | None, messages: list[dict[str, Any]],
                      max_tokens: int | None, tools: list[dict[str, Any]] | None,
                      json_schema: dict[str, Any] | None = None,
                      cache_tail: bool | None = None) -> dict[str, Any]:
        """Build ``messages.create`` arguments for one call.

        Args:
            tier: ``small`` or ``strong`` (already clamped to the caller's manifest).
            system: System prompt; sent as one text block with a cache breakpoint.
            messages: Conversation, oldest first.
            max_tokens: Requested cap; never above the tier's ``max_tokens``.
            tools: Tool definitions (must be byte-stable between calls to cache).
            json_schema: Optional structured-output schema.
            cache_tail: Also cache the conversation tail (top-level automatic
                caching). ``None`` means "only if the conversation continues":
                tools are offered or there is earlier history.

        Returns:
            Keyword arguments for the backend.
        """
        cfg = self.tier_config(tier)
        kwargs: dict[str, Any] = {
            "model": cfg["model"],
            "max_tokens": min(max_tokens or cfg["max_tokens"], cfg["max_tokens"]),
            "messages": messages,
        }
        if cache_tail is None:
            cache_tail = bool(tools) or len(messages) > 1
        if cache_tail:
            # Automatic caching: the breakpoint follows the newest block, so the
            # next round of a tool loop (or the next turn) reads everything before it.
            kwargs["cache_control"] = {"type": "ephemeral"}
        if system:
            # Explicit breakpoint on the stable prefix (tools render before system,
            # so both are cached together). Prefixes under the model's minimum
            # simply don't cache; there is no charge for the marker.
            kwargs["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if tools:
            kwargs["tools"] = tools
        if cfg.get("thinking"):
            kwargs["thinking"] = {"type": cfg["thinking"]}
        output_config: dict[str, Any] = {}
        if cfg.get("effort"):
            output_config["effort"] = cfg["effort"]
        if json_schema:
            output_config["format"] = {"type": "json_schema", "schema": json_schema}
        if output_config:
            kwargs["output_config"] = output_config
        return kwargs

    def _cache_get(self, ck: str) -> LLMResult | None:
        """A still-fresh cached answer for key ``ck``; expired entries are dropped."""
        hit = self._answer_cache.get(ck)
        if hit is None:
            return None
        if hit[0] <= time.time():
            self._answer_cache.pop(ck, None)
            return None
        return hit[1]

    def _cache_put(self, ck: str, result: LLMResult) -> None:
        """Store an answer, first evicting expired entries so the cache can't grow without bound."""
        now = time.time()
        for key in [k for k, (exp, _) in self._answer_cache.items() if exp <= now]:
            del self._answer_cache[key]
        if len(self._answer_cache) >= MAX_ANSWER_CACHE:
            # Still full of live entries: drop the one closest to expiry.
            del self._answer_cache[min(self._answer_cache, key=lambda k: self._answer_cache[k][0])]
        self._answer_cache[ck] = (now + float(self._models.get("response_cache_ttl_s", 900)), result)

    async def complete(self, caller: str, *, tier: str, messages: list[dict[str, Any]],
                       system: str | None = None, max_tokens: int | None = None,
                       tools: list[dict[str, Any]] | None = None, cache_key: str | None = None,
                       json_schema: dict[str, Any] | None = None, cache_tail: bool | None = None,
                       daily_usd: float = 0.0) -> LLMResult:
        """Make one model call on behalf of ``caller``.

        Args:
            caller: ``alfred`` or the authenticated agent name (never taken from the request body).
            tier: Effective tier (see :meth:`effective_tier`).
            messages: Conversation, oldest first.
            system: System prompt (kept byte-stable by callers so it caches).
            max_tokens: Requested output cap; clamped to the tier.
            tools: Tool definitions.
            cache_key: Opt-in answer cache key; identical requests within
                ``response_cache_ttl_s`` return the stored answer with no model call.
            json_schema: Structured-output schema for the reply.
            cache_tail: See :meth:`_build_kwargs`.
            daily_usd: The agent manifest's ``budget_usd_per_day`` (0 = no per-agent dollar cap).

        Returns:
            The model's text and content blocks, usage and cost.

        Raises:
            GatewayUnavailable: No backend, spend limit/billing problem, or outage.
            BudgetExceeded: A cap in budget.yaml is reached.
            RateLimited: Caller exceeded its per-minute limit.
        """
        if self._backend is None:
            raise GatewayUnavailable("no LLM backend configured")

        ck = None
        if cache_key:
            body = json.dumps([tier, system, messages, max_tokens, tools, json_schema], sort_keys=True, default=str)
            ck = f"{caller}:{cache_key}:{hashlib.sha256(body.encode()).hexdigest()}"
            hit = self._cache_get(ck)
            if hit is not None:
                # A cached answer costs nothing, so it doesn't count against the rate limit.
                self._audit.record("model_call", caller, cached=True, tier=tier)
                return dataclasses.replace(hit, cached_answer=True)

        self._check_rate(caller)
        await self._tracker.check(caller, daily_usd)
        kwargs = self._build_kwargs(tier, system, messages, max_tokens, tools, json_schema, cache_tail)
        try:
            resp = await self._backend.create(**kwargs)
        except anthropic.APIError as exc:
            kind, message = classify_error(exc)
            self._audit.record("model_error", caller, error_kind=kind, error=type(exc).__name__)
            if kind in {"limit", "auth"}:
                # One alert per hour at most, so a burst of callers doesn't spam the owner.
                if time.time() - self._limit_alerted_at > 3600:
                    self._limit_alerted_at = time.time()
                    await self._notify(f"⚠️ {message}")
                raise GatewayUnavailable(kind) from exc
            if kind == "transient":
                raise GatewayUnavailable(message) from exc
            raise

        u = resp.usage
        usage = Usage(input_tokens=u.input_tokens or 0, output_tokens=u.output_tokens or 0,
                      cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                      cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0)
        usd = await self._tracker.record(caller, kwargs["model"], usage, daily_usd)
        content = [_block_to_dict(b) for b in resp.content]
        text = "".join(b["text"] for b in content if b.get("type") == "text")
        self._audit.record("model_call", caller, model=kwargs["model"], tier=tier, usd=round(usd, 6),
                           in_tok=usage.input_tokens, out_tok=usage.output_tokens,
                           cache_read=usage.cache_read_tokens, cache_write=usage.cache_write_tokens,
                           stop=resp.stop_reason)
        result = LLMResult(text=text, content=content, stop_reason=resp.stop_reason, model=kwargs["model"],
                           usage=usage, usd=usd)
        if ck:
            self._cache_put(ck, result)
        return result


def _block_to_dict(block: Any) -> dict[str, Any]:
    """Turn an SDK content block into the dict shape the API accepts back."""
    t = getattr(block, "type", None)
    if t == "text":
        return {"type": "text", "text": block.text}
    if t == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    return dict(block)


__all__ = ["AnthropicBackend", "BudgetExceeded", "ChatMessage", "CompletionRequest", "GatewayUnavailable",
           "LLMGateway", "LLMResult", "RateLimited", "TierNotAllowed", "classify_error"]
