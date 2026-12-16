"""Turns the forecast into tomorrow's production plan and buy list.

Production plan, "smart" mode (the default): for each dish, cook the number that
balances the two ways a plan loses money.

    running out   costs the margin on each guest turned away:  Cu = (price - food cost) x (1 - substitution)
    cooking extra costs the food that is thrown or given away:   Co = food cost x (1 - salvage)

Demand tomorrow is uncertain: the forecast times an error ratio whose spread comes
from the forecast's own misses on this dish over the last 4 weeks (the low-high
range, 10th-90th percentile), modelled as log-normal. The cheapest quantity is the
Cu / (Cu + Co) quantile of that demand (the newsvendor rule): a ₹180 paneer dish
with ₹55 of food cost is cooked to cover demand about 7 days in 10, a ₹40 dish
with ₹25 of food cost about 5 in 10. It is rounded to a multiple of 5, whichever
side costs less, and never below a dish's contracted minimum. Each line keeps the
chance it covers demand and the expected rupees of leftovers and of lost margin.

"flat" mode: forecast + buffer (default 10%), rounded up to 5 portions. A dish
without a recipe cost always uses the flat buffer.

Buy list: plan portions x recipe quantities (incl. prep loss) minus stock.
Perishables (shelf life up to a week) are bought for tomorrow only; dry goods
are topped up to cover the next 7 days when stock falls below 3 days of use.
Rounded up to supplier pack sizes and priced at today's mandi rate where we
have one (marked stale when it is older than the stale limit), else at the last
price paid.
"""
import math
from collections import defaultdict
from statistics import NormalDist
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..collectors.mandi import latest_price
from ..models import BuyLine, Dish, Forecast, Plan, PlanLine, Purchase
from ..util import get_float, get_setting
from . import data, ledger

PERISHABLE_DAYS = 7
STEP = 5
_Z = NormalDist()
_GRID = [_Z.inv_cdf((i + 0.5) / 200) for i in range(200)]  # 200 equal-probability points of a standard normal


def round_up(x: float, step: int = STEP) -> int:
    return int(math.ceil(x / step) * step) if x > 0 else 0


def demand_dist(forecast: float, low: float, high: float) -> tuple[float, float]:
    """(mu, sigma) of log(demand / forecast), from the 10th-90th percentile range."""
    if forecast <= 0:
        return 0.0, 0.0
    r10 = max(0.2, low / forecast) if low > 0 else 0.6
    r90 = max(r10 * 1.02, high / forecast) if high > 0 else 1.4
    z90 = _Z.inv_cdf(0.9)
    sigma = max(0.05, (math.log(r90) - math.log(r10)) / (2 * z90))
    mu = (math.log(r90) + math.log(r10)) / 2
    return mu, sigma


def expected_over_under(q: float, forecast: float, mu: float, sigma: float) -> tuple[float, float, float]:
    """(expected leftover portions, expected portions short, chance demand <= q)."""
    if forecast <= 0:
        return q, 0.0, 1.0
    over = under = 0.0
    for z in _GRID:
        dmd = forecast * math.exp(mu + sigma * z)
        over += max(0.0, q - dmd)
        under += max(0.0, dmd - q)
    n = len(_GRID)
    p = _Z.cdf((math.log(q / forecast) - mu) / sigma) if q > 0 else 0.0
    return over / n, under / n, p


def unit_costs(db: Session, dish, food_cost: dict) -> tuple[float, float] | None:
    """(cost of one portion short, cost of one portion left over), or None if the dish has no recipe cost."""
    c = food_cost.get(dish.id, 0.0)
    if c <= 0 or not dish.price:
        return None
    subst = min(0.95, max(0.0, get_float(db, "substitution_pct", 50.0) / 100.0))
    salvage = min(0.95, max(0.0, get_float(db, "leftover_salvage_pct", 0.0) / 100.0))
    cu = max(0.0, dish.price - c) * (1 - subst)
    co = c * (1 - salvage)
    return cu, co


def smart_quantity(forecast: float, low: float, high: float, cu: float, co: float, minimum: int = 0) -> dict:
    """The newsvendor quantity, rounded to STEP on whichever side costs less."""
    mu, sigma = demand_dist(forecast, low, high)
    if forecast <= 0:
        return dict(qty=minimum, target=0.5)
    target = min(0.97, max(0.5, cu / (cu + co))) if (cu + co) > 0 else 0.5
    q_star = forecast * math.exp(mu + sigma * _Z.inv_cdf(target))
    best = None
    for q in {int(math.floor(q_star / STEP) * STEP), int(math.ceil(q_star / STEP) * STEP)}:
        over, under, _ = expected_over_under(q, forecast, mu, sigma)
        cost = over * co + under * cu
        if best is None or cost < best[1]:
            best = (q, cost)
    return dict(qty=max(best[0], minimum or 0), target=target)


