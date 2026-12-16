"""Recommendations, each with the evidence behind it.

* portion size: dishes where plates come back with a lot left (needs the bin)
* over-cooking: dishes the kitchen routinely cooks far more of than it sells
* hero products: dishes that earn the most margin with little waste
* reprice: dishes whose food cost is a high share of the price
* drop or make-to-order: low and falling sales with high leftovers
* cheaper swaps / stock up: mandi price spikes and dips
"""
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..collectors.mandi import price_change
from ..models import Ingredient
from ..reference import SWAPS
from . import data
from .waste import bin_events

PORTION_STEP = 5  # % steps for portion changes


def recommendations(db: Session, today: date) -> list[dict]:
    recs = []
    dishes = data.dishes(db)
    cost = data.food_cost(db)
    end = today - timedelta(days=1)
    s = data.sales(db, end - timedelta(days=27), end)
    p = data.production(db, end - timedelta(days=27), end)
    if s.empty:
        return recs
    sold = s.groupby("dish_id").qty.sum()
    revenue = (s.qty * s.price).groupby(s.dish_id).sum()
    cooked = p.groupby("dish_id").cooked.sum() if not p.empty else None

    # portion size from plate waste (last 14 days of bin data)
    plate = defaultdict(float)
    for ev in bin_events(db, end - timedelta(days=13), end):
        if ev.source == "plate" and ev.dish_id:
            plate[ev.dish_id] += ev.grams
    if plate:
        s14 = s[s.date >= end - timedelta(days=13)].groupby("dish_id").qty.sum()
        for dish_id, grams in plate.items():
            n = s14.get(dish_id, 0)
            if n <= 0:
                continue
            dish = dishes[dish_id]
            per = grams / n
            share = per / dish.portion_g
            if share >= 0.10:
                cut = min(15, max(PORTION_STEP, int((share * 100 - 5) // PORTION_STEP * PORTION_STEP)))
                saving = n / 14 * 30 * cost.get(dish_id, 0) * cut / 100
                recs.append(dict(kind="Portion size", dish=dish.name, priority=share,
                                 action=f"Cut the {dish.name} portion by {cut}% (from {dish.portion_g:.0f} g to {dish.portion_g * (1 - cut / 100):.0f} g)",
                                 evidence=f"On average {per:.0f} g of a {dish.portion_g:.0f} g portion came back on the plate over the last 14 days ({share:.0%}).",
                                 impact=f"about ₹{saving:,.0f} a month in ingredients"))

    # over-cooking vs sales: one recommendation listing the worst dishes
    if cooked is not None:
        over = []
        for dish_id, c in cooked.items():
            n = sold.get(dish_id, 0)
            if n > 0 and c / n - 1 >= 0.15 and dish_id in dishes:
                over.append((dish_id, c, n, (c - n) * cost.get(dish_id, 0)))
        if over:
            over.sort(key=lambda r: -r[3])
            tot_c = sum(r[1] for r in over)
            tot_n = sum(r[2] for r in over)
            value = sum(r[3] for r in over) / 28 * 30
            names = ", ".join(f"{dishes[r[0]].name} (+{r[1] / r[2] - 1:.0%})" for r in over[:5])
            recs.append(dict(kind="Over-cooking", dish=dishes[over[0][0]].name, priority=tot_c / tot_n - 1,
                             action=f"Cook to the AnnaLedger plan for {len(over)} dishes that are routinely over-made",
                             evidence=f"In the last 28 days these dishes were cooked {tot_c / tot_n - 1:.0%} above what sold. Worst: {names}.",
                             impact=f"about ₹{value:,.0f} a month of ingredients in food that is not sold"))

    # hero products: margin contribution with low leftovers
    rows = []
    for dish_id, n in sold.items():
        if dish_id not in dishes:
            continue
        margin = revenue.get(dish_id, 0) - n * cost.get(dish_id, 0)
        leftover = (cooked.get(dish_id, n) / n - 1) if cooked is not None and n else 0
        rows.append((dish_id, margin, leftover, n))
    rows.sort(key=lambda r: -r[1])
    for dish_id, margin, leftover, n in rows[:3]:
        d = dishes[dish_id]
        fc_pct = cost.get(dish_id, 0) / d.price if d.price else 0
        recs.append(dict(kind="Hero product", dish=d.name, priority=0.05,
                         action=f"Keep {d.name} on the menu every day and feature it on the counter",
                         evidence=f"₹{margin:,.0f} margin over 28 days from {n:,.0f} portions; food cost {fc_pct:.0%} of price.",
                         impact="protects the cafe's best earner"))

    # reprice: food cost share
    for dish_id, d in dishes.items():
        if not d.active or not d.price:
            continue
        share = cost.get(dish_id, 0) / d.price
        if share >= 0.40:
            target_price = cost.get(dish_id, 0) / 0.35
            recs.append(dict(kind="Reprice", dish=d.name, priority=share,
                             action=f"Raise {d.name} to about ₹{round(target_price / 5) * 5:.0f}, or cut its costliest ingredient",
                             evidence=f"Ingredients cost ₹{cost.get(dish_id, 0):.0f} of the ₹{d.price:.0f} price ({share:.0%}); the cafe target is 35%.",
                             impact="brings food cost back to target"))

    # drop or make to order: bottom sellers with falling trend
    if len(sold) >= 5:
        recent = s[s.date > end - timedelta(days=7)].groupby("dish_id").qty.sum() / 7
        older = s[s.date <= end - timedelta(days=7)].groupby("dish_id").qty.sum() / 21
        low = sold.sort_values().index[:3]
        for dish_id in low:
            if dish_id not in dishes:
                continue
            r, o = recent.get(dish_id, 0), older.get(dish_id, 0)
            if o > 0 and r / o - 1 <= -0.05:
                recs.append(dict(kind="Drop or make to order", dish=dishes[dish_id].name, priority=0.3,
                                 action=f"Make {dishes[dish_id].name} to order, or replace it on the menu",
                                 evidence=f"One of the 3 lowest sellers ({sold[dish_id]:,.0f} portions in 28 days), down {abs(r / o - 1):.0%} in the last week.",
                                 impact="frees a vessel and cuts leftovers"))

    # mandi: spikes and dips
    for ing in db.scalars(select(Ingredient).where(Ingredient.mandi_commodity.is_not(None))):
        ch = price_change(db, ing.mandi_commodity)
        if ch is None:
            continue
        if ch >= 0.25:
            swap = SWAPS.get(ing.mandi_commodity, "use less where the recipe allows")
            recs.append(dict(kind="Cheaper swap", dish=ing.name, priority=ch,
                             action=f"{ing.name} is up {ch:.0%} at the mandi: {swap}",
                             evidence=f"Modal price over the last 3 days vs the 4 weeks before ({ing.mandi_commodity}, Gurgaon and Azadpur).",
                             impact="keeps food cost steady while prices are high"))
        elif ch <= -0.20 and ing.shelf_life_days >= 14:
            recs.append(dict(kind="Stock up", dish=ing.name, priority=-ch,
                             action=f"{ing.name} is down {abs(ch):.0%}: buy a week's stock now",
                             evidence=f"Modal price over the last 3 days vs the 4 weeks before; keeps {ing.shelf_life_days} days.",
                             impact="locks in the lower price"))
    # cost trend: the kitchen's own basket (bills + mandi) against its menu prices, with CPI as context
    from ..collectors import macro

    plate = macro.series(db, "plate_cost", 4)
    if len(plate) >= 3 and plate[0].value > 0:
        ch = plate[-1].value / plate[0].value - 1
        if ch >= 0.05:
            cpi = macro.latest(db, "cpi_food_yoy")
            ctx = f" India's food inflation is {cpi.value:.1f}% a year ({cpi.month:%b %Y})." if cpi else ""
            recs.append(dict(kind="Reprice", dish="Menu", priority=ch,
                             action=f"Review menu prices: an average plate costs {ch:.0%} more to make than in {plate[0].month:%B}",
                             evidence=f"Food cost of an average plate sold went from ₹{plate[0].value:.1f} to ₹{plate[-1].value:.1f}, "
                                      f"from your own bills and mandi prices.{ctx}",
                             impact=f"about ₹{(plate[-1].value - plate[0].value) * float(sold.sum()) / 28 * 30:,.0f} a month of margin at today's volumes"))
    order = {"Cheaper swap": 0, "Portion size": 1, "Over-cooking": 2, "Reprice": 3, "Drop or make to order": 4,
             "Stock up": 5, "Hero product": 6}
    recs.sort(key=lambda r: (order.get(r["kind"], 9), -r["priority"]))
    return recs
