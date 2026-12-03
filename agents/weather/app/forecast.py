"""Pure weather logic: Open-Meteo request parameters and turning the response into answers.

Kept free of I/O so it can be unit-tested with a recorded response.
Open-Meteo returns local times (``timezone=auto``) as ``YYYY-MM-DDTHH:MM``.
"""

from __future__ import annotations

from typing import Any

API_URL = "https://api.open-meteo.com/v1/forecast"
RAIN_THRESHOLD = 40  # % chance at which an hour counts as "likely rain"

# WMO weather interpretation codes (Open-Meteo docs).
WMO = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle",
    57: "freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain",
    67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "violent showers", 85: "light snow showers",
    86: "snow showers", 95: "thunderstorm", 96: "thunderstorm with hail", 99: "severe thunderstorm with hail",
}


def describe(code: Any) -> str:
    """Human description of a WMO code."""
    return WMO.get(int(code), "unknown conditions") if code is not None else "unknown conditions"


def unit_labels(units: dict[str, str]) -> dict[str, str]:
    """Display units matching the request parameters."""
    imperial = units.get("temperature", "fahrenheit") == "fahrenheit"
    return {"temperature": "°F" if imperial else "°C",
            "wind_speed": "km/h" if units.get("wind_speed") == "kmh" else "mph",
            "precipitation": "in" if imperial else "mm"}


def request_params(lat: float, lon: float, units: dict[str, str]) -> dict[str, Any]:
    """Query parameters for one Open-Meteo call covering every task type."""
    imperial = units.get("temperature", "fahrenheit") == "fahrenheit"
    return {
        "latitude": round(float(lat), 4),
        "longitude": round(float(lon), 4),
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,"
                   "wind_speed_10m",
        "hourly": "temperature_2m,precipitation_probability,precipitation,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "precipitation_sum,uv_index_max,wind_speed_10m_max,sunrise,sunset",
        "timezone": "auto",
        "forecast_days": 7,
        "temperature_unit": "fahrenheit" if imperial else "celsius",
        "wind_speed_unit": "kmh" if units.get("wind_speed") == "kmh" else "mph",
        "precipitation_unit": "inch" if imperial else "mm",
    }


def _r(x: Any) -> float | None:
    return None if x is None else round(float(x), 1)


def current(data: dict[str, Any]) -> dict[str, Any]:
    """Conditions right now."""
    c = data["current"]
    return {"time": c["time"], "temperature": _r(c["temperature_2m"]), "feels_like": _r(c["apparent_temperature"]),
            "conditions": describe(c.get("weather_code")), "wind_speed": _r(c["wind_speed_10m"]),
            "humidity": _r(c["relative_humidity_2m"]), "precipitation": _r(c.get("precipitation", 0))}


