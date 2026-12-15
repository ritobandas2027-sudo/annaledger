"""Waste report: unsold food, inventory waste and (when connected) smart-bin waste, in kg and rupees.

Three kinds of loss, counted once each:

* leftovers: cooked but not sold. From the kitchen's production log (cooked - sold); where the kitchen
  logged nothing for a dish that day, from what the bin weighed as kitchen waste labelled with that dish.
  Where both exist, the larger is used (the bin also catches what was thrown before it was counted).
* inventory: ingredients that went missing from the ledger (spoiled, over-used, lost). Unlabelled
  kitchen-bin waste (trimmings, spoiled stock) is the same loss seen from the bin, so it is not added again.
* plate: sold, but left on the plate. Only the bin sees this. Valued at the dish's food cost.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import BinEvent
from . import data, ledger


def bin_events(db: Session, start: date, end: date) -> list[BinEvent]:
    return list(db.scalars(select(BinEvent).where(
        BinEvent.ts >= datetime.combine(start, datetime.min.time()),
        BinEvent.ts < datetime.combine(end + timedelta(days=1), datetime.min.time()))))


def daily_series(db: Session, start: date, end: date) -> pd.DataFrame:
    dishes = data.dishes(db)
    cost = data.food_cost(db)
    s = data.sales(db, start, end)
    p = data.production(db, start, end)
    rows = defaultdict(lambda: defaultdict(float))
    unsold_by = defaultdict(float)  # (date, dish) -> portions left over per the production log
    if not s.empty and not p.empty:
        m = p.merge(s, on=["date", "slot", "dish_id"], how="left").fillna({"qty": 0})
        m["unsold"] = (m.cooked - m.qty).clip(lower=0)
        for r in m.itertuples(index=False):
            if r.dish_id in dishes:
                unsold_by[(r.date, r.dish_id)] += r.unsold
    bin_left = defaultdict(float)  # (date, dish) -> portions the bin weighed as kitchen leftovers
    evs = bin_events(db, start, end)
    for ev in evs:
        if ev.source == "kitchen" and ev.dish_id and ev.dish_id in dishes:
            bin_left[(ev.ts.date(), ev.dish_id)] += ev.grams / dishes[ev.dish_id].portion_g
    for key in set(unsold_by) | set(bin_left):
        d, dish_id = key
        u = max(unsold_by.get(key, 0.0), bin_left.get(key, 0.0))
        rows[d]["unsold_kg"] += u * dishes[dish_id].portion_g / 1000
        rows[d]["unsold_value"] += u * cost.get(dish_id, 0)
    led = ledger.ingredient_ledger(db, start, end)
    if not led.empty:
        ings = data.ingredients(db)
        for r in led.dropna(subset=["gap"]).itertuples(index=False):
            g = max(0.0, r.gap)
            rows[r.date]["inventory_value"] += g * ings[r.ingredient_id].price_per_unit
            rows[r.date]["inventory_kg"] += g if r.unit != "pc" else 0
    for ev in evs:
        d = ev.ts.date()
        kg = ev.grams / 1000
        rows[d][f"bin_{ev.source}_kg"] += kg
        dish = dishes.get(ev.dish_id) if ev.dish_id else None
        if dish:
            v = kg * 1000 / dish.portion_g * cost.get(dish.id, 0)
            rows[d]["bin_value"] += v
            if ev.source == "plate":
                rows[d]["plate_value"] += v
    out = []
    d = start
    while d <= end:
        r = rows.get(d, {})
        out.append(dict(date=d, unsold_kg=r.get("unsold_kg", 0.0), unsold_value=r.get("unsold_value", 0.0),
                        inventory_kg=r.get("inventory_kg", 0.0), inventory_value=r.get("inventory_value", 0.0),
                        bin_plate_kg=r.get("bin_plate_kg", 0.0), bin_kitchen_kg=r.get("bin_kitchen_kg", 0.0),
                        bin_washing_kg=r.get("bin_washing_kg", 0.0), bin_value=r.get("bin_value", 0.0),
                        plate_value=r.get("plate_value", 0.0)))
        d += timedelta(days=1)
    df = pd.DataFrame(out)
    df["total_value"] = df.unsold_value + df.inventory_value + df.plate_value
    return df


def report(db: Session, day: date) -> dict:
    """Yesterday's waste: totals and the top 5 dishes / ingredients by rupees."""
    dishes = data.dishes(db)
    cost = data.food_cost(db)
    s = data.sales(db, day, day)
    p = data.production(db, day, day)
    by_dish = defaultdict(lambda: dict(unsold_portions=0.0, unsold_kg=0.0, value=0.0, plate_kg=0.0))
    if not p.empty:
        m = p.merge(s, on=["date", "slot", "dish_id"], how="left").fillna({"qty": 0})
        for r in m.itertuples(index=False):
            dish = dishes.get(r.dish_id)
            if not dish:
                continue
            u = max(0.0, r.cooked - r.qty)
            by_dish[dish.name]["unsold_portions"] += u
            by_dish[dish.name]["unsold_kg"] += u * dish.portion_g / 1000
            by_dish[dish.name]["value"] += u * cost.get(r.dish_id, 0)
    bins = bin_events(db, day, day)
    bin_by_source = defaultdict(float)
    logged = {dishes[r.dish_id].name for r in p.itertuples(index=False) if r.dish_id in dishes} if not p.empty else set()
    plate_value = 0.0
    for ev in bins:
        bin_by_source[ev.source] += ev.grams / 1000
        dish = dishes.get(ev.dish_id) if ev.dish_id else None
        if dish is None:
            continue
        portions = ev.grams / dish.portion_g
        if ev.source == "plate":
            by_dish[dish.name]["plate_kg"] += ev.grams / 1000
            plate_value += portions * cost.get(dish.id, 0)
        elif ev.source == "kitchen" and dish.name not in logged:
            # no production log for this dish: the bin's leftovers stand in for cooked - sold
            by_dish[dish.name]["unsold_portions"] += portions
            by_dish[dish.name]["unsold_kg"] += ev.grams / 1000
            by_dish[dish.name]["value"] += portions * cost.get(dish.id, 0)
    led = ledger.ingredient_ledger(db, day, day)
    ings = data.ingredients(db)
    inv = []
    if not led.empty:
        for r in led.dropna(subset=["gap"]).itertuples(index=False):
            if r.gap > 0:
                inv.append(dict(ingredient=r.ingredient, qty=r.gap, unit=r.unit, value=r.gap * ings[r.ingredient_id].price_per_unit))
    inv.sort(key=lambda x: -x["value"])
    dish_rows = sorted(({"dish": k, **v} for k, v in by_dish.items()), key=lambda x: -(x["value"] + x["plate_kg"]))
    unsold_value = sum(v["value"] for v in by_dish.values())
    inv_value = sum(i["value"] for i in inv)
    total = unsold_value + inv_value + plate_value
    top = dish_rows[0] if dish_rows and dish_rows[0]["value"] > 0 else None
    return dict(date=day, unsold_value=unsold_value, unsold_kg=sum(v["unsold_kg"] for v in by_dish.values()),
                inventory_value=inv_value, plate_value=plate_value, total_value=total, bin_kg=dict(bin_by_source), bin_connected=bool(bins),
                top_dishes=[r for r in dish_rows if r["value"] > 0 or r["plate_kg"] > 0][:5], top_ingredients=inv[:5],
                top_share=(top["value"] / total if top and total else 0), top_name=(top["dish"] if top else ""))
