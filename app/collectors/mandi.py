"""Mandi prices: data.gov.in API first, then Agmarknet / eNAM page scrapers.

Prices are ₹ per quintal (100 kg), as published. Each row is validated (modal
between min and max, sane range) and checked against the last stored value for
that market and commodity; a jump of more than 60% is held back and raised as
an alert instead of being saved.
"""
import io
import os
from datetime import date, datetime, timedelta, timezone

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import config
from ..models import Alert, Ingredient, MandiPrice
from ..reference import normalise_commodity
from ..util import get_setting, today_ist
from .base import Adapter, AdapterError, http_client, run_source

DATA_GOV_RESOURCE = "9ef84268-d588-465a-a308-a864a43d0070"  # "Current daily price of various commodities from various markets (Mandi)"
DATA_GOV_URL = f"https://api.data.gov.in/resource/{DATA_GOV_RESOURCE}"
# These page URLs change from time to time; override them in .env when they do.
AGMARKNET_URL = os.getenv("AGMARKNET_URL", "https://agmarknet.gov.in/SearchCmmMkt.aspx")
ENAM_URL = os.getenv("ENAM_URL", "https://enam.gov.in/web/dashboard/trade-data")

MAX_JUMP = 0.60


def wanted_commodities(db: Session) -> set[str]:
    rows = db.scalars(select(Ingredient.mandi_commodity).where(Ingredient.mandi_commodity.is_not(None)))
    return {r.lower() for r in rows if r}


def _get(rec: dict, *names):
    lower = {k.lower().replace(" ", "_"): v for k, v in rec.items()}
    for n in names:
        if n in lower and lower[n] not in (None, ""):
            return lower[n]
    return None


def _parse_date(s) -> date | None:
    if isinstance(s, date):
        return s
    s = str(s).strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def normalise_rows(raw_rows: list[dict], markets: list[str], wanted: set[str]) -> list[dict]:
    """Map raw API/scrape rows to our records; drops rows that fail validation."""
    out = []
    mk = [m.lower() for m in markets]
    for rec in raw_rows:
        market = str(_get(rec, "market", "market_name", "apmc") or "").strip()
        if mk and not any(m in market.lower() for m in mk):
            continue
        commodity = normalise_commodity(str(_get(rec, "commodity", "commodity_name") or ""))
        if commodity is None or (wanted and commodity not in wanted):
            continue
        d = _parse_date(_get(rec, "arrival_date", "price_date", "date", "reported_date"))
        try:
            lo = float(_get(rec, "min_price", "min_x0020_price", "minimum_price", "min_price_(rs./quintal)"))
            hi = float(_get(rec, "max_price", "max_x0020_price", "maximum_price", "max_price_(rs./quintal)"))
            modal = float(_get(rec, "modal_price", "modal_x0020_price", "modal_price_(rs./quintal)"))
        except (TypeError, ValueError):
            continue
        if d is None or not (50 <= lo <= modal <= hi <= 200000):
            continue
        out.append(dict(date=d, market=market, commodity=commodity, min_price=lo, max_price=hi, modal_price=modal))
    # one row per (date, market, commodity): average varieties
    df = pd.DataFrame(out)
    if df.empty:
        return []
    df = df.groupby(["date", "market", "commodity"], as_index=False)[["min_price", "max_price", "modal_price"]].mean()
    return df.to_dict("records")


class DataGovIn(Adapter):
    name = "data.gov.in"

    def available(self, db):
        if not config.DATA_GOV_IN_API_KEY:
            return False, "DATA_GOV_IN_API_KEY not set"
        return True, ""

    def fetch(self, db: Session):
        states = [s.strip() for s in get_setting(db, "mandi_states").split(",") if s.strip()]
        markets = [m.strip() for m in get_setting(db, "mandi_markets").split(",") if m.strip()]
        raw = []
        with http_client() as c:
            for state in states:
                params = {
                    "api-key": config.DATA_GOV_IN_API_KEY,
                    "format": "json",
                    "limit": 1000,
                    "filters[state.keyword]": state,
                }
                r = c.get(DATA_GOV_URL, params=params)
                r.raise_for_status()
                payload = r.json()
                recs = payload.get("records") or []
                if not recs:  # older filter syntax
                    params.pop("filters[state.keyword]")
                    params["filters[state]"] = state
                    r = c.get(DATA_GOV_URL, params=params)
                    r.raise_for_status()
                    recs = r.json().get("records") or []
                raw.extend(recs)
        if not raw:
            raise AdapterError("API returned no records for the configured states")
        return normalise_rows(raw, markets, wanted_commodities(db))


