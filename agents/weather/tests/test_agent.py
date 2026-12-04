"""Tests for the weather agent. No network: a synthetic Open-Meteo response is pre-loaded into the cache."""

from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parents[1]
SECRET = "test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}
OWNER = {"location": {"name": "Testville", "latitude": 40.0, "longitude": -74.0},
         "units": {"temperature": "fahrenheit", "wind_speed": "mph"}}


def fake_forecast(rain_hours: tuple[int, ...] = (15, 16), now_hour: int = 9) -> dict:
    """Open-Meteo-shaped data: today 2026-12-03 and six more days."""
    dates = [f"2026-12-{d:02d}" for d in range(3, 10)]
    hourly_t, probs = [], []
    for d in dates[:2]:
        for h in range(24):
            hourly_t.append(f"{d}T{h:02d}:00")
            probs.append(80 if (d == dates[0] and h in rain_hours) else 10)
    n = len(hourly_t)
    return {
        "current": {"time": f"{dates[0]}T{now_hour:02d}:15", "temperature_2m": 48.2, "apparent_temperature": 44.0,
                    "relative_humidity_2m": 70, "precipitation": 0.0, "weather_code": 3, "wind_speed_10m": 9.5},
        "hourly": {"time": hourly_t, "temperature_2m": [45.0] * n, "precipitation_probability": probs,
                   "precipitation": [0.0] * n, "weather_code": [3] * n},
        "daily": {"time": dates, "weather_code": [61] + [1] * 6, "temperature_2m_max": [52.0] * 7,
                  "temperature_2m_min": [38.0] * 7, "precipitation_probability_max": [80] + [5] * 6,
                  "precipitation_sum": [0.2] + [0.0] * 6, "uv_index_max": [2.0] * 7,
                  "wind_speed_10m_max": [12.0] * 7, "sunrise": [f"{d}T07:05" for d in dates],
                  "sunset": [f"{d}T16:30" for d in dates]},
    }


@pytest.fixture()
def load(monkeypatch: pytest.MonkeyPatch):
    def _load(data: dict) -> TestClient:
        monkeypatch.setenv("AGENT_DIR", str(AGENT_DIR))
        monkeypatch.setenv("AGENT_NAME", "weather")
        monkeypatch.setenv("ALFRED_TASK_SECRET", SECRET)
        monkeypatch.syspath_prepend(str(AGENT_DIR))
        for mod in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
            sys.modules.pop(mod)
        main = importlib.import_module("app.main")
        forecast = importlib.import_module("app.forecast")
        params = forecast.request_params(40.0, -74.0, OWNER["units"])
        main._cache[repr(sorted(params.items()))] = (time.time() + 60, data)
        return TestClient(main.app)
    return _load


def _ask(client: TestClient, type_: str, payload: dict | None = None) -> dict:
    body = {"task_id": "t1", "type": type_, "payload": payload or {}, "context": {"owner": OWNER}}
    r = client.post("/task", json=body, headers=AUTH)
    assert r.status_code == 200
    return r.json()


def test_will_it_rain_finds_window(load) -> None:
    r = _ask(load(fake_forecast()), "will_it_rain")
    assert r["status"] == "ok"
    assert r["result"]["rain"]["likely"] is True
    assert r["result"]["rain"]["windows"][0] == {"start": "15:00", "end": "17:00", "max_chance": 80.0}
    assert "15:00" in r["speakable"]


def test_rain_already_passed_is_not_reported(load) -> None:
    r = _ask(load(fake_forecast(rain_hours=(6, 7), now_hour=9)), "will_it_rain")
    assert r["result"]["rain"]["likely"] is False
    assert "No rain expected today" in r["result"]["summary"]


def test_current_and_forecast(load) -> None:
    client = load(fake_forecast())
    cur = _ask(client, "current")["result"]
    assert cur["current"]["temperature"] == 48.2 and cur["current"]["conditions"] == "overcast"
    assert cur["location"] == "Testville" and cur["units"]["temperature"] == "°F"
    week = _ask(client, "forecast", {"day": "week"})["result"]
    assert len(week["days"]) == 7 and week["days"][0]["conditions"] == "light rain"


def test_what_to_wear(load) -> None:
    r = _ask(load(fake_forecast()), "what_to_wear")["result"]
    assert any("umbrella" in a for a in r["advice"]) and any("jacket" in a or "coat" in a for a in r["advice"])


def test_missing_location_asks(load) -> None:
    client = load(fake_forecast())
    body = {"task_id": "t1", "type": "current", "payload": {}, "context": {"owner": {}}}
    assert client.post("/task", json=body, headers=AUTH).json()["status"] == "needs_clarification"


def test_unknown_task_out_of_scope(load) -> None:
    assert _ask(load(fake_forecast()), "send_email")["status"] == "out_of_scope"


def test_fetch_uses_cache_then_refetches_and_evicts_stale(load, monkeypatch) -> None:
    """No network: httpx is given a mock transport. Fresh cache = no request; stale entries are dropped."""
    import asyncio
    import httpx
    load(fake_forecast())
    main = sys.modules["app.main"]
    hits = []
    real = httpx.AsyncClient

    def fake(*a, **kw):
        kw["transport"] = httpx.MockTransport(lambda req: (hits.append(req.url.host), httpx.Response(
            200, json=fake_forecast()))[1])
        return real(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", fake)
    asyncio.run(main.get_forecast(40.0, -74.0, OWNER["units"]))
    assert hits == [], "fresh cache answers without a request"
    main._cache["stale"] = (time.time() - 1, {})
    asyncio.run(main.get_forecast(10.0, 10.0, OWNER["units"]))
    assert hits == ["api.open-meteo.com"] and "stale" not in main._cache


def test_bad_day_enum_rejected_by_sdk(load) -> None:
    r = _ask(load(fake_forecast()), "forecast", {"day": "someday"})
    assert r["status"] == "needs_clarification" and "day" in r["result"]["question"]
