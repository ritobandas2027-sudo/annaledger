"""Realistic sample data for a corporate HungerBox-style cafe in Gurugram.

Generates ~180 days of history ending yesterday: menu, recipes, ingredients,
sales, what the kitchen cooked (its own plan), purchases, nightly stock counts,
mandi prices, weather, the office calendar and three weeks of smart-bin events.
All numbers are synthetic; replace them with the cafe's real exports via the
Data inbox.

Run:  python -m app.seed  [--days 180] [--reset]
"""
import argparse
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import numpy as np
from sqlalchemy import delete

from .collectors.holidays import build_calendar
from .db import Base, engine, init_db, session_scope
from .models import (
    BinDevice,
    BinEvent,
    LocalEvent,
    CalendarDay,
    Dish,
    Ingredient,
    MandiPrice,
    Production,
    Purchase,
    RecipeLine,
    Sale,
    StockCount,
    Weather,
)
from .reference import SEASONAL_AQI, SEASONAL_WEATHER, holiday_table
from .util import set_setting, to_purchase_units, today_ist
from . import config

# name: (category, unit, pack_size, base ₹/unit, mandi commodity, shelf_life_days)
INGREDIENTS = {
    "Basmati rice": ("grain", "kg", 25, 92, "rice", 365),
    "Wheat atta": ("grain", "kg", 10, 38, "wheat atta", 90),
    "Maida": ("grain", "kg", 10, 40, "maida", 90),
    "Poha": ("grain", "kg", 5, 55, None, 120),
    "Sooji": ("grain", "kg", 5, 45, None, 120),
    "Toor dal": ("pulse", "kg", 5, 150, "arhar dal", 180),
    "Urad dal (whole)": ("pulse", "kg", 5, 130, "urad dal", 180),
    "Rajma": ("pulse", "kg", 5, 140, None, 180),
    "Kabuli chana": ("pulse", "kg", 5, 115, "kabuli chana", 180),
    "Besan": ("pulse", "kg", 5, 95, None, 120),
    "Paneer": ("dairy", "kg", 1, 380, None, 3),
    "Milk": ("dairy", "l", 1, 62, None, 2),
    "Curd": ("dairy", "kg", 1, 70, None, 3),
    "Butter": ("dairy", "kg", 0.5, 520, None, 30),
    "Fresh cream": ("dairy", "l", 1, 220, None, 5),
    "Cooking oil": ("oil", "l", 15, 145, None, 180),
    "Ghee": ("oil", "kg", 1, 600, None, 180),
    "Onion": ("vegetable", "kg", 1, 35, "onion", 21),
    "Tomato": ("vegetable", "kg", 1, 30, "tomato", 5),
    "Potato": ("vegetable", "kg", 1, 24, "potato", 30),
    "Green peas": ("vegetable", "kg", 1, 80, "green peas", 4),
    "Capsicum": ("vegetable", "kg", 1, 60, "capsicum", 6),
    "Cauliflower": ("vegetable", "kg", 1, 40, "cauliflower", 4),
    "Ginger": ("vegetable", "kg", 1, 120, "ginger", 20),
    "Garlic": ("vegetable", "kg", 1, 160, "garlic", 30),
    "Green chilli": ("vegetable", "kg", 1, 60, "green chilli", 7),
    "Coriander leaves": ("vegetable", "kg", 1, 80, "coriander", 2),
    "Lemon": ("vegetable", "kg", 1, 90, "lemon", 12),
    "Bread": ("bakery", "pc", 20, 4, None, 3),
    "Pav": ("bakery", "pc", 12, 3, None, 2),
    "Tea leaves": ("beverage", "kg", 1, 450, None, 365),
    "Sugar": ("grocery", "kg", 5, 44, "sugar", 365),
    "Spice mix": ("grocery", "kg", 1, 400, None, 180),
}

