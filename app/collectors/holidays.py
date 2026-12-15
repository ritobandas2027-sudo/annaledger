"""Holidays and the office calendar.

Calendarific (national + state holidays) when a key is set, else the built-in
table. Office rules (closed Sundays, light Saturdays and Fridays) come from the
calendar profile below; rows the team or client entered by hand are never
overwritten.
"""
from datetime import date, timedelta

from sqlalchemy.orm import Session

from .. import config
from ..models import CalendarDay
from ..reference import fasting_for, holiday_table
from ..util import get_setting, today_ist
from .base import Adapter, AdapterError, http_client, run_source

CALENDARIFIC_URL = "https://calendarific.com/api/v2/holidays"

# Typical corporate-campus attendance by weekday (Mon=0). Sunday closed.
WEEKDAY_HEADCOUNT = {0: 100, 1: 100, 2: 100, 3: 95, 4: 85, 5: 35, 6: 0}
PROTECTED_SOURCES = {"manual", "client"}

# Holidays that close most offices (Calendarific types national/gazetted ones)
CLOSING_WORDS = ("republic", "independence", "gandhi", "diwali", "holi", "dussehra", "christmas",
                 "eid", "id-ul", "id ul", "janmashtami", "guru nanak", "good friday", "govardhan")


class Calendarific(Adapter):
    name = "calendarific"

    def available(self, db):
        if not config.CALENDARIFIC_API_KEY:
            return False, "CALENDARIFIC_API_KEY not set"
        return True, ""

    def fetch(self, db: Session):
        today = today_ist()
        years = sorted({today.year, (today + timedelta(days=60)).year})
        loc = get_setting(db, "calendarific_location")
        out = []
        with http_client() as c:
            for y in years:
                params = {"api_key": config.CALENDARIFIC_API_KEY, "country": "IN", "year": y}
                if loc:
                    params["location"] = loc
                r = c.get(CALENDARIFIC_URL, params=params)
                r.raise_for_status()
                hols = (r.json().get("response") or {}).get("holidays") or []
                for h in hols:
                    iso = ((h.get("date") or {}).get("iso") or "")[:10]
                    if not iso:
                        continue
                    types = " ".join(h.get("type") or []).lower()
                    name = h.get("name", "")
                    closes = "national" in types or "gazetted" in types or any(w in name.lower() for w in CLOSING_WORDS)
                    if "observance" in types and not closes:
                        continue
                    out.append((date.fromisoformat(iso), name, closes))
        if not out:
            raise AdapterError("no holidays returned")
        return out


def kitchen_type(db: Session) -> str:
    return get_setting(db, "kitchen_type") or "office_cafe"


def closed_weekdays(db: Session) -> set[int]:
    raw = get_setting(db, "closed_weekdays") or ""
    return {int(x) for x in raw.replace(" ", "").split(",") if x.isdigit() and int(x) < 7}


def default_day(db: Session, d: date) -> tuple[bool, float]:
    """(open, headcount %) for a day with no holiday, by kitchen type."""
    if kitchen_type(db) == "office_cafe":
        hc = WEEKDAY_HEADCOUNT[d.weekday()]
        return hc > 0, float(hc)
    # restaurants, hotels and cloud kitchens are open every day unless they close on a weekday;
    # "headcount" stays 100 and the forecast learns the weekday pattern from sales.
    is_open = d.weekday() not in closed_weekdays(db)
    return is_open, 100.0 if is_open else 0.0


def build_calendar(db: Session, holidays, start: date, end: date, source: str) -> int:
    hmap = {}
    for d, name, closes in holidays:
        if d in hmap:
            prev = hmap[d]
            hmap[d] = (prev[0] + " / " + name, prev[1] or closes)
        else:
            hmap[d] = (name, closes)
    office = kitchen_type(db) == "office_cafe"
    n = 0
    d = start
    while d <= end:
        row = db.get(CalendarDay, d)
        if row is not None and row.source in PROTECTED_SOURCES:
            d += timedelta(days=1)
            continue
        if row is None:
            row = CalendarDay(date=d)
            db.add(row)
        _open, hc = default_day(db, d)
        name, closes = hmap.get(d, ("", False))
        row.is_holiday = bool(name)
        row.holiday_name = name
        fast = fasting_for(d)
        row.is_fasting, row.fasting_name = bool(fast), fast
        # An office holiday closes an office cafe; a restaurant stays open and the forecast
        # learns what the festival does to its sales.
        if office and closes:
            hc = 0
        elif office and name:
            hc = min(hc, 70)
        row.headcount_pct = hc
        row.office_open = hc > 0
        row.source = source
        n += 1
        d += timedelta(days=1)
    db.commit()
    return n


def _range(db):
    today = today_ist()
    return today - timedelta(days=200), today + timedelta(days=60)


def save_holidays(db: Session, records, adapter_name: str) -> int:
    start, end = _range(db)
    return build_calendar(db, records, start, end, adapter_name)


def builtin_fallback(db: Session):
    start, end = _range(db)
    n = build_calendar(db, holiday_table(), start, end, "builtin")
    return n, f"built {n} calendar days from the built-in holiday table (approximate festival dates)"


def refresh(db: Session):
    return run_source(db, "holidays", [Calendarific()], save_holidays, builtin_fallback)


def ensure_calendar(db: Session, start: date, end: date):
    """Make sure every day in the range has a calendar row (built-in rules)."""
    missing = [d for d in (start + timedelta(days=i) for i in range((end - start).days + 1)) if db.get(CalendarDay, d) is None]
    if missing:
        build_calendar(db, holiday_table(), min(missing), max(missing), "builtin")
