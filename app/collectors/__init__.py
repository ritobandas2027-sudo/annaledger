from sqlalchemy.orm import Session

from . import events, holidays, macro, mandi, weather

SOURCES = {
    "mandi": mandi.refresh,
    "weather": weather.refresh,
    "holidays": holidays.refresh,
    "events": events.refresh,
    "macro": macro.refresh,
}


def refresh(db: Session, name: str):
    return SOURCES[name](db)


def refresh_all(db: Session):
    return {name: fn(db) for name, fn in SOURCES.items()}
