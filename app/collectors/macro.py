"""Economy-wide numbers that move a kitchen's costs and its guests' spending.

* The kitchen's own basket index, computed from its bills and the mandi (engine/costs.py). Always on.
* Food inflation (CPI, food and beverages, all India, year on year) from MOSPI's eSankhyiki API,
  when MOSPI_EMAIL / MOSPI_PASSWORD are set (free sign-up; a login token lasts 15 minutes).
  MOSPI's field names are not documented in its user manual, so the parser looks for them loosely;
  check the first run on the Sources screen. Without the API, the team types the latest figure in.
* Anything else the team tracks by hand (commercial LPG cylinder price, fuel), typed in monthly.

These are cost-side signals. They feed the Reprice and Stock-up recommendations and the cost
trend on Insights. They are not daily demand features: a monthly number with a year or two of a
kitchen's history would only add noise to a per-day forecast (trend is already in recent sales).
"""
import os
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import config
from ..engine import costs
from ..models import MacroIndicator, SourceRun
from ..util import today_ist
from .base import AdapterError, SourceResult, http_client

MOSPI_BASE = os.getenv("MOSPI_BASE_URL", "https://api.mospi.gov.in")
MOSPI_SERIES = os.getenv("MOSPI_CPI_SERIES", "Current_series_2012")
MOSPI_FOOD_GROUP = os.getenv("MOSPI_FOOD_GROUP_CODE", "1")  # CPI group "Food and beverages"

LABELS = {
    "kitchen_basket": ("Your ingredient basket", "index"),
    "plate_cost": ("Food cost of an average plate", "₹"),
    "cpi_food_yoy": ("Food inflation (CPI, India)", "% a year"),
    "cpi_yoy": ("Retail inflation (CPI, India)", "% a year"),
    "lpg_19kg": ("Commercial LPG, 19 kg cylinder", "₹"),
}


def save(db: Session, month: date, name: str, value: float, source: str):
    row = db.scalars(select(MacroIndicator).where(MacroIndicator.month == month, MacroIndicator.name == name)).first()
    if row is None:
        db.add(MacroIndicator(month=month, name=name, value=value, source=source))
    elif row.source != "manual" or source == "manual":
        row.value, row.source = value, source


def latest(db: Session, name: str):
    return db.scalars(select(MacroIndicator).where(MacroIndicator.name == name).order_by(MacroIndicator.month.desc())).first()


def series(db: Session, name: str, months: int = 12) -> list[MacroIndicator]:
    rows = db.scalars(select(MacroIndicator).where(MacroIndicator.name == name)
                      .order_by(MacroIndicator.month.desc()).limit(months)).all()
    return list(reversed(rows))


def _mospi_records(payload) -> list[dict]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for k in ("data", "Data", "records", "result", "results"):
            if k in payload:
                return _mospi_records(payload[k])
    return []


def parse_mospi(payload) -> list[tuple[date, float]]:
    """(month, food inflation % y/y) for all-India, combined rural+urban rows."""
    months = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
    out = {}
    for r in _mospi_records(payload):
        low = {str(k).lower(): v for k, v in r.items()}
        infl_key = next((k for k in low if "inflation" in k), None)
        year_key = next((k for k in low if k == "year" or k.endswith("year")), None)
        month_key = next((k for k in low if "month" in k), None)
        if not (infl_key and year_key and month_key):
            continue
        state = str(low.get("state", low.get("state_name", "all india"))).lower()
        sector = str(low.get("sector", "combined")).lower()
        if "all" not in state or ("combined" not in sector and sector not in ("3", "")):
            continue
        try:
            y = int(str(low[year_key])[:4])
            mv = str(low[month_key]).strip().lower()
            m = int(mv) if mv.isdigit() else months[mv[:3]]
            v = float(low[infl_key])
        except (ValueError, KeyError, TypeError):
            continue
        if -20 <= v <= 40:
            out[date(y, m, 1)] = v
    return sorted(out.items())


def fetch_mospi() -> list[tuple[date, float]]:
    with http_client() as c:
        r = c.post(f"{MOSPI_BASE}/api/login", json={"email": config.MOSPI_EMAIL, "password": config.MOSPI_PASSWORD})
        r.raise_for_status()
        body = r.json()
        token = next((v for k, v in (body.items() if isinstance(body, dict) else []) if "token" in k.lower()), None)
        if not token and isinstance(body, dict):
            token = next((v for d in body.values() if isinstance(d, dict) for k, v in d.items() if "token" in k.lower()), None)
        if not token:
            raise AdapterError("MOSPI login returned no token")
        y = today_ist().year
        r = c.get(f"{MOSPI_BASE}/api/getCPIIndex", headers={"Authorization": f"Bearer {token}"},
                  params={"Series": MOSPI_SERIES, "Year": f"{y - 1},{y}", "Group_code": MOSPI_FOOD_GROUP, "Format": "JSON"})
        r.raise_for_status()
        rows = parse_mospi(r.json())
    if not rows:
        raise AdapterError("no all-India food inflation rows found in MOSPI's answer")
    return rows


def refresh(db: Session) -> SourceResult:
    today = today_ist()
    notes, n = [], 0
    b = costs.basket(db, today - timedelta(days=1))
    for m, idx, pc in zip(b["months"], b["index"], b["plate_cost"]):
        save(db, m, "kitchen_basket", idx, "own bills + mandi")
        save(db, m, "plate_cost", pc, "own bills + mandi")
        n += 2
    notes.append(f"basket index for {len(b['index'])} months" if b["index"] else "basket: no usage yet")
    status = "ok"
    if config.MOSPI_EMAIL and config.MOSPI_PASSWORD:
        try:
            rows = fetch_mospi()
            for m, v in rows:
                save(db, m, "cpi_food_yoy", v, "mospi")
            n += len(rows)
            notes.append(f"MOSPI food inflation: {len(rows)} months")
        except Exception as exc:  # noqa: BLE001
            status = "fallback"
            notes.append(f"MOSPI failed ({str(exc)[:150]}); type the latest CPI on this screen")
    else:
        notes.append("MOSPI not set up; food inflation is typed in by the team")
    msg = "; ".join(notes)
    db.add(SourceRun(source="macro", adapter="mospi" if config.MOSPI_EMAIL else "own-data", status=status, rows=n, message=msg))
    db.commit()
    return SourceResult("macro", status, "", n, msg)
