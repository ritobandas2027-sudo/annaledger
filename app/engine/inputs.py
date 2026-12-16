"""Data health: every input the forecast and plan depend on, where it comes from, and how fresh it is.

The deck lists ten inputs. Each one is checked here against the database, with what it feeds and
what to do when it is missing, so a gap shows up on a screen instead of as a quietly worse plan.
"""
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import bins, config
from ..models import (
    BinEvent, CalendarDay, Dish, Ingredient, LocalEvent, MacroIndicator, MandiPrice, Production, Purchase, RecipeLine, Sale,
    StockCount, Weather,
)
from ..util import get_setting


def _days_with(db: Session, col, start: date, end: date) -> int:
    return db.scalar(select(func.count(func.distinct(col))).where(col >= start, col <= end)) or 0


def _open_days(db: Session, start: date, end: date) -> int:
    n = db.scalar(select(func.count()).select_from(CalendarDay).where(
        CalendarDay.date >= start, CalendarDay.date <= end, CalendarDay.office_open.is_(True)))
    return n or (end - start).days + 1


def _age(today: date, last) -> int | None:
    if last is None:
        return None
    if isinstance(last, datetime):
        last = last.date()
    return (today - last).days


def _status(age: int | None, ok_days: int, stale_days: int) -> str:
    if age is None:
        return "missing"
    if age <= ok_days:
        return "ok"
    return "stale" if age <= stale_days else "old"