def line_economics(line, cu_co: tuple[float, float] | None) -> None:
    """Fill a plan line's service level and expected leftover / lost-margin rupees at its final number."""
    if cu_co is None or line.forecast <= 0:
        line.service_level = line.exp_leftover_value = line.exp_lost_margin = None
        return
    cu, co = cu_co
    mu, sigma = demand_dist(line.forecast, line.low, line.high)
    over, under, p = expected_over_under(line.final, line.forecast, mu, sigma)
    line.service_level = round(p, 3)
    line.exp_leftover_value = round(over * co, 1)
    line.exp_lost_margin = round(under * cu, 1)


def plan_economics(db: Session, plan) -> dict:
    """Plan-level totals, and what a flat buffer would have cost on the same forecast (for the headline)."""
    if plan is None:
        return {}
    fc = data.food_cost(db)
    buffer = get_float(db, "buffer_pct", 10.0)
    tot = dict(leftover=0.0, lost=0.0, flat_leftover=0.0, flat_lost=0.0, priced=0)
    for l in plan.lines:
        cc = unit_costs(db, l.dish, fc)
        if cc is None or l.forecast <= 0 or l.exp_leftover_value is None:
            continue
        cu, co = cc
        mu, sigma = demand_dist(l.forecast, l.low, l.high)
        flat = max(round_up(l.forecast * (1 + buffer / 100.0)), l.dish.min_portions or 0)
        o, u, _ = expected_over_under(flat, l.forecast, mu, sigma)
        tot["leftover"] += l.exp_leftover_value
        tot["lost"] += l.exp_lost_margin
        tot["flat_leftover"] += o * co
        tot["flat_lost"] += u * cu
        tot["priced"] += 1
    tot["total"] = tot["leftover"] + tot["lost"]
    tot["flat_total"] = tot["flat_leftover"] + tot["flat_lost"]
    tot["saving_vs_flat"] = tot["flat_total"] - tot["total"]
    tot["buffer_pct"] = buffer
    return tot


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
    mode = "flat" if get_setting(db, "buffer_mode") == "flat" else "smart"
    edits = {}
    if plan is None:
        plan = Plan(target_date=target, buffer_pct=buffer, buffer_mode=mode)
        db.add(plan)
    else:
        edits = {(l.dish_id, l.slot): l.final for l in plan.lines if l.edited}
        plan.lines.clear()
        plan.buy_lines.clear()
        plan.buffer_pct = buffer
        plan.buffer_mode = mode
        plan.status = "draft"
        plan.approved_by, plan.approved_at = "", None
    db.flush()
    dishes = data.dishes(db)
    food_cost = data.food_cost(db)
    for fc in latest_forecasts(db, target):
        dish = dishes.get(fc.dish_id)
        if dish is None or not dish.active:
            continue
        cc = unit_costs(db, dish, food_cost)
        reasons = list(fc.reasons)
        if mode == "smart" and cc is not None and fc.predicted > 0:
            sq = smart_quantity(fc.predicted, fc.low, fc.high, cc[0], cc[1], dish.min_portions or 0)
            suggested = sq["qty"]
            reasons.append(f"Cooked to cover demand {sq['target'] * 10:.0f} days in 10: running out loses ₹{cc[0]:.0f} a plate, "
                           f"a leftover plate costs ₹{cc[1]:.0f}")
        else:
            suggested = max(round_up(fc.predicted * (1 + buffer / 100.0)), dish.min_portions or 0)
            if mode == "smart" and cc is None and fc.predicted > 0:
                reasons.append(f"No recipe cost for this dish yet, so the flat {buffer:.0f}% buffer is used")
        final = edits.get((fc.dish_id, fc.slot), suggested)
        line = PlanLine(slot=fc.slot, dish_id=fc.dish_id, forecast=fc.predicted, low=fc.low, high=fc.high,
                        suggested=suggested, final=final, edited=(fc.dish_id, fc.slot) in edits, reasons=reasons)
        line.dish = dish
        line_economics(line, cc)
        plan.lines.append(line)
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
    fc_sum = sum(l.forecast for l in plan.lines if l.forecast > 0)
    # dry goods for the week are covered at the same ratio the plan cooks over the forecast
    buffer = (sum(l.suggested for l in plan.lines if l.forecast > 0) / fc_sum - 1) if fc_sum else plan.buffer_pct / 100.0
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
    line_economics(line, unit_costs(db, line.dish, data.food_cost(db)))
    if plan.status == "approved":
        plan.status = "draft"
    db.flush()
    build_buy_list(db, plan, run_date)
    db.commit()
