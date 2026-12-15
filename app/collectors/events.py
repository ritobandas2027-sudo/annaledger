"""Local events: what the festival calendar misses.

Cricket matches, concerts, exams, elections and dry days, bandhs, pollution curbs, the kitchen's
own offers. They come from:

* calendar feeds (.ics links on the Sources screen, e.g. a public Google Calendar of India's
  cricket fixtures, the city's events, the client office's town halls), refreshed daily
* fixed dry days (Republic Day, Independence Day, Gandhi Jayanti) for restaurants and hotels
* the team, typed in on the Sources screen

Each event has a kind. The forecast learns what each kind does to this kitchen's sales from past
days of that kind (see engine/events.py); until it has seen a few, it uses the default in
models.EVENT_KINDS or the team's own guess.
"""
import re
from datetime import date, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import EVENT_KINDS, LocalEvent, SourceRun
from ..reference import FIXED_DRY_DAYS, event_kind_for
from ..util import get_setting, today_ist
from .base import http_client

FEED_HORIZON_DAYS = 90


def parse_ics(text: str) -> list[tuple[date, str]]:
    """(date, title) for each VEVENT. Handles folded lines, all-day and timed events (in IST if given
    in UTC). Multi-day events are listed once per day."""
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    unfolded = re.sub(r"\r?\n[ \t]", "", text)
    out = []
    for block in unfolded.split("BEGIN:VEVENT")[1:]:
        body = block.split("END:VEVENT")[0]
        fields = {}
        for line in body.splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            fields.setdefault(k.split(";")[0].upper(), (k, v.strip()))
        if "DTSTART" not in fields or "SUMMARY" not in fields:
            continue

        def when(key):
            if key not in fields:
                return None
            k, v = fields[key]
            v = v.strip()
            if len(v) == 8:
                return datetime.strptime(v, "%Y%m%d").date(), True
            dt = datetime.strptime(v[:15], "%Y%m%dT%H%M%S")
            if v.endswith("Z"):
                from datetime import timezone

                dt = dt.replace(tzinfo=timezone.utc).astimezone(ist)
            return dt.date(), False

        start = when("DTSTART")
        end = when("DTEND")
        title = fields["SUMMARY"][1].replace("\\,", ",").replace("\\;", ";").strip()
        if not start or not title:
            continue
        d0, all_day = start
        d1 = end[0] if end else d0
        if all_day and end:
            d1 = d1 - timedelta(days=1)  # DTEND of an all-day event is exclusive
        d1 = max(d0, min(d1, d0 + timedelta(days=14)))
        d = d0
        while d <= d1:
            out.append((d, title[:160]))
            d += timedelta(days=1)
    return out


def _upsert(db: Session, d: date, name: str, kind: str, source: str, impact=None) -> bool:
    row = db.scalars(select(LocalEvent).where(LocalEvent.date == d, LocalEvent.name == name)).first()
    if row is not None:
        if row.source == "manual":
            return False  # the team's own entry wins
        row.kind, row.source = kind, source
        return False
    db.add(LocalEvent(date=d, name=name, kind=kind, impact_pct=impact, source=source))
    return True


def ensure_fixed_events(db: Session, start: date, end: date) -> int:
    """Fixed dry days, for kitchens that serve alcohol (restaurants, hotels)."""
    if (get_setting(db, "kitchen_type") or "office_cafe") not in ("restaurant", "hotel"):
        return 0
    n = 0
    for y in range(start.year, end.year + 1):
        for m, dd, name in FIXED_DRY_DAYS:
            d = date(y, m, dd)
            if start <= d <= end:
                n += _upsert(db, d, name, "dry_day", "builtin")
    db.commit()
    return n


def refresh(db: Session):
    """Fetch every calendar feed; a failing feed is reported, the rest still load."""
    from .base import SourceResult

    today = today_ist()
    feeds = [u.strip() for u in (get_setting(db, "event_feeds") or "").splitlines() if u.strip().startswith("http")]
    n_fixed = ensure_fixed_events(db, today - timedelta(days=400), today + timedelta(days=FEED_HORIZON_DAYS))
    notes, rows, failed = [], 0, 0
    for url in feeds:
        try:
            with http_client() as c:
                r = c.get(url)
                r.raise_for_status()
            evs = [(d, t) for d, t in parse_ics(r.text) if today - timedelta(days=400) <= d <= today + timedelta(days=FEED_HORIZON_DAYS)]
            # a feed is the truth for its own future: drop its old future rows, then add what it has now
            db.execute(delete(LocalEvent).where(LocalEvent.source == "feed", LocalEvent.date > today,
                                                LocalEvent.name.not_in([t for _, t in evs] or [""])))
            for d, title in evs:
                rows += _upsert(db, d, title, event_kind_for(title), "feed")
            notes.append(f"{url[:60]}: {len(evs)} events")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            notes.append(f"{url[:60]}: failed ({str(exc)[:120]})")
            db.rollback()
    status = "failed" if feeds and failed == len(feeds) else "ok"
    msg = "; ".join(notes) or "no calendar feeds set; using the team's entries" + (
        f" and {n_fixed} fixed dry days" if n_fixed else "")
    db.add(SourceRun(source="events", adapter="ics" if feeds else "manual", status=status, rows=rows + n_fixed, message=msg))
    db.commit()
    return SourceResult("events", status, "ics" if feeds else "manual", rows + n_fixed, msg)


def kind_label(kind: str) -> str:
    return EVENT_KINDS.get(kind, EVENT_KINDS["other"])[0]
