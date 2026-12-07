import logging
from datetime import date, timedelta
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger("weather_service")

OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# WMO Weather interpretation codes (WW)
WMO_CODE_DESCRIPTIONS: Dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snow fall",
    73: "Moderate snow fall",
    75: "Heavy snow fall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


def describe_weather_code(code: Optional[int]) -> str:
    """Convert a WMO weather code into a human-readable condition label."""
    if code is None:
        return "Unknown"
    return WMO_CODE_DESCRIPTIONS.get(int(code), f"Weather code {code}")


def is_outdoor_friendly(
    weather_code: Optional[int],
    precip_probability: Optional[int],
    temp_max_f: Optional[float],
) -> bool:
    """Determine whether conditions are comfortable for outdoor activities."""
    if weather_code is not None and int(weather_code) >= 51:
        return False
    if precip_probability is not None and int(precip_probability) >= 50:
        return False
    if temp_max_f is not None and (temp_max_f > 98.0 or temp_max_f < 42.0):
        return False
    return True


async def get_weather_for_date(
    lat: float,
    lon: float,
    target_date: date,
) -> Dict[str, Any]:
    """
    Fetch daily forecast data from Open-Meteo for a given coordinate and date.
    Open-Meteo supports forecasts up to 16 days ahead; dates outside that range
    return a clean 'unavailable' payload without raising errors.
    """
    today = date.today()
    max_forecast_date = today + timedelta(days=15)

    if target_date < today or target_date > max_forecast_date:
        return {
            "status": "unavailable",
            "reason": "Target date is outside Open-Meteo's 16-day forecast window.",
            "date": target_date.isoformat(),
            "lat": lat,
            "lon": lon,
            "weather_code": None,
            "condition": "Forecast unavailable",
            "temp_max_f": None,
            "temp_min_f": None,
            "precip_probability": None,
            "is_outdoor_friendly": True,
        }

    params = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "temperature_unit": "fahrenheit",
        "timezone": "auto",
        "start_date": target_date.isoformat(),
        "end_date": target_date.isoformat(),
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(OPEN_METEO_FORECAST_URL, params=params)
            resp.raise_for_status()
            payload = resp.json()

        daily = payload.get("daily", {})
        dates = daily.get("time", [])
        if not dates:
            raise ValueError("Open-Meteo returned no daily entries.")

        code = (daily.get("weather_code") or [None])[0]
        temp_max = (daily.get("temperature_2m_max") or [None])[0]
        temp_min = (daily.get("temperature_2m_min") or [None])[0]
        precip_prob = (daily.get("precipitation_probability_max") or [None])[0]

        return {
            "status": "ok",
            "reason": None,
            "date": target_date.isoformat(),
            "lat": lat,
            "lon": lon,
            "weather_code": int(code) if code is not None else None,
            "condition": describe_weather_code(code),
            "temp_max_f": float(temp_max) if temp_max is not None else None,
            "temp_min_f": float(temp_min) if temp_min is not None else None,
            "precip_probability": int(precip_prob) if precip_prob is not None else None,
            "is_outdoor_friendly": is_outdoor_friendly(code, precip_prob, temp_max),
        }
    except Exception as exc:
        logger.warning("Open-Meteo weather lookup failed for (%s, %s) on %s: %s", lat, lon, target_date, exc)
        return {
            "status": "unavailable",
            "reason": f"Weather service request failed: {exc}",
            "date": target_date.isoformat(),
            "lat": lat,
            "lon": lon,
            "weather_code": None,
            "condition": "Forecast unavailable",
            "temp_max_f": None,
            "temp_min_f": None,
            "precip_probability": None,
            "is_outdoor_friendly": True,
        }