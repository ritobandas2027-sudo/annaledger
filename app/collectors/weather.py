"""Weather and air quality: Open-Meteo (free, no key) with seasonal-normal fallbacks.

Air quality matters in Delhi NCR: on smog days (US AQI above about 300) offices send people home,
schools close under GRAP curbs, and fewer people eat out. The daily max US AQI goes to the forecast
as a feature next to temperature and rain."""
import logging

from datetime import date, timedelta

from sqlalchemy.orm import Session

from ..models import Weather
from ..reference import SEASONAL_AQI, SEASONAL_WEATHER
from ..util import get_setting, today_ist
from .base import Adapter, AdapterError, http_client, run_source

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
log = logging.getLogger("annaledger.collectors")


class OpenMeteo(Adapter):
    name = "open-meteo"

    def fetch(self, db: Session):
        params = {
            "latitude": get_setting(db, "latitude"),
            "longitude": get_setting(db, "longitude"),
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
            "timezone": "Asia/Kolkata",
            "past_days": 14,
            "forecast_days": 8,
        }
        with http_client() as c:
            r = c.get(OPEN_METEO_URL, params=params)
            r.raise_for_status()
            out = parse_open_meteo(r.json())
            try:  # air quality is a bonus: its failure never drops the weather
                a = c.get(AIR_QUALITY_URL, params={"latitude": params["latitude"], "longitude": params["longitude"],
                                                   "hourly": "us_aqi", "timezone": "Asia/Kolkata", "past_days": 14,
                                                   "forecast_days": 7})
                a.raise_for_status()
                aqi = parse_air_quality(a.json())
                for rec in out:
                    rec["aqi"] = aqi.get(rec["date"])
            except Exception as exc:  # noqa: BLE001
                log.warning("air quality fetch failed: %s", exc)
            return out


def parse_air_quality(payload: dict) -> dict:
    """Hourly US AQI -> daily max per date (local time)."""
    hourly = payload.get("hourly") or {}
    out: dict = {}
    for t, v in zip(hourly.get("time") or [], hourly.get("us_aqi") or []):
        if v is None or not (0 <= v <= 1000):
            continue
        d = date.fromisoformat(t[:10])
        out[d] = max(out.get(d, 0.0), float(v))
    return out


def parse_open_meteo(payload: dict):
    daily = payload.get("daily") or {}
    days = daily.get("time") or []
    if not days:
        raise AdapterError("response has no daily data")
    today = today_ist()
    out = []
    for i, d in enumerate(days):
        tmax = daily["temperature_2m_max"][i]
        tmin = daily["temperature_2m_min"][i]
        rain = daily["precipitation_sum"][i] or 0.0
        if tmax is None or tmin is None:
            continue
        if not (-10 <= tmin <= tmax <= 55) or not (0 <= rain <= 500):
            continue  # fails sanity check
        dd = date.fromisoformat(d)
        out.append(dict(date=dd, tmax=tmax, tmin=tmin, rain_mm=rain, is_forecast=dd > today))
    return out


def save_weather(db: Session, records, adapter_name: str) -> int:
    for rec in records:
        row = db.get(Weather, rec["date"])
        if row is None:
            row = Weather(date=rec["date"])
            db.add(row)
        row.tmax, row.tmin, row.rain_mm = rec["tmax"], rec["tmin"], rec["rain_mm"]
        if rec.get("aqi") is not None:
            row.aqi = rec["aqi"]
        row.is_forecast, row.source = rec["is_forecast"], adapter_name
    db.commit()
    return len(records)


def seasonal_fallback(db: Session):
    """Fill the next 8 days with that month's normals, only where no real value exists."""
    today = today_ist()
    n = 0
    for i in range(0, 8):
        d = today + timedelta(days=i)
        if db.get(Weather, d) is not None:
            continue
        tmax, tmin, p_rain, mm = SEASONAL_WEATHER[d.month]
        db.add(Weather(date=d, tmax=tmax, tmin=tmin, rain_mm=round(p_rain * mm, 1), aqi=SEASONAL_AQI[d.month],
                       source="seasonal-normal", is_forecast=True))
        n += 1
    db.commit()
    return n, f"filled {n} days with seasonal normals"


def refresh(db: Session):
    return run_source(db, "weather", [OpenMeteo()], save_weather, seasonal_fallback)
