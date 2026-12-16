"""The kitchen's own cost index: what its actual basket of ingredients costs, month by month.

Economy-wide food inflation (CPI) says little about one kitchen, which might buy mostly paneer,
tomato and rice. So we price the kitchen's own basket:

    weight of ingredient i  = what the kitchen used of it over the last 90 days (purchase units)
    price of i in month m   = average confirmed purchase price that month, else the mandi modal
                              price x markup, else carried forward from the month before
    basket index (month m)  = sum(weight_i x price_i,m) / sum(weight_i x price_i,first month) x 100

and the food cost of an average plate sold, at each month's prices. A basket that rose 8% while menu
prices stood still is margin leaking away: the Reprice recommendation uses it.
"""
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import MandiPrice
from ..util import get_float
from . import data, ledger


def month_start(d: date) -> date:
    return d.replace(day=1)


def _months(end: date, n: int) -> list[date]:
    out, m = [], month_start(end)
    for _ in range(n):
        out.insert(0, m)
        m = month_start(m - timedelta(days=1))
    return out


def basket(db: Session, end: date, months: int = 6) -> dict:
    """{'months': [...], 'index': [...], 'plate_cost': [...], 'top_movers': [...]}. Empty when there is no usage."""
    use = ledger.usage_by_day(db, end - timedelta(days=89), end)
    if use.empty:
        return {"months": [], "index": [], "plate_cost": [], "top_movers": []}
    weights = use.groupby("ingredient_id").used.sum().to_dict()
    ings = data.ingredients(db)
    ms = _months(end, months)
    first = ms[0]
    buys = data.purchases(db, first, end)
    markup = get_float(db, "mandi_markup", 1.35)
    paid = defaultdict(lambda: [0.0, 0.0])  # (ing, month) -> [qty, value]
    for r in buys.itertuples(index=False):
        if r.unit_price > 0:
            k = (r.ingredient_id, month_start(r.date))
            paid[k][0] += r.qty
            paid[k][1] += r.qty * r.unit_price
    mandi = defaultdict(list)
    for d, comm, modal in db.execute(select(MandiPrice.date, MandiPrice.commodity, MandiPrice.modal_price)
                                     .where(MandiPrice.date >= first, MandiPrice.date <= end)).all():
        mandi[(comm, month_start(d))].append(modal)

    prices: dict[int, list[float | None]] = {}
    for ing_id in weights:
        ing = ings.get(ing_id)
        if ing is None:
            continue
        row, last = [], None
        for m in ms:
            q, v = paid.get((ing_id, m), (0.0, 0.0))
            p = v / q if q > 0 else None
            if p is None and ing.mandi_commodity and mandi.get((ing.mandi_commodity, m)):
                vals = mandi[(ing.mandi_commodity, m)]
                p = sum(vals) / len(vals) / 100.0 * markup  # ₹/quintal -> ₹/kg, plus the trader's markup
            p = p if p is not None else last
            row.append(p)
            last = p
        # back-fill the first months with the first known price, so an ingredient doesn't jump in mid-way
        known = next((x for x in row if x is not None), None)
        if known is None:
            continue
        prices[ing_id] = [x if x is not None else known for x in row]
    if not prices:
        return {"months": ms, "index": [], "plate_cost": [], "top_movers": []}
    base = sum(weights[i] * prices[i][0] for i in prices)
    index = [round(sum(weights[i] * prices[i][k] for i in prices) / base * 100, 1) if base else 100.0 for k in range(len(ms))]

    # food cost of the average plate sold over the last 90 days, at each month's prices
    sold = data.sales(db, end - timedelta(days=89), end)
    recipes = data.recipe_units(db)
    plates = float(sold.qty.sum()) if not sold.empty else 0.0
    mix = sold.groupby("dish_id").qty.sum().to_dict() if not sold.empty else {}
    plate_cost = []
    for k in range(len(ms)):
        total = 0.0
        for dish_id, n in mix.items():
            for ing_id, units in recipes.get(dish_id, []):
                p = prices.get(ing_id, [ings[ing_id].price_per_unit] * len(ms))[k] if ing_id in ings else 0.0
                total += n * units * p
        plate_cost.append(round(total / plates, 2) if plates else 0.0)
    movers = []
    for i, row in prices.items():
        if row[-1] and row[0]:
            share = weights[i] * row[-1] / max(1e-9, sum(weights[j] * prices[j][-1] for j in prices))
            movers.append(dict(ingredient=ings[i].name, change=row[-1] / row[0] - 1, share=share,
                               contribution=share * (row[-1] / row[0] - 1)))
    movers.sort(key=lambda r: -abs(r["contribution"]))
    return {"months": ms, "index": index, "plate_cost": plate_cost, "top_movers": movers[:5]}