def days(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Daily forecast, today first."""
    d = data["daily"]
    out = []
    for i, date in enumerate(d["time"]):
        out.append({
            "date": date, "conditions": describe(d["weather_code"][i]),
            "high": _r(d["temperature_2m_max"][i]), "low": _r(d["temperature_2m_min"][i]),
            "rain_chance": _r(d["precipitation_probability_max"][i]), "precipitation": _r(d["precipitation_sum"][i]),
            "uv_index": _r(d["uv_index_max"][i]), "wind_max": _r(d["wind_speed_10m_max"][i]),
            "sunrise": d["sunrise"][i][-5:], "sunset": d["sunset"][i][-5:],
        })
    return out


def day_index(day: str) -> int:
    """0 for today, 1 for tomorrow."""
    return 1 if day == "tomorrow" else 0


def rain(data: dict[str, Any], day: str = "today") -> dict[str, Any]:
    """Will it rain on ``day``? Groups consecutive likely-rain hours into windows.

    For today, only hours from the current hour onward count.
    """
    date = data["daily"]["time"][day_index(day)]
    now_hour = data["current"]["time"][:13]
    h = data["hourly"]
    windows: list[dict[str, Any]] = []
    max_chance = 0.0
    for t, p in zip(h["time"], h["precipitation_probability"]):
        if not t.startswith(date) or (day == "today" and t[:13] < now_hour) or p is None:
            continue
        max_chance = max(max_chance, float(p))
        if p >= RAIN_THRESHOLD:
            hour = t[11:16]
            if windows and windows[-1]["_next"] == t:
                windows[-1].update(end=_plus_hour(hour), max_chance=max(windows[-1]["max_chance"], float(p)))
            else:
                windows.append({"start": hour, "end": _plus_hour(hour), "max_chance": float(p)})
            windows[-1]["_next"] = f"{date}T{_plus_hour(hour)}"
    for w in windows:
        w.pop("_next", None)
    return {"likely": bool(windows), "day": date, "max_chance": max_chance, "windows": windows}


def _plus_hour(hhmm: str) -> str:
    return f"{(int(hhmm[:2]) + 1) % 24:02d}:00"


def wear_advice(cur: dict[str, Any], today: dict[str, Any], rain_info: dict[str, Any], units: dict[str, str]) -> list[str]:
    """Rule-based clothing advice from feels-like temperature, rain, wind and UV."""
    f = cur["feels_like"]
    if units.get("temperature", "fahrenheit") != "fahrenheit":
        f = f * 9 / 5 + 32  # thresholds below are in °F
    if f < 25:
        advice = ["Heavy winter coat, hat and gloves."]
    elif f < 40:
        advice = ["A warm coat; gloves wouldn't go amiss."]
    elif f < 55:
        advice = ["A jacket or a warm jumper."]
    elif f < 68:
        advice = ["Light layers; a light jacket for the evening."]
    elif f < 80:
        advice = ["Short sleeves will do."]
    else:
        advice = ["Light, breathable clothing, and keep hydrated."]
    if rain_info["likely"]:
        first = rain_info["windows"][0]
        advice.append(f"Take an umbrella: rain likely from {first['start']} (up to {first['max_chance']:.0f}%).")
    wind = today.get("wind_max") or 0
    if wind >= (40 if units.get("wind_speed") == "kmh" else 25):
        advice.append("It'll be windy, so something windproof.")
    if (today.get("uv_index") or 0) >= 6:
        advice.append("High UV: sunglasses and sunscreen.")
    return advice


def summarize(kind: str, payload_day: str, data: dict[str, Any], units: dict[str, str]) -> dict[str, Any]:
    """Build the task result for ``kind``."""
    labels = unit_labels(units)
    deg = labels["temperature"]
    cur, ds = current(data), days(data)
    out: dict[str, Any] = {"kind": kind, "units": labels}
    if kind == "current":
        out["current"] = cur
        out["summary"] = (f"{cur['conditions'].capitalize()}, {cur['temperature']:.0f}{deg} "
                          f"(feels like {cur['feels_like']:.0f}{deg}), wind {cur['wind_speed']:.0f} {labels['wind_speed']}.")
    elif kind == "forecast":
        sel = ds if payload_day == "week" else [ds[day_index(payload_day)]]
        out["days"] = sel
        d0 = sel[0]
        out["summary"] = (f"{'This week' if payload_day == 'week' else payload_day.capitalize()}: "
                          f"{d0['conditions']}, high {d0['high']:.0f}{deg}, low {d0['low']:.0f}{deg}, "
                          f"{d0['rain_chance'] or 0:.0f}% chance of rain.")
    elif kind == "will_it_rain":
        day = payload_day if payload_day in {"today", "tomorrow"} else "today"
        r = rain(data, day)
        out["rain"] = r
        if r["likely"]:
            spans = ", ".join(f"{w['start']}–{w['end']} ({w['max_chance']:.0f}%)" for w in r["windows"][:4])
            out["summary"] = f"Rain likely {day}: {spans}."
        else:
            rest = " for the rest of the day" if day == "today" else ""
            out["summary"] = f"No rain expected {day}{rest} (highest chance {r['max_chance']:.0f}%)."
    elif kind == "what_to_wear":
        r = rain(data, "today")
        out["current"], out["rain"] = cur, r
        out["advice"] = wear_advice(cur, ds[0], r, units)
        out["summary"] = (f"Feels like {cur['feels_like']:.0f}{deg}, {cur['conditions']}. " + " ".join(out["advice"]))
    return out
