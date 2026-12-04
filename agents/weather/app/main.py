"""weather agent: answers weather questions from Open-Meteo with plain code (no model).

Reaches the internet only through the egress proxy (``HTTPS_PROXY`` is set by
``gen_compose.py``), which allows ``api.open-meteo.com`` and nothing else.
Responses are cached for 15 minutes per (location, units).
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from alfred_agent import Agent, TaskRequest, TaskResult, TaskStatus, setup_logging

from .forecast import API_URL, request_params, summarize

CACHE_TTL_S = 900
DAYS = {"today", "tomorrow", "week"}

setup_logging("agent-weather")
agent = Agent.from_env()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


@agent.tool("get_forecast", description="Fetch current conditions plus a 7-day hourly/daily forecast.",
            input_schema={"type": "object", "required": ["latitude", "longitude"],
                          "properties": {"latitude": {"type": "number"}, "longitude": {"type": "number"},
                                         "units": {"type": "object"}}})
async def get_forecast(latitude: float, longitude: float, units: dict[str, str] | None = None) -> dict[str, Any]:
    """Return the raw Open-Meteo forecast, from cache when fresh."""
    params = request_params(latitude, longitude, units or {})
    key = repr(sorted(params.items()))
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    async with httpx.AsyncClient(timeout=15.0) as client:  # trust_env: uses HTTPS_PROXY
        resp = await client.get(API_URL, params=params)
        resp.raise_for_status()
        data = resp.json()
    now = time.time()
    for stale in [k for k, (exp, _) in _cache.items() if exp <= now]:  # keep memory bounded
        del _cache[stale]
    _cache[key] = (now + CACHE_TTL_S, data)
    return data


@agent.task("current", "forecast", "will_it_rain", "what_to_wear")
async def weather(req: TaskRequest) -> TaskResult:
    """Answer one weather task for the owner's configured location."""
    loc = req.context.owner.get("location") or {}
    units = req.context.owner.get("units") or {}
    if "latitude" not in loc or "longitude" not in loc:
        return TaskResult(status=TaskStatus.NEEDS_CLARIFICATION,
                          result={"kind": req.type, "location": "", "units": {"temperature": "", "wind_speed": "",
                                                                             "precipitation": ""},
                                  "summary": "No location is configured in config/owner.yaml."},
                          confidence=1.0)
    day = req.payload.get("day", "today")
    day = day if day in DAYS else "today"
    try:
        data = await agent.tools.call("get_forecast", {"latitude": loc["latitude"], "longitude": loc["longitude"],
                                                       "units": units})
    except httpx.HTTPError as exc:
        # Report failure plainly rather than guessing (skill.md rule).
        raise RuntimeError(f"forecast fetch failed: {type(exc).__name__}") from exc
    result = summarize(req.type, day, data, units)
    result["location"] = str(loc.get("name", "your location"))[:100]
    return TaskResult(result=result, speakable=result["summary"], confidence=0.9)


app = agent.app