# name: (category, slots, price ₹, cooked g per portion, batch kg, base demand per slot at 100% headcount, plate waste share, trend %/month)
DISHES = {
    "Poha": ("breakfast", "breakfast", 60, 200, 8, {"breakfast": 70}, 0.07, 0.0),
    "Aloo paratha with curd": ("breakfast", "breakfast", 80, 260, 10, {"breakfast": 85}, 0.09, 1.0),
    "Upma": ("breakfast", "breakfast", 55, 200, 8, {"breakfast": 35}, 0.12, -2.0),
    "Masala chai": ("beverage", "breakfast,snacks", 20, 150, 15, {"breakfast": 160, "snacks": 210}, 0.04, 0.0),
    "Dal makhani": ("main", "lunch", 110, 200, 15, {"lunch": 140}, 0.06, 0.5),
    "Rajma chawal": ("main", "lunch", 120, 400, 20, {"lunch": 95}, 0.10, -1.5),
    "Chole bhature": ("main", "lunch", 130, 350, 15, {"lunch": 80}, 0.08, 0.5),
    "Paneer butter masala": ("main", "lunch", 160, 200, 12, {"lunch": 90}, 0.05, 3.0),
    "Veg pulao": ("rice", "lunch", 100, 300, 15, {"lunch": 60}, 0.14, -1.0),
    "Jeera rice": ("rice", "lunch", 70, 250, 15, {"lunch": 110}, 0.13, 0.0),
    "Tawa roti (2 pc)": ("bread", "lunch", 30, 80, 6, {"lunch": 230}, 0.10, 0.0),
    "Mix veg": ("main", "lunch", 90, 180, 10, {"lunch": 55}, 0.15, -1.0),
    "Aloo gobi": ("main", "lunch", 90, 180, 10, {"lunch": 50}, 0.11, 0.0),
    "Samosa (2 pc)": ("snack", "snacks", 40, 150, 6, {"snacks": 120}, 0.05, 0.5),
    "Veg sandwich": ("snack", "snacks", 70, 180, 6, {"snacks": 75}, 0.06, 1.5),
    "Pav bhaji": ("snack", "snacks", 110, 350, 12, {"snacks": 60}, 0.08, 1.0),
}

# grams (ml, pieces) per portion: dish -> [(ingredient, qty, prep loss %)]
RECIPES = {
    "Poha": [("Poha", 70, 0), ("Onion", 30, 10), ("Potato", 25, 12), ("Green peas", 10, 0), ("Cooking oil", 8, 0),
             ("Green chilli", 3, 5), ("Coriander leaves", 3, 15), ("Lemon", 5, 30), ("Spice mix", 2, 0)],
    "Aloo paratha with curd": [("Wheat atta", 110, 0), ("Potato", 90, 12), ("Onion", 10, 10), ("Ghee", 10, 0),
                               ("Curd", 60, 0), ("Green chilli", 3, 5), ("Coriander leaves", 3, 15), ("Spice mix", 2, 0)],
    "Upma": [("Sooji", 70, 0), ("Onion", 25, 10), ("Green peas", 10, 0), ("Cooking oil", 8, 0), ("Ginger", 3, 10),
             ("Green chilli", 3, 5), ("Spice mix", 1, 0)],
    "Masala chai": [("Milk", 90, 0), ("Tea leaves", 3, 0), ("Sugar", 10, 0), ("Ginger", 2, 10)],
    "Dal makhani": [("Urad dal (whole)", 45, 0), ("Rajma", 8, 0), ("Tomato", 40, 8), ("Butter", 8, 0), ("Fresh cream", 12, 0),
                    ("Onion", 15, 10), ("Ginger", 3, 10), ("Garlic", 3, 15), ("Spice mix", 3, 0)],
    "Rajma chawal": [("Rajma", 55, 0), ("Basmati rice", 85, 0), ("Onion", 35, 10), ("Tomato", 45, 8), ("Cooking oil", 10, 0),
                     ("Ginger", 3, 10), ("Garlic", 3, 15), ("Spice mix", 3, 0), ("Coriander leaves", 2, 15)],
    "Chole bhature": [("Kabuli chana", 60, 0), ("Maida", 90, 0), ("Curd", 15, 0), ("Onion", 35, 10), ("Tomato", 40, 8),
                      ("Cooking oil", 30, 0), ("Ginger", 3, 10), ("Spice mix", 4, 0)],
    "Paneer butter masala": [("Paneer", 80, 2), ("Tomato", 70, 8), ("Butter", 10, 0), ("Fresh cream", 15, 0), ("Onion", 25, 10),
                             ("Capsicum", 10, 12), ("Ginger", 3, 10), ("Garlic", 3, 15), ("Spice mix", 3, 0)],
    "Veg pulao": [("Basmati rice", 100, 0), ("Green peas", 20, 0), ("Potato", 20, 12), ("Onion", 25, 10), ("Ghee", 8, 0),
                  ("Spice mix", 2, 0)],
    "Jeera rice": [("Basmati rice", 95, 0), ("Ghee", 6, 0), ("Spice mix", 1, 0)],
    "Tawa roti (2 pc)": [("Wheat atta", 70, 0), ("Ghee", 3, 0)],
    "Mix veg": [("Potato", 40, 12), ("Cauliflower", 40, 30), ("Capsicum", 20, 12), ("Green peas", 20, 0), ("Onion", 25, 10),
                ("Tomato", 30, 8), ("Cooking oil", 10, 0), ("Spice mix", 3, 0)],
    "Aloo gobi": [("Potato", 70, 12), ("Cauliflower", 80, 30), ("Onion", 20, 10), ("Tomato", 20, 8), ("Cooking oil", 10, 0),
                  ("Ginger", 3, 10), ("Spice mix", 3, 0), ("Coriander leaves", 2, 15)],
    "Samosa (2 pc)": [("Maida", 50, 0), ("Potato", 80, 12), ("Green peas", 10, 0), ("Cooking oil", 25, 0), ("Spice mix", 2, 0)],
    "Veg sandwich": [("Bread", 2, 0), ("Potato", 40, 12), ("Tomato", 25, 8), ("Onion", 15, 10), ("Capsicum", 10, 12),
                     ("Butter", 8, 0)],
    "Pav bhaji": [("Pav", 2, 0), ("Potato", 90, 12), ("Tomato", 60, 8), ("Green peas", 20, 0), ("Capsicum", 20, 12),
                  ("Onion", 30, 10), ("Butter", 15, 0), ("Spice mix", 4, 0), ("Lemon", 5, 30)],
}

