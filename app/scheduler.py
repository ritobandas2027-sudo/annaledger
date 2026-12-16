"""A small in-process scheduler (one background thread).

    weather     every 6 hours
    mandi       daily from 20:00 IST, retried hourly until midnight if it fails
    holidays    on the 1st of each month, and whenever the calendar runs short
    events      daily (calendar feeds, dry days)
    macro       daily (the kitchen's basket index; CPI when MOSPI is set up)
    bin pull    every 15 minutes, when BIN_VENDOR_URL is set
    nightly run at `nightly_run_time` (default 22:00 IST): forecast, plan, buy list
    WhatsApp    at `whatsapp_send_time` (default 22:30 IST)

For a production deployment, run `python -m app.pipeline` from cron instead and
set SCHEDULER_ENABLED=0.
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from . import bins, collectors, config, whatsapp
from .db import session_scope
from .models import CalendarDay, Plan, SourceRun
from .pipeline import nightly_run
from .util import get_setting, now_ist

log = logging.getLogger("annaledger.scheduler")
_thread = None
_stop = threading.Event()


def _last(db, source: str, ok_only=True):
    q = select(func.max(SourceRun.ran_at)).where(SourceRun.source == source)
    if ok_only:
        q = q.where(SourceRun.status == "ok")
    return db.scalar(q)


def _hhmm(s: str):
    h, m = s.split(":")
    return int(h), int(m)


def tick():
    now = now_ist()
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_scope() as db:
        last = _last(db, "weather", ok_only=False)
        if last is None or now_utc - last > timedelta(hours=6):
            collectors.refresh(db, "weather")

        if now.hour >= 20:
            ok = _last(db, "mandi")
            tried = _last(db, "mandi", ok_only=False)
            today_start_utc = (now.replace(hour=0, minute=0, second=0, microsecond=0)).astimezone(timezone.utc).replace(tzinfo=None)
            if (ok is None or ok < today_start_utc) and (tried is None or now_utc - tried > timedelta(hours=1)):
                collectors.refresh(db, "mandi")

        last_h = _last(db, "holidays", ok_only=False)
        horizon = db.scalar(select(func.max(CalendarDay.date)))
        if last_h is None or (now.day == 1 and now_utc - last_h > timedelta(days=1)) or horizon is None or (horizon - now.date()).days < 30:
            collectors.refresh(db, "holidays")

        for name, every in (("events", timedelta(hours=24)), ("macro", timedelta(hours=24))):
            last_x = _last(db, name, ok_only=False)
            if last_x is None or now_utc - last_x > every:
                collectors.refresh(db, name)

        if config.BIN_VENDOR_URL:
            last_b = _last(db, "bin", ok_only=False)
            if last_b is None or now_utc - last_b > timedelta(minutes=15):
                bins.pull(db)

        h, m = _hhmm(get_setting(db, "nightly_run_time") or "22:00")
        target = now.date() + timedelta(days=1)
        plan = db.scalars(select(Plan).where(Plan.target_date == target)).first()
        if (now.hour, now.minute) >= (h, m) and (plan is None or plan.created_at.date() < now_utc.date()):
            log.info("nightly run for %s", target)
            nightly_run(db, refresh_sources=False, send=False)
            plan = db.scalars(select(Plan).where(Plan.target_date == target)).first()

        h, m = _hhmm(get_setting(db, "whatsapp_send_time") or "22:30")
        if plan is not None and (now.hour, now.minute) >= (h, m):
            from .models import Outbox

            sent = db.scalar(select(func.count()).select_from(Outbox).where(Outbox.plan_id == plan.id, Outbox.direction == "out"))
            if not sent:
                whatsapp.send(db, whatsapp.render_plan_message(db, plan), plan)


def _loop():
    while not _stop.is_set():
        try:
            tick()
        except Exception:  # noqa: BLE001 - keep the scheduler alive
            log.exception("scheduler tick failed")
        _stop.wait(60)


def start():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="annaledger-scheduler", daemon=True)
    _thread.start()


def stop():
    _stop.set()
