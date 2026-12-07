"""The daily kitchen ledger per ingredient:

    opening + bought - used = expected closing
    expected closing - counted closing = inventory waste (spoilage, over-use, loss)

"Used" is cooked portions x recipe quantity (incl. prep loss). When the kitchen
has not logged what it cooked, sold portions are used instead.
"""
from datetime import date, timedelta

import pandas as pd
from sqlalchemy.orm import Session

from . import data


def usage_by_day(db: Session, start: date, end: date) -> pd.DataFrame:
    """Ingredient usage (purchase units) per date: columns date, ingredient_id, used."""
    prod = data.production(db, start, end)
    sold = data.sales(db, start, end)
    if not sold.empty:
        sold = sold.rename(columns={"qty": "cooked"})[["date", "slot", "dish_id", "cooked"]]
    if prod.empty:
        portions = sold
    elif sold.empty:
        portions = prod
    else:
        # cooked where logged, sold elsewhere
        key = ["date", "slot", "dish_id"]
        merged = sold.merge(prod, on=key, how="outer", suffixes=("_sold", ""))
        merged["cooked"] = merged["cooked"].fillna(merged["cooked_sold"])
        portions = merged[key + ["cooked"]]
    if portions is None or portions.empty:
        return pd.DataFrame(columns=["date", "ingredient_id", "used"])
    per_dish = portions.groupby(["date", "dish_id"], as_index=False)["cooked"].sum()
    recipes = data.recipe_units(db)
    rows = []
    for r in per_dish.itertuples(index=False):
        for ing_id, units in recipes.get(r.dish_id, []):
            rows.append((r.date, ing_id, r.cooked * units))
    df = pd.DataFrame(rows, columns=["date", "ingredient_id", "used"])
    return df.groupby(["date", "ingredient_id"], as_index=False)["used"].sum()


def ingredient_ledger(db: Session, start: date, end: date) -> pd.DataFrame:
    """One row per ingredient per day with opening, bought, used, expected, counted and gap."""
    ings = data.ingredients(db)
    look = start - timedelta(days=1)
    used = usage_by_day(db, look, end)
    bought = data.purchases(db, look, end)
    counts = data.stock_counts(db, look - timedelta(days=30), end)
    used_m = {(r.date, r.ingredient_id): r.used for r in used.itertuples(index=False)}
    bought_m = {}
    for r in bought.itertuples(index=False):
        bought_m[(r.date, r.ingredient_id)] = bought_m.get((r.date, r.ingredient_id), 0.0) + r.qty
    count_m = {(r.date, r.ingredient_id): r.qty for r in counts.itertuples(index=False)}

    rows = []
    for ing_id, ing in ings.items():
        # opening for `start`: last count before start (rolled forward), else 0
        prior = counts[(counts.ingredient_id == ing_id) & (counts.date < start)]
        if prior.empty:
            closing_prev = 0.0
        else:
            last = prior.sort_values("date").iloc[-1]
            closing_prev = float(last.qty)
            d = last.date + timedelta(days=1)
            while d < start:
                closing_prev = closing_prev + bought_m.get((d, ing_id), 0.0) - used_m.get((d, ing_id), 0.0)
                closing_prev = count_m.get((d, ing_id), closing_prev)
                d += timedelta(days=1)
        d = start
        while d <= end:
            b = bought_m.get((d, ing_id), 0.0)
            u = used_m.get((d, ing_id), 0.0)
            expected = closing_prev + b - u
            counted = count_m.get((d, ing_id))
            gap = (expected - counted) if counted is not None else None
            rows.append(dict(date=d, ingredient_id=ing_id, ingredient=ing.name, unit=ing.unit, opening=closing_prev,
                             bought=b, used=u, expected=expected, counted=counted, gap=gap,
                             gap_value=(gap * ing.price_per_unit if gap is not None else None)))
            closing_prev = counted if counted is not None else max(0.0, expected)
            d += timedelta(days=1)
    return pd.DataFrame(rows)


def current_stock(db: Session, as_of: date) -> dict[int, float]:
    """Best estimate of closing stock per ingredient at the end of `as_of`."""
    led = ingredient_ledger(db, as_of, as_of)
    out = {}
    for r in led.itertuples(index=False):
        out[r.ingredient_id] = max(0.0, r.counted if r.counted is not None else r.expected)
    return out
