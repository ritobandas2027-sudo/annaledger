"""Smart-bin events in, from either direction.

Push (the default): the bin, or the bin maker's cloud, posts to
    POST /api/bin/events          one event
    POST /api/bin/events/batch    up to 500 events (catching up after the kitchen's wifi was down)
    POST /api/bin/heartbeat       "still alive", every few minutes, with battery and firmware
With BIN_API_TOKEN set, every call needs "Authorization: Bearer <token>" (or "X-Api-Key: <token>").

Pull: when the events sit in the bin maker's cloud, set BIN_VENDOR_URL and BIN_VENDOR_TOKEN and the
scheduler fetches GET BIN_VENDOR_URL?since=<last ISO time> every 15 minutes. The answer may be a list
of events or {"events": [...], "next_since": "..."}, in the same shape as the push API.

Either way each event goes through `ingest_event`: checked, timestamp moved to India time, dish name
matched to the menu, and dropped if its event_id was seen before, so retries never double the waste.
"""
import difflib
import secrets
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import config
from .models import WASTE_SOURCES, BinDevice, BinEvent, Dish, SourceRun, now
from .util import IST, get_setting, set_setting

MAX_THROW_G = 50_000  # one throw over 50 kg is a sensor fault, not waste


class BinEventIn(BaseModel):
    bin_id: str = Field(max_length=40)
    timestamp: datetime
    weight_before_g: float
    weight_after_g: float
    event_id: str | None = Field(default=None, max_length=80)
    media: list[str] = []
    firmware_version: str = ""
    source: str = "plate"
    dish_guess: str | None = None
    confidence: float | None = None


class HeartbeatIn(BaseModel):
    bin_id: str = Field(max_length=40)
    battery_pct: float | None = None
    firmware_version: str = ""
    location: str = ""


def check_token(authorization: str | None, x_api_key: str | None) -> bool:
    """True when no token is configured, or the caller sent the right one."""
    want = config.BIN_API_TOKEN
    if not want:
        return True
    got = x_api_key or ""
    if authorization and authorization.lower().startswith("bearer "):
        got = authorization[7:].strip()
    return bool(got) and secrets.compare_digest(got, want)


def to_ist_naive(ts: datetime) -> datetime:
    """Bins send UTC ("...Z") or local time with an offset; the ledger keeps naive India time."""
    if ts.tzinfo is not None:
        ts = ts.astimezone(IST)
    return ts.replace(tzinfo=None)


def match_dish(db: Session, guess: str | None) -> Dish | None:
    if not guess:
        return None
    names = {d.name.lower(): d for d in db.scalars(select(Dish))}
    g = guess.strip().lower()
    if g in names:
        return names[g]
    m = difflib.get_close_matches(g, list(names), n=1, cutoff=0.8)
    return names[m[0]] if m else None


def touch_device(db: Session, bin_id: str, event_at: datetime | None = None, firmware: str = "", battery=None, location=""):
    dev = db.get(BinDevice, bin_id)
    if dev is None:
        dev = BinDevice(bin_id=bin_id)
        db.add(dev)
    dev.last_seen = now()
    if event_at is not None and (dev.last_event_at is None or event_at > dev.last_event_at):
        dev.last_event_at = event_at
    if firmware:
        dev.firmware_version = firmware
    if battery is not None:
        dev.battery_pct = battery
    if location:
        dev.location = location
    return dev


