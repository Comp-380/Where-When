import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from backend.weather_service import (
    describe_weather_code,
    get_weather_for_date,
    is_outdoor_friendly,
)


def test_describe_weather_code():
    assert describe_weather_code(0) == "Clear sky"
    assert describe_weather_code(63) == "Moderate rain"
    assert describe_weather_code(95) == "Thunderstorm"
    assert describe_weather_code(None) == "Unknown"


def test_is_outdoor_friendly():
    assert is_outdoor_friendly(0, 10, 75.0) is True
    assert is_outdoor_friendly(61, 80, 68.0) is False  # Rain
    assert is_outdoor_friendly(1, 60, 72.0) is False   # High rain chance
    assert is_outdoor_friendly(0, 5, 102.0) is False   # Extreme heat


def test_get_weather_for_date_sunny():
    target = date.today() + timedelta(days=2)
    mock_payload = {
        "daily": {
            "time": [target.isoformat()],
            "weather_code": [1],
            "temperature_2m_max": [76.5],
            "temperature_2m_min": [58.2],
            "precipitation_probability_max": [10],
        }
    }

    mock_response = MagicMock()
    mock_response.json.return_value = mock_payload
    mock_response.raise_for_status.return_value = None

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_response
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    with patch("backend.weather_service.httpx.AsyncClient", return_value=mock_client):
        result = asyncio.run(
            get_weather_for_date(lat=34.2381, lon=-118.5277, target_date=target)
        )

    assert result["status"] == "ok"
    assert result["condition"] == "Mainly clear"
    assert result["temp_max_f"] == 76.5
    assert result["precip_probability"] == 10
    assert result["is_outdoor_friendly"] is True


def test_get_weather_for_date_out_of_range():
    far_future = date.today() + timedelta(days=30)
    result = asyncio.run(
        get_weather_for_date(lat=34.2381, lon=-118.5277, target_date=far_future)
    )

    assert result["status"] == "unavailable"
    assert result["weather_code"] is None