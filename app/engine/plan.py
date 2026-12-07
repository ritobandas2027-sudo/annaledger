"""Turns the forecast into tomorrow's production plan and buy list.

Production plan: forecast + buffer (default 10%, set in Settings), rounded up to
5 portions, never below a dish's contracted minimum. Shown in portions with the
cooked kg and number of batches alongside.

Buy list: plan portions x recipe quantities (incl. prep loss) minus stock.
Perishables (shelf life up to a week) are bought for tomorrow only; dry goods
are topped up to cover the next 7 days when stock falls below 3 days of use.
Rounded up to supplier pack sizes and priced at today's mandi rate where we
have one (marked stale when it is older than the stale limit), else at the last
price paid.
"""
import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..collectors.mandi import latest_price
from ..models import BuyLine, Dish, Forecast, Plan, PlanLine, Purchase
from ..util import get_float, get_setting
from . import data, ledger

PERISHABLE_DAYS = 7


def round_up(x: float, step: int = 5) -> int:
    return int(math.ceil(x / step) * step) if x > 0 else 0


def latest_forecasts(db: Session, target: date) -> list[Forecast]:
    run = db.scalar(select(Forecast.run_date).where(Forecast.target_date == target).order_by(Forecast.run_date.desc()).limit(1))
    if run is None:
        return []
    return list(db.scalars(select(Forecast).where(Forecast.target_date == target, Forecast.run_date == run)))


def build_plan(db: Session, target: date, run_date: date, rebuild: bool = False) -> Plan:
    plan = db.scalars(select(Plan).where(Plan.target_date == target)).first()
    if plan is not None and plan.status == "approved" and not rebuild:
        return plan
    buffer = get_float(db, "buffer_pct", 10.0)
    edits = {}
    if plan is None:
        plan = Plan(target_date=target, buffer_pct=buffer)
        db.add(plan)
    else:
        edits = {(l.dish_id, l.slot): l.final for l in plan.lines if l.edited}
        plan.lines.clear()
        plan.buy_lines.clear()
        plan.buffer_pct = buffer
        plan.status = "draft"
        plan.approved_by, plan.approved_at = "", None
    db.flush()
    dishes = data.dishes(db)
    for fc in latest_forecasts(db, target):
        dish = dishes.get(fc.dish_id)
        if dish is None or not dish.active:
            continue
        suggested = max(round_up(fc.predicted * (1 + buffer / 100.0)), dish.min_portions or 0)
        final = edits.get((fc.dish_id, fc.slot), suggested)
        plan.lines.append(PlanLine(slot=fc.slot, dish_id=fc.dish_id, forecast=fc.predicted, low=fc.low, high=fc.high,
                                   suggested=suggested, final=final, edited=(fc.dish_id, fc.slot) in edits,
                                   reasons=fc.reasons))
    db.flush()
    build_buy_list(db, plan, run_date)
    db.commit()
    return plan


def _unit_price(db: Session, ing, today: date, markup: float, stale_days: int):
    if ing.mandi_commodity:
        p, d = latest_price(db, ing.mandi_commodity, on=today)
        if p is not None:
            age = (today - d).days
            return p * markup, f"mandi {d:%d %b}", age > stale_days
    return ing.price_per_unit, "last paid", False


def build_buy_list(db: Session, plan: Plan, run_date: date):
    recipes = data.recipe_units(db)
    ings = data.ingredients(db)
    buffer = plan.buffer_pct / 100.0
    need_t = defaultdict(float)
    for line in plan.lines:
        for ing_id, units in recipes.get(line.dish_id, []):
            need_t[ing_id] += line.final * units
    # next 7 days for dry goods, from the latest forecasts
    need_week = defaultdict(float)
    fcs = db.scalars(select(Forecast).where(Forecast.run_date == run_date)).all()
    for fc in fcs:
        for ing_id, units in recipes.get(fc.dish_id, []):
            need_week[ing_id] += fc.predicted * (1 + buffer) * units
    stock = ledger.current_stock(db, run_date)
    markup = get_float(db, "mandi_markup", 1.35)
    stale_days = int(get_float(db, "price_stale_days", 3))
    naive = naive_purchases(db, plan.target_date)

    plan.buy_lines.clear()
    for ing_id, ing in ings.items():
        nt, nw = need_t.get(ing_id, 0.0), need_week.get(ing_id, 0.0)
        if nt <= 0 and nw <= 0:
            continue
        have = stock.get(ing_id, 0.0)
        if ing.shelf_life_days <= PERISHABLE_DAYS:
            want = max(0.0, nt - have)
        else:
            daily = nw / 7.0 if nw else nt
            want = max(0.0, nw - have) if have < nt + 3 * daily else 0.0
        packs = int(math.ceil(want / ing.pack_size - 1e-9)) if want > 0 else 0
        to_buy = packs * ing.pack_size
        price, src, stale = _unit_price(db, ing, run_date, markup, stale_days)
        plan.buy_lines.append(BuyLine(ingredient_id=ing_id, need=round(nt, 2), in_stock=round(have, 2),
                                      to_buy=round(to_buy, 2), packs=packs, unit_price=round(price, 2),
                                      price_source=src, price_stale=stale, cost=round(to_buy * price, 2),
                                      naive_buy=round(naive.get(ing_id, 0.0), 2) if ing.shelf_life_days <= PERISHABLE_DAYS else 0.0))


def naive_purchases(db: Session, target: date) -> dict[int, float]:
    """What the kitchen usually buys on this weekday (mean of the last 4 same weekdays)."""
    days = [target - timedelta(days=7 * i) for i in range(1, 5)]
    rows = db.execute(select(Purchase.ingredient_id, Purchase.date, Purchase.qty).where(
        Purchase.date.in_(days), Purchase.status == "confirmed")).all()
    tot = defaultdict(float)
    seen_days = {r.date for r in rows}
    for r in rows:
        tot[r.ingredient_id] += r.qty
    n = max(1, len(seen_days))
    return {k: v / n for k, v in tot.items()}


def approve(db: Session, plan: Plan, who: str):
    plan.status = "approved"
    plan.approved_by = who
    plan.approved_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()


def edit_line(db: Session, plan: Plan, line_id: int, final: int, run_date: date):
    line = next((l for l in plan.lines if l.id == line_id), None)
    if line is None:
        raise ValueError("line not found")
    line.final = max(0, int(final))
    line.edited = line.final != line.suggested
    if plan.status == "approved":
        plan.status = "draft"
    db.flush()
    build_buy_list(db, plan, run_date)
    db.commit()