def ingest_event(db: Session, ev: BinEventIn, via: str = "push") -> dict:
    """Returns {"status": "saved" | "duplicate" | "rejected", ...}. Does not commit."""
    if ev.source not in WASTE_SOURCES:
        return dict(status="rejected", reason=f"source must be one of {WASTE_SOURCES}")
    grams = ev.weight_after_g - ev.weight_before_g
    if grams < -50:
        touch_device(db, ev.bin_id, firmware=ev.firmware_version)
        return dict(status="rejected", reason="weight_after_g is lower than weight_before_g (bin emptied?)")
    if grams > MAX_THROW_G:
        return dict(status="rejected", reason=f"{grams / 1000:.0f} kg in one throw looks like a sensor fault")
    if ev.confidence is not None and not 0 <= ev.confidence <= 1:
        return dict(status="rejected", reason="confidence must be between 0 and 1")
    ts = to_ist_naive(ev.timestamp)
    if ts > datetime.now(IST).replace(tzinfo=None) + timedelta(hours=2):
        return dict(status="rejected", reason="timestamp is in the future (check the bin's clock)")
    if ev.event_id:
        prior = db.scalars(select(BinEvent).where(BinEvent.event_id == ev.event_id)).first()
        if prior is not None:
            return dict(status="duplicate", id=prior.id)
    dish = match_dish(db, ev.dish_guess)
    row = BinEvent(event_id=ev.event_id, received_via=via, bin_id=ev.bin_id, ts=ts, weight_before_g=ev.weight_before_g,
                   weight_after_g=ev.weight_after_g, source=ev.source, dish_id=dish.id if dish else None,
                   dish_guess=ev.dish_guess, confidence=ev.confidence, media=ev.media[:10],
                   firmware_version=ev.firmware_version)
    db.add(row)
    touch_device(db, ev.bin_id, ts, ev.firmware_version)
    db.flush()
    return dict(status="saved", id=row.id, grams=row.grams, dish=dish.name if dish else None)


def device_status(db: Session) -> list[dict]:
    """Each bin with how long since it was last heard from."""
    out = []
    t = now()
    for d in db.scalars(select(BinDevice).order_by(BinDevice.bin_id)):
        mins = (t - d.last_seen).total_seconds() / 60 if d.last_seen else None
        out.append(dict(bin_id=d.bin_id, last_seen=d.last_seen, minutes_ago=mins, last_event_at=d.last_event_at,
                        battery_pct=d.battery_pct, firmware=d.firmware_version, location=d.location,
                        online=mins is not None and mins <= 30))
    # bins that only ever pushed events before devices were tracked
    known = {r["bin_id"] for r in out}
    for bin_id, last in db.execute(select(BinEvent.bin_id, func.max(BinEvent.ts)).group_by(BinEvent.bin_id)).all():
        if bin_id not in known:
            out.append(dict(bin_id=bin_id, last_seen=None, minutes_ago=None, last_event_at=last, battery_pct=None,
                            firmware="", location="", online=False))
    return out


# ------------------------------------------------------------------ pull connector
def pull(db: Session) -> dict:
    """Fetch new events from the bin maker's cloud. Safe to run often: duplicates are dropped."""
    from .collectors.base import http_client

    if not config.BIN_VENDOR_URL:
        return dict(status="off", saved=0)
    since = get_setting(db, "bin_pull_cursor") or (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    saved = dup = bad = 0
    try:
        with http_client() as c:
            headers = {"Authorization": f"Bearer {config.BIN_VENDOR_TOKEN}"} if config.BIN_VENDOR_TOKEN else {}
            r = c.get(config.BIN_VENDOR_URL, params={"since": since}, headers=headers)
            r.raise_for_status()
            body = r.json()
        items = body if isinstance(body, list) else (body.get("events") or [])
        latest = since
        for raw in items[:5000]:
            try:
                ev = BinEventIn(**raw)
            except Exception:  # noqa: BLE001 - one malformed event must not block the rest
                bad += 1
                continue
            res = ingest_event(db, ev, via="pull")
            saved += res["status"] == "saved"
            dup += res["status"] == "duplicate"
            bad += res["status"] == "rejected"
            latest = max(latest, ev.timestamp.astimezone(timezone.utc).isoformat() if ev.timestamp.tzinfo else ev.timestamp.isoformat())
        nxt = body.get("next_since") if isinstance(body, dict) else None
        set_setting(db, "bin_pull_cursor", nxt or latest)
        msg = f"{saved} new, {dup} already had, {bad} rejected"
        db.add(SourceRun(source="bin", adapter="pull", status="ok", rows=saved, message=msg))
        db.commit()
        return dict(status="ok", saved=saved, duplicates=dup, rejected=bad)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        db.add(SourceRun(source="bin", adapter="pull", status="failed", rows=0, message=str(exc)[:300]))
        db.commit()
        return dict(status="failed", saved=0, error=str(exc)[:300])