def check(db: Session, today: date) -> list[dict]:
    y = today - timedelta(days=1)
    w0 = today - timedelta(days=28)
    open28 = _open_days(db, w0, y)
    out = []

    def add(key, n, name, via, feeds, status, fresh, detail, action=None, deck=True):
        out.append(dict(key=key, n=n, name=name, via=via, feeds=feeds, status=status, fresh=fresh, detail=detail,
                        action=action, deck=deck))

    # 1-2 smart bin: what was thrown (camera) and how much (scale)
    last_ev = db.scalar(select(func.max(BinEvent.ts)).where(BinEvent.bin_id != "manual"))
    devices = bins.device_status(db)
    online = sum(1 for d in devices if d["online"])
    ev14 = db.scalar(select(func.count()).select_from(BinEvent).where(
        BinEvent.ts >= datetime.combine(today - timedelta(days=14), datetime.min.time()), BinEvent.source != "washing")) or 0
    labelled = db.scalar(select(func.count()).select_from(BinEvent).where(
        BinEvent.ts >= datetime.combine(today - timedelta(days=14), datetime.min.time()), BinEvent.source != "washing",
        BinEvent.dish_id.is_not(None))) or 0
    age = _age(today, last_ev)
    st = _status(age, 1, 3)
    via = "Smart bin → POST /api/bin/events" + (" (token required)" if config.BIN_API_TOKEN else " (no token set)") + (
        "; pulled from the bin maker every 15 min" if config.BIN_VENDOR_URL else "")
    add("bin_what", 1, "What was thrown", via, "Waste report, portion-size advice, leftovers when nothing was logged",
        st if ev14 else ("missing" if last_ev is None else st), ("last event today" if age == 0 else "last event yesterday" if age == 1 else f"last event {age} days ago") if age is not None else "no bin events yet",
        f"{labelled} of {ev14} throws in 14 days matched to a dish ({labelled / ev14:.0%})" if ev14 else "Connect the bin, or log waste by note",
        ("/inbox#bin", "Review labels") if ev14 and labelled < ev14 else ("/inbox#note", "Log waste by note"))
    add("bin_weight", 2, "How much was thrown", "Load cell in the same bin", "Waste in kg and ₹, the nightly waste line",
        st if devices or last_ev else "missing",
        f"{online} of {len(devices)} bins heard from in the last 30 min" if devices else ("no heartbeat yet" if last_ev else "no bin yet"),
        ", ".join(f"{d['bin_id']}: {'online' if d['online'] else 'silent'}" + (f", battery {d['battery_pct']:.0f}%" if d['battery_pct'] is not None else "")
                  for d in devices[:4]) or "Bins send a heartbeat to POST /api/bin/heartbeat",
        None)

    # 3 + 8 sales (billing app): how many ate, and what
    last_sale = db.scalar(select(func.max(Sale.date)))
    days = _days_with(db, Sale.date, w0, y)
    hist = db.scalar(select(func.min(Sale.date)))
    age = _age(today, last_sale)
    st = _status(age, 1, 3)
    if hist and (y - hist).days < 28:
        st = "stale" if st == "ok" else st
    add("sales", 3, "Sales: how many ate, and what", "Billing export (CSV/Excel) on Data; POS API next",
        "The forecast itself: every dish, every day", st, f"up to {last_sale:%d %b}" if last_sale else "none yet",
        (f"{days} of {open28} open days in the last 4 weeks · history from {hist:%d %b %Y}" if hist else "Upload at least 4 weeks of sales")
        + ("" if not hist or (y - hist).days >= 56 else " · 8+ weeks lets the model beat the simple average"),
        ("/inbox#upload", "Upload sales"))

    # 4 cooked
    last_p = db.scalar(select(func.max(Production.date)))
    days = _days_with(db, Production.date, w0, y)
    age = _age(today, last_p)
    add("cooked", 4, "What was cooked", "Production sheet upload, a note or WhatsApp voice note, or the approved plan",
        "Leftovers (cooked − sold), sold-out days, accuracy vs the kitchen's own plan",
        _status(age, 1, 3), f"up to {last_p:%d %b}" if last_p else "none yet",
        f"{days} of {open28} open days logged in 4 weeks" + ("" if days >= open28 * 0.8 else ": without it, sold-out days look like low demand"),
        ("/inbox#note", "Tell what was cooked"))

    # 5 stock
    last_c = db.scalar(select(func.max(StockCount.date)))
    n_ing = db.scalar(select(func.count()).select_from(Ingredient)) or 0
    counted = db.scalar(select(func.count(func.distinct(StockCount.ingredient_id))).where(StockCount.date == last_c)) if last_c else 0
    age = _age(today, last_c)
    add("stock", 5, "Stock in the store", "Nightly count on Stock, a note (\"paneer 4 kg bacha\"), or an upload",
        "Buy list (need − stock), inventory waste in the ledger", _status(age, 1, 7),
        f"last count {last_c:%d %b}" if last_c else "never counted",
        f"{counted} of {n_ing} ingredients in the last count" if last_c else "Count once to start the ledger",
        ("/inventory", "Count stock"))

    # 6 bills
    last_b = db.scalar(select(func.max(Purchase.date)).where(Purchase.status == "confirmed"))
    pend = db.scalar(select(func.count()).select_from(Purchase).where(Purchase.status == "pending")) or 0
    age = _age(today, last_b)
    st = _status(age, 2, 7)
    add("bills", 6, "Bills", "Photo or PDF (read by Claude" + ("" if _llm() else ", not set up") + "), WhatsApp photo, or CSV",
        "Prices paid, the ledger's 'bought', your cost index", "stale" if pend and st == "ok" else st,
        f"last confirmed {last_b:%d %b}" if last_b else "none yet",
        f"{pend} lines waiting to be confirmed" if pend else "All confirmed", ("/inbox#bills", "Confirm bills" if pend else "Add a bill"))

    # 7 recipes
    active = db.scalars(select(Dish).where(Dish.active.is_(True))).all()
    with_r = {r for (r,) in db.execute(select(RecipeLine.dish_id).distinct()).all()}
    missing = [d.name for d in active if d.id not in with_r]
    add("recipes", 7, "Recipes", "Menu screen, recipe upload, a note (\"recipe dal: urad 60 g, butter 10 g\") or a photo",
        "Buy list, food cost per plate, how much extra to cook", "ok" if active and not missing else ("missing" if not with_r else "stale"),
        f"{len(active) - len(missing)} of {len(active)} dishes", ("No recipe for " + ", ".join(missing[:4]) + (" …" if len(missing) > 4 else "")) if missing else "Every dish costed",
        ("/menu", "Add recipes") if missing else None)

    # 9 festivals and calendar
    horizon = db.scalar(select(func.max(CalendarDay.date)))
    src = db.scalar(select(CalendarDay.source).where(CalendarDay.date == today))
    ahead = (horizon - today).days if horizon else None
    add("festivals", 9, "Festivals and the calendar",
        ("Calendarific" if config.CALENDARIFIC_API_KEY else "Built-in festival table (approximate dates)") + ", plus your own days",
        "Closed days, holiday and pre-festival effects, fasting periods", "ok" if ahead and ahead >= 14 else "stale" if ahead else "missing",
        f"{ahead} days ahead" if ahead is not None else "empty", f"Today's row from: {src or '–'} · kitchen type: {(get_setting(db, 'kitchen_type') or 'office_cafe').replace('_', ' ')}",
        ("/sources", "Add a day"))

    # 10 season and mandi prices
    last_m = db.scalar(select(func.max(MandiPrice.date)))
    mapped = db.scalar(select(func.count()).select_from(Ingredient).where(Ingredient.mandi_commodity.is_not(None))) or 0
    age = _age(today, last_m)
    add("mandi", 10, "Season and mandi prices", "data.gov.in" + ("" if config.DATA_GOV_IN_API_KEY else " (no key: scrapers)") + ", Agmarknet, eNAM",
        "Buy-list prices, cheaper swaps, stock-up alerts", _status(age, 2, 4), f"prices from {last_m:%d %b}" if last_m else "none yet",
        f"{mapped} of {n_ing} ingredients linked to a mandi commodity", ("/sources", "Mandi settings"))

    # beyond the deck: what Gurman asked for
    last_w = db.scalar(select(func.max(Weather.date)).where(Weather.is_forecast.is_(True)))
    aqi_n = db.scalar(select(func.count()).select_from(Weather).where(Weather.aqi.is_not(None), Weather.date >= today)) or 0
    add("weather", None, "Weather and air quality", "Open-Meteo (no key)", "Forecast features: temperature, rain, smog days",
        "ok" if last_w and last_w > today else "stale", f"forecast to {last_w:%d %b}" if last_w else "none", f"AQI for {aqi_n} coming days" if aqi_n else "No AQI yet: using monthly normals",
        ("/sources", "Refresh"), deck=False)
    upcoming = db.scalar(select(func.count()).select_from(LocalEvent).where(LocalEvent.date >= today, LocalEvent.date <= today + timedelta(days=30))) or 0
    feeds = len([u for u in (get_setting(db, "event_feeds") or "").splitlines() if u.strip()])
    add("events", None, "Local events", f"{feeds} calendar feed(s) + your own entries", "Event effects learned per kind (matches, bandhs, dry days…)",
        "ok" if feeds or upcoming else "missing", f"{upcoming} in the next 30 days", "Add cricket fixtures or city events as a calendar link on Settings" if not feeds else "Feeds refresh daily",
        ("/sources", "Add an event"), deck=False)
    last_cpi = db.scalar(select(func.max(MacroIndicator.month)).where(MacroIndicator.name == "cpi_food_yoy"))
    last_bk = db.scalar(select(func.max(MacroIndicator.month)).where(MacroIndicator.name == "kitchen_basket"))
    add("macro", None, "Costs and inflation", "Your own basket from bills + mandi; CPI food from MOSPI" + ("" if config.MOSPI_EMAIL else " (typed in)"),
        "Reprice advice, cost trend", "ok" if last_bk and last_cpi else ("stale" if last_bk else "missing"),
        f"basket to {last_bk:%b %Y}" if last_bk else "not computed yet", f"CPI food to {last_cpi:%b %Y}" if last_cpi else "CPI food inflation not set",
        ("/sources", "Add CPI"), deck=False)
    return out


def _llm() -> bool:
    from ..bills import llm_enabled

    return llm_enabled()


def score(items: list[dict]) -> dict:
    ok = sum(1 for i in items if i["status"] == "ok")
    return dict(ok=ok, total=len(items), missing=[i["name"] for i in items if i["status"] == "missing"])
