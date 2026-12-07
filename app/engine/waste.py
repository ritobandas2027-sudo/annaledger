"""Waste report: unsold food, inventory waste and (when connected) smart-bin waste, in kg and rupees."""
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
    if not s.empty and not p.empty:
        m = p.merge(s, on=["date", "slot", "dish_id"], how="left").fillna({"qty": 0})
        m["unsold"] = (m.cooked - m.qty).clip(lower=0)
        for r in m.itertuples(index=False):
            dish = dishes.get(r.dish_id)
            if not dish:
                continue
            rows[r.date]["unsold_kg"] += r.unsold * dish.portion_g / 1000
            rows[r.date]["unsold_value"] += r.unsold * cost.get(r.dish_id, 0)
    led = ledger.ingredient_ledger(db, start, end)
    if not led.empty:
        ings = data.ingredients(db)
        for r in led.dropna(subset=["gap"]).itertuples(index=False):
            g = max(0.0, r.gap)
            rows[r.date]["inventory_value"] += g * ings[r.ingredient_id].price_per_unit
            rows[r.date]["inventory_kg"] += g if r.unit != "pc" else 0
    for ev in bin_events(db, start, end):
        d = ev.ts.date()
        kg = ev.grams / 1000
        rows[d][f"bin_{ev.source}_kg"] += kg
        dish = dishes.get(ev.dish_id) if ev.dish_id else None
        if dish:
            rows[d]["bin_value"] += kg * 1000 / dish.portion_g * cost.get(dish.id, 0)
    out = []
    d = start
    while d <= end:
        r = rows.get(d, {})
        out.append(dict(date=d, unsold_kg=r.get("unsold_kg", 0.0), unsold_value=r.get("unsold_value", 0.0),
                        inventory_kg=r.get("inventory_kg", 0.0), inventory_value=r.get("inventory_value", 0.0),
                        bin_plate_kg=r.get("bin_plate_kg", 0.0), bin_kitchen_kg=r.get("bin_kitchen_kg", 0.0),
                        bin_washing_kg=r.get("bin_washing_kg", 0.0), bin_value=r.get("bin_value", 0.0)))
        d += timedelta(days=1)
    df = pd.DataFrame(out)
    df["total_value"] = df.unsold_value + df.inventory_value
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
    for ev in bins:
        bin_by_source[ev.source] += ev.grams / 1000
        if ev.dish_id and ev.source == "plate":
            by_dish[dishes[ev.dish_id].name]["plate_kg"] += ev.grams / 1000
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
    total = unsold_value + inv_value
    top = dish_rows[0] if dish_rows and dish_rows[0]["value"] > 0 else None
    return dict(date=day, unsold_value=unsold_value, unsold_kg=sum(v["unsold_kg"] for v in by_dish.values()),
                inventory_value=inv_value, total_value=total, bin_kg=dict(bin_by_source), bin_connected=bool(bins),
                top_dishes=[r for r in dish_rows if r["value"] > 0 or r["plate_kg"] > 0][:5], top_ingredients=inv[:5],
                top_share=(top["value"] / total if top and total else 0), top_name=(top["dish"] if top else ""))
