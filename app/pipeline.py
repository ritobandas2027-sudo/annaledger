"""The nightly run: refresh public data, forecast, plan, buy list, message.

Run by the scheduler at the configured time (default 22:00 IST), from the
Today screen, or from the command line:

    python -m app.pipeline            # full nightly run
    python -m app.pipeline --no-refresh --no-send
"""
import argparse
from datetime import date, timedelta

from sqlalchemy.orm import Session

from . import collectors, whatsapp
from .collectors.holidays import ensure_calendar
from .db import init_db, session_scope
from .engine import accuracy, forecast
from .engine import plan as plan_engine
from .models import Alert
from .util import today_ist


def nightly_run(db: Session, run_date: date | None = None, refresh_sources: bool = True, send: bool = True) -> dict:
    run_date = run_date or today_ist()
    target = run_date + timedelta(days=1)
    sources = {}
    if refresh_sources:
        for name, res in collectors.refresh_all(db).items():
            sources[name] = res.status
    ensure_calendar(db, run_date - timedelta(days=200), run_date + timedelta(days=14))
    fcs = forecast.run_forecast(db, run_date, days=7)
    plan = plan_engine.build_plan(db, target, run_date)
    # flag dishes the forecast missed badly yesterday
    summ = accuracy.day_summary(db, run_date)
    for r in summ["rows"]:
        if r["actual"] >= 20 and abs(r["err"]) > 0.25:
            db.add(Alert(level="warn", kind="forecast-miss",
                         message=f"{r['dish']} on {run_date:%d %b}: forecast {r['forecast']:.0f}, sold {r['actual']:.0f} ({r['err']:+.0%})"))
    db.commit()
    msg = None
    if send:
        msg = whatsapp.send(db, whatsapp.render_plan_message(db, plan), plan)
    return dict(run_date=str(run_date), target_date=str(target), forecasts=len(fcs), plan_lines=len(plan.lines),
                buy_lines=len([b for b in plan.buy_lines if b.to_buy > 0]), sources=sources,
                message_status=msg.status if msg else None)


def backfill_forecasts(db: Session, days: int = 28) -> int:
    return forecast.backfill(db, today_ist() - timedelta(days=1), days)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-refresh", action="store_true")
    ap.add_argument("--no-send", action="store_true")
    args = ap.parse_args()
    init_db()
    with session_scope() as db:
        print(nightly_run(db, refresh_sources=not args.no_refresh, send=not args.no_send))


if __name__ == "__main__":
    main()