class HtmlTableScraper(Adapter):
    """Reads price tables from a public page. Pages change without notice, so this
    is a best-effort backup that must be re-checked when the site is redesigned."""

    def __init__(self, name: str, url: str):
        self.name = name
        self.url = url

    def fetch(self, db: Session):
        markets = [m.strip() for m in get_setting(db, "mandi_markets").split(",") if m.strip()]
        with http_client() as c:
            r = c.get(self.url)
            r.raise_for_status()
        try:
            tables = pd.read_html(io.StringIO(r.text))
        except ValueError as exc:
            raise AdapterError("no price table on the page") from exc
        raw = []
        for t in tables:
            cols = [str(c).lower() for c in t.columns]
            if not any("modal" in c for c in cols):
                continue
            t.columns = [str(c).strip().lower().replace(" ", "_") for c in t.columns]
            raw.extend(t.to_dict("records"))
        if not raw:
            raise AdapterError("no table with a modal price column")
        return normalise_rows(raw, markets, wanted_commodities(db))


def save_prices(db: Session, records, adapter_name: str) -> int:
    n = 0
    for rec in records:
        last = db.scalars(
            select(MandiPrice)
            .where(MandiPrice.market == rec["market"], MandiPrice.commodity == rec["commodity"], MandiPrice.date < rec["date"])
            .order_by(MandiPrice.date.desc())
            .limit(1)
        ).first()
        if last and last.modal_price > 0 and abs(rec["modal_price"] / last.modal_price - 1) > MAX_JUMP:
            db.add(Alert(level="warn", kind="mandi-jump",
                         message=f"{rec['commodity']} at {rec['market']} jumped from ₹{last.modal_price:.0f} to ₹{rec['modal_price']:.0f}/q on {rec['date']}; held back for review"))
            continue
        row = db.scalars(select(MandiPrice).where(
            MandiPrice.date == rec["date"], MandiPrice.market == rec["market"], MandiPrice.commodity == rec["commodity"])).first()
        if row is None:
            row = MandiPrice(date=rec["date"], market=rec["market"], commodity=rec["commodity"], source=adapter_name,
                             min_price=0, max_price=0, modal_price=0)
            db.add(row)
        row.min_price, row.max_price, row.modal_price = rec["min_price"], rec["max_price"], rec["modal_price"]
        row.source, row.fetched_at = adapter_name, datetime.now(timezone.utc).replace(tzinfo=None)
        n += 1
    db.commit()
    if n == 0:
        raise AdapterError("every record was held back by validation")
    return n


def last_known_fallback(db: Session):
    latest = db.scalar(select(func.max(MandiPrice.date)))
    if latest is None:
        return 0, "no stored prices; buy list uses last paid prices"
    age = (today_ist() - latest).days
    stale_days = int(get_setting(db, "price_stale_days") or 3)
    state = "stale" if age > stale_days else "still fresh"
    return 0, f"using last known prices from {latest} ({age} days old, {state})"


def refresh(db: Session):
    adapters = [DataGovIn(), HtmlTableScraper("agmarknet-scrape", AGMARKNET_URL), HtmlTableScraper("enam-scrape", ENAM_URL)]
    return run_source(db, "mandi", adapters, save_prices, last_known_fallback)


def latest_price(db: Session, commodity: str, on: date | None = None):
    """Mean modal price across configured markets on the latest date with data. Returns (₹/kg, date) or (None, None)."""
    q = select(func.max(MandiPrice.date)).where(MandiPrice.commodity == commodity)
    if on:
        q = q.where(MandiPrice.date <= on)
    d = db.scalar(q)
    if d is None:
        return None, None
    avg = db.scalar(select(func.avg(MandiPrice.modal_price)).where(MandiPrice.commodity == commodity, MandiPrice.date == d))
    return (avg / 100.0 if avg else None), d


def price_change(db: Session, commodity: str, days: int = 28):
    """Latest modal (3-day mean) vs the mean of the previous `days` days. Returns ratio - 1, or None."""
    d = db.scalar(select(func.max(MandiPrice.date)).where(MandiPrice.commodity == commodity))
    if d is None:
        return None
    recent = db.scalar(select(func.avg(MandiPrice.modal_price)).where(
        MandiPrice.commodity == commodity, MandiPrice.date > d - timedelta(days=3)))
    base = db.scalar(select(func.avg(MandiPrice.modal_price)).where(
        MandiPrice.commodity == commodity, MandiPrice.date <= d - timedelta(days=3), MandiPrice.date > d - timedelta(days=3 + days)))
    if not recent or not base:
        return None
    return recent / base - 1