DOW_FACTOR = {0: 1.0, 1: 1.04, 2: 1.05, 3: 1.0, 4: 0.92, 5: 1.0, 6: 1.0}  # on top of headcount
NON_VEG_FASTING_DROP = {"Paneer butter masala", "Chole bhature", "Rajma chawal", "Dal makhani", "Pav bhaji", "Samosa (2 pc)"}

# mandi base ₹/quintal and seasonal multipliers by month
MANDI_BASE = {
    "onion": (2400, {9: 1.3, 10: 1.45, 11: 1.35, 12: 1.15}),
    "tomato": (1900, {6: 1.4, 7: 1.8, 8: 1.5, 10: 1.3, 11: 1.5, 12: 1.2}),
    "potato": (1500, {10: 1.2, 11: 1.15, 1: 0.85, 2: 0.8, 3: 0.85}),
    "green peas": (5000, {12: 0.6, 1: 0.5, 2: 0.55, 6: 1.5, 7: 1.6}),
    "capsicum": (3500, {12: 0.9, 1: 0.85, 6: 1.3, 7: 1.4}),
    "cauliflower": (1800, {12: 0.6, 1: 0.55, 6: 1.6, 7: 1.8, 8: 1.7}),
    "ginger": (7000, {}), "garlic": (9000, {}), "green chilli": (3500, {7: 1.3, 8: 1.3}),
    "coriander": (4000, {6: 2.0, 7: 2.2, 8: 1.8, 12: 0.7}), "lemon": (5000, {4: 1.8, 5: 2.0, 6: 1.5}),
    "rice": (6500, {}), "wheat atta": (2800, {}), "maida": (3000, {}), "arhar dal": (11000, {}),
    "urad dal": (9500, {}), "kabuli chana": (8500, {}), "sugar": (3800, {}),
}
MARKETS = ["Gurgaon", "Azadpur"]
MANDI_MARKUP = 1.35  # cafe buys from a wholesaler at roughly mandi modal + 35%


def reset_db():
    Base.metadata.drop_all(engine)
    init_db()


