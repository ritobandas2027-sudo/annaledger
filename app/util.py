from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .models import Setting

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(IST)


def today_ist() -> date:
    return now_ist().date()


def tomorrow_ist() -> date:
    return today_ist() + timedelta(days=1)


def get_setting(db: Session, key: str) -> str:
    row = db.get(Setting, key)
    if row is None:
        return config.DEFAULT_SETTINGS.get(key, "")
    return row.value


def get_float(db: Session, key: str, default: float = 0.0) -> float:
    try:
        return float(get_setting(db, key))
    except (TypeError, ValueError):
        return default


def set_setting(db: Session, key: str, value) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=str(value)))
    else:
        row.value = str(value)


def all_settings(db: Session) -> dict:
    out = dict(config.DEFAULT_SETTINGS)
    for row in db.scalars(select(Setting)):
        out[row.key] = row.value
    return out


def to_purchase_units(qty: float, unit: str) -> float:
    """Recipe quantities are in g / ml / pieces; purchases are in kg / l / pieces."""
    return qty if unit == "pc" else qty / 1000.0


def inr(x: float) -> str:
    """Format rupees the Indian way: 1,23,456."""
    neg = x < 0
    n = int(round(abs(x)))
    s = str(n)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return ("-₹" if neg else "₹") + s


def daterange(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)
