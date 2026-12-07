from sqlalchemy.orm import Session

from . import holidays, mandi, weather

SOURCES = {
    "mandi": mandi.refresh,
    "weather": weather.refresh,
    "holidays": holidays.refresh,
}


def refresh(db: Session, name: str):
    return SOURCES[name](db)


def refresh_all(db: Session):
    return {name: fn(db) for name, fn in SOURCES.items()}