def seed(days: int = 180, seed_value: int = 42):
    rng = np.random.default_rng(seed_value)
    today = today_ist()
    start = today - timedelta(days=days)
    end_hist = today - timedelta(days=1)

    with session_scope() as db:
        for k, v in config.DEFAULT_SETTINGS.items():
            set_setting(db, k, v)
        set_setting(db, "mandi_markup", MANDI_MARKUP)
        set_setting(db, "sample_data", "1")

        ings = {}
        for name, (cat, unit, pack, price, mandi, shelf) in INGREDIENTS.items():
            ing = Ingredient(name=name, category=cat, unit=unit, pack_size=pack, price_per_unit=price,
                             mandi_commodity=mandi, shelf_life_days=shelf)
            db.add(ing)
            ings[name] = ing
        dishes = {}
        for name, (cat, slots, price, portion, batch, *_rest) in DISHES.items():
            d = Dish(name=name, category=cat, slots=slots, price=price, portion_g=portion, batch_kg=batch)
            db.add(d)
            dishes[name] = d
        db.flush()
        for dname, lines in RECIPES.items():
            for iname, qty, loss in lines:
                db.add(RecipeLine(dish_id=dishes[dname].id, ingredient_id=ings[iname].id, qty_per_portion=qty, prep_loss_pct=loss))
        db.flush()

        # ---- calendar
        build_calendar(db, holiday_table(), start - timedelta(days=30), today + timedelta(days=60), "builtin")
        cal = {c.date: c for c in db.query(CalendarDay).all()}

        # ---- weather (history + 8-day "forecast")
        weather = {}
        temp_noise = 0.0
        for i in range((today + timedelta(days=8) - start).days):
            d = start + timedelta(days=i)
            tmax_n, tmin_n, p_rain, mm = SEASONAL_WEATHER[d.month]
            temp_noise = 0.7 * temp_noise + rng.normal(0, 1.3)
            rain = float(rng.gamma(2, mm / 2)) if rng.random() < p_rain else 0.0
            tmax = tmax_n + temp_noise - (3 if rain > 5 else 0)
            aqi = SEASONAL_AQI[d.month] * math.exp(rng.normal(0, 0.25)) * (0.7 if rain > 5 else 1.0)
            w = Weather(date=d, tmax=round(tmax, 1), tmin=round(tmin_n + temp_noise * 0.6, 1), rain_mm=round(rain, 1),
                        aqi=round(min(500.0, aqi)), source="sample", is_forecast=d >= today)
            db.add(w)
            weather[d] = w

        # ---- mandi prices (random walk around seasonal level); recent tomato spike
        mandi_today = {}
        for comm, (base, season) in MANDI_BASE.items():
            walk = 0.0
            for i in range(days + 1):
                d = start + timedelta(days=i)
                if d > end_hist:
                    break
                walk = 0.9 * walk + rng.normal(0, 0.03)
                level = base * season.get(d.month, 1.0) * math.exp(walk)
                if comm == "tomato" and (end_hist - d).days < 4:
                    level *= 1.55 + 0.08 * (4 - (end_hist - d).days)  # spike in the last few days
                for m_i, market in enumerate(MARKETS):
                    if d.weekday() == 6 and market == "Gurgaon":
                        continue  # small mandi closed on Sundays
                    modal = level * (1.0 if m_i == 0 else 0.96) * (1 + rng.normal(0, 0.02))
                    db.add(MandiPrice(date=d, market=market, commodity=comm, min_price=round(modal * 0.85),
                                      max_price=round(modal * 1.15), modal_price=round(modal), source="sample"))
                    if m_i == 0 or market not in mandi_today:
                        mandi_today.setdefault(comm, {})[d] = modal

        # ---- local events: India's T20 matches (evening; people leave early or eat at their desks) and one coming up
        open_days = [start + timedelta(days=i) for i in range(35, days) if cal[start + timedelta(days=i)].office_open
                     and (start + timedelta(days=i)).weekday() < 5]
        match_days = sorted(rng.choice(len(open_days), size=min(6, len(open_days)), replace=False))
        opponents = ["Australia", "England", "South Africa", "New Zealand", "Pakistan", "Sri Lanka"]
        for k, idx in enumerate(match_days):
            db.add(LocalEvent(date=open_days[int(idx)], name=f"India vs {opponents[k]} (T20)", kind="cricket", source="sample"))
        nxt = today + timedelta(days=1)
        while not cal.get(nxt) or not cal[nxt].office_open or nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        db.add(LocalEvent(date=nxt, name="India vs West Indies (T20)", kind="cricket", source="sample"))
        match_set = {open_days[int(i)] for i in match_days}

        # ---- demand, the kitchen's own production plan, sales
        sold_hist = defaultdict(dict)  # (dish, slot) -> {date: sold}
        cooked = defaultdict(float)  # (date, dish) -> portions cooked (all slots)
        sold_total = defaultdict(float)
        for i in range(days):
            d = start + timedelta(days=i)
            c = cal[d]
            if not c.office_open:
                continue
            w = weather[d]
            for dname, (cat, slots, price, portion, batch, base, plate_share, trend) in DISHES.items():
                for slot in slots.split(","):
                    mu = base[slot] * c.headcount_pct / 100.0 * DOW_FACTOR[d.weekday()]
                    mu *= 1 + trend / 100.0 * (i - days) / 30.0  # trend, anchored at today
                    if c.is_fasting and "Navratri" in c.fasting_name and dname in NON_VEG_FASTING_DROP:
                        mu *= 0.8
                    if w.rain_mm > 5:
                        mu *= 1.25 if (dname in ("Masala chai", "Samosa (2 pc)", "Pav bhaji")) else 0.95
                    if dname == "Masala chai":
                        mu *= 1 + max(0.0, 25 - w.tmax) * 0.02  # cold days sell more chai
                    if dname == "Veg sandwich":
                        mu *= 1 + max(0.0, w.tmax - 30) * 0.015
                    if c.is_holiday and c.office_open:
                        mu *= 0.9
                    if d in match_set:
                        mu *= 0.88  # match day: fewer stay for snacks and lunch
                    if w.aqi and w.aqi >= 300:
                        mu *= 0.93  # smog: more people work from home
                    demand = max(0.0, rng.normal(mu, 2 + 0.09 * mu))
                    # kitchen's own plan: same weekday last week x 1.18, rounded up to 10
                    last = sold_hist[(dname, slot)].get(d - timedelta(days=7))
                    if last is None:
                        last = mu
                    plan = math.ceil(last * 1.18 / 10.0) * 10 if last > 0 else 0
                    plan = max(plan, 10)
                    sold = round(min(demand, plan))
                    sold_hist[(dname, slot)][d] = sold
                    db.add(Sale(date=d, slot=slot, dish_id=dishes[dname].id, qty=sold, price=price, source="sample"))
                    db.add(Production(date=d, slot=slot, dish_id=dishes[dname].id, cooked=plan, source="sample"))
                    cooked[(d, dname)] += plan
                    sold_total[(d, dname)] += sold

        # ---- ingredients: usage, purchases (kitchen habit), spoilage, nightly counts (last 60 days)
        inv_start = today - timedelta(days=60)
        usage = defaultdict(float)  # (date, ingredient) -> purchase units
        for (d, dname), portions in cooked.items():
            for iname, qty, loss in RECIPES[dname]:
                ing = ings[iname]
                usage[(d, iname)] += to_purchase_units(qty * portions * (1 + loss / 100.0), ing.unit)
        stock = {}
        for iname, ing in ings.items():
            avg_use = np.mean([usage.get((inv_start - timedelta(days=k), iname), 0.0) for k in range(1, 8)])
            stock[iname] = avg_use * (2 if ing.shelf_life_days < 10 else 6)
        suppliers = {"vegetable": "Sharma Sabzi Wholesale", "dairy": "Gurgaon Dairy Fresh", "bakery": "Modern Bakers",
                     "grain": "Metro Cash & Carry", "pulse": "Metro Cash & Carry", "oil": "Metro Cash & Carry",
                     "grocery": "Metro Cash & Carry", "beverage": "Metro Cash & Carry"}
        for i in range(60):
            d = inv_start + timedelta(days=i)
            c = cal[d]
            for iname, ing in ings.items():
                use_today = usage.get((d, iname), 0.0)
                # kitchen buys perishables daily (1.25x of the same weekday last week) and dry goods weekly on Mondays
                buy = 0.0
                if c.office_open:
                    if ing.shelf_life_days <= 7:
                        ref = usage.get((d - timedelta(days=7), iname), use_today) or use_today
                        want = ref * 1.25
                        buy = max(0.0, want - stock[iname] * 0.5)
                    elif d.weekday() == 0 or stock[iname] < use_today * 2:
                        wk = sum(usage.get((d - timedelta(days=k), iname), 0.0) for k in range(1, 8))
                        buy = max(0.0, wk * 1.15 - stock[iname])
                if buy > 0:
                    packs = math.ceil(buy / ing.pack_size)
                    qty = packs * ing.pack_size
                    if ing.mandi_commodity and ing.mandi_commodity in mandi_today:
                        series = mandi_today[ing.mandi_commodity]
                        md = max((k for k in series if k <= d), default=None)
                        unit_price = series[md] / 100.0 * MANDI_MARKUP if md else ing.price_per_unit
                    else:
                        unit_price = ing.price_per_unit * (1 + rng.normal(0, 0.03))
                    db.add(Purchase(date=d, ingredient_id=ing.id, raw_name=iname, qty=round(qty, 2),
                                    unit_price=round(unit_price, 2), supplier=suppliers[ing.category],
                                    status="confirmed", source="sample"))
                    stock[iname] += qty
                    ing.price_per_unit = round(unit_price, 2)
                stock[iname] -= use_today
                # spoilage and handling loss: higher for short shelf-life items
                spoil_rate = 0.12 if ing.shelf_life_days <= 3 else 0.05 if ing.shelf_life_days <= 7 else 0.004
                stock[iname] = max(0.0, stock[iname] * (1 - spoil_rate * rng.uniform(0.5, 1.5)))
                counted = max(0.0, stock[iname] * (1 + rng.normal(0, 0.02)))
                db.add(StockCount(date=d, ingredient_id=ing.id, qty=round(counted, 2), source="sample"))

        # ---- smart bin events, last 21 days
        bin_start = today - timedelta(days=21)
        dish_names = list(DISHES)
        n_ev = 0
        for b, loc in (("BIN-01", "Dish return counter"), ("BIN-02", "Kitchen prep area")):
            db.add(BinDevice(bin_id=b, last_seen=datetime.now(timezone.utc).replace(tzinfo=None), battery_pct=float(rng.uniform(60, 95)),
                             firmware_version="0.9.2", location=loc,
                             last_event_at=datetime.combine(today - timedelta(days=1), datetime.min.time()).replace(hour=17)))
        for i in range(21):
            d = bin_start + timedelta(days=i)
            if not cal[d].office_open:
                continue
            for dname, (cat, slots, price, portion, batch, base, plate_share, trend) in DISHES.items():
                sold = sold_total.get((d, dname), 0)
                if sold <= 0:
                    continue
                plate_g = sold * portion * plate_share * rng.uniform(0.8, 1.2)
                kitchen_g = max(0.0, cooked[(d, dname)] - sold) * portion * 0.6
                for source, total in (("plate", plate_g), ("kitchen", kitchen_g), ("washing", plate_g * 0.06)):
                    remaining = total
                    while remaining > 50:
                        g = min(remaining, rng.uniform(300, 900) if source == "plate" else rng.uniform(1500, 4000))
                        remaining -= g
                        slot = DISHES[dname][1].split(",")[0]
                        hour = {"breakfast": 9, "lunch": 14, "snacks": 17}[slot]
                        ts = datetime.combine(d, datetime.min.time()) + timedelta(hours=hour, minutes=int(rng.integers(0, 90)))
                        correct = rng.random() < 0.9
                        guess = dname if correct else str(rng.choice(dish_names))
                        if source == "washing":
                            guess, correct = "unknown or mixed", None
                        reviewed = bool((today - d).days > 3 and rng.random() < 0.5)
                        before = float(rng.uniform(2000, 15000))
                        n_ev += 1
                        db.add(BinEvent(event_id=f"sample-{n_ev}", bin_id="BIN-01" if source == "plate" else "BIN-02", ts=ts,
                                        weight_before_g=round(before), weight_after_g=round(before + g), source=source,
                                        dish_id=dishes[dname].id if source != "washing" else None,
                                        dish_guess=guess, confidence=round(float(rng.uniform(0.55, 0.98)), 2),
                                        reviewed=reviewed, label_correct=(correct if reviewed else None),
                                        media=[], firmware_version="0.9.2"))
    return {"days": days, "start": str(start), "end": str(end_hist)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--reset", action="store_true", help="drop all tables first")
    ap.add_argument("--no-backfill", action="store_true")
    args = ap.parse_args()
    if args.reset:
        reset_db()
    else:
        init_db()
    info = seed(args.days)
    print(f"Seeded sample cafe: {info}")
    if not args.no_backfill:
        from .pipeline import backfill_forecasts, nightly_run

        with session_scope() as db:
            n = backfill_forecasts(db, days=28)
            print(f"Backfilled {n} past forecasts for accuracy tracking")
        with session_scope() as db:
            res = nightly_run(db, refresh_sources=False, send=False)
            print(f"Built plan for {res['target_date']}: {res['plan_lines']} dishes, {res['buy_lines']} ingredients to buy")


if __name__ == "__main__":
    main()
