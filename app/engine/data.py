"""Loads ledger data into pandas frames for the engine."""
from datetime import date

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import CalendarDay, Dish, Ingredient, Production, Purchase, RecipeLine, Sale, StockCount, Weather
from ..util import to_purchase_units


def _frame(db: Session, stmt, cols):
    rows = db.execute(stmt).all()
    return pd.DataFrame(rows, columns=cols)


def sales(db: Session, start: date | None = None, end: date | None = None) -> pd.DataFrame:
    q = select(Sale.date, Sale.slot, Sale.dish_id, Sale.qty, Sale.price)
    if start:
        q = q.where(Sale.date >= start)
    if end:
        q = q.where(Sale.date <= end)
    return _frame(db, q, ["date", "slot", "dish_id", "qty", "price"])


def production(db: Session, start: date | None = None, end: date | None = None) -> pd.DataFrame:
    q = select(Production.date, Production.slot, Production.dish_id, Production.cooked)
    if start:
        q = q.where(Production.date >= start)
    if end:
        q = q.where(Production.date <= end)
    return _frame(db, q, ["date", "slot", "dish_id", "cooked"])


def purchases(db: Session, start: date | None = None, end: date | None = None) -> pd.DataFrame:
    q = select(Purchase.date, Purchase.ingredient_id, Purchase.qty, Purchase.unit_price).where(
        Purchase.status == "confirmed", Purchase.ingredient_id.is_not(None))
    if start:
        q = q.where(Purchase.date >= start)
    if end:
        q = q.where(Purchase.date <= end)
    return _frame(db, q, ["date", "ingredient_id", "qty", "unit_price"])


def stock_counts(db: Session, start: date | None = None, end: date | None = None) -> pd.DataFrame:
    q = select(StockCount.date, StockCount.ingredient_id, StockCount.qty)
    if start:
        q = q.where(StockCount.date >= start)
    if end:
        q = q.where(StockCount.date <= end)
    return _frame(db, q, ["date", "ingredient_id", "qty"])


def calendar(db: Session) -> pd.DataFrame:
    rows = db.scalars(select(CalendarDay)).all()
    return pd.DataFrame([dict(date=r.date, office_open=r.office_open, headcount_pct=r.headcount_pct,
                              is_holiday=r.is_holiday, holiday_name=r.holiday_name, is_fasting=r.is_fasting,
                              fasting_name=r.fasting_name) for r in rows])


def weather(db: Session) -> pd.DataFrame:
    rows = db.scalars(select(Weather)).all()
    return pd.DataFrame([dict(date=r.date, tmax=r.tmax, tmin=r.tmin, rain_mm=r.rain_mm, aqi=r.aqi) for r in rows])


def recipe_units(db: Session) -> dict[int, list[tuple[int, float]]]:
    """dish_id -> [(ingredient_id, purchase units per portion incl. prep loss)]"""
    out: dict[int, list] = {}
    for rl in db.scalars(select(RecipeLine)).all():
        units = to_purchase_units(rl.qty_per_portion * (1 + rl.prep_loss_pct / 100.0), rl.ingredient.unit)
        out.setdefault(rl.dish_id, []).append((rl.ingredient_id, units))
    return out


def food_cost(db: Session) -> dict[int, float]:
    """₹ of ingredients per portion, at last paid prices."""
    prices = {i.id: i.price_per_unit for i in db.scalars(select(Ingredient)).all()}
    return {d: sum(u * prices.get(i, 0.0) for i, u in lines) for d, lines in recipe_units(db).items()}


def dishes(db: Session) -> dict[int, Dish]:
    return {d.id: d for d in db.scalars(select(Dish)).all()}


def ingredients(db: Session) -> dict[int, Ingredient]:
    return {i.id: i for i in db.scalars(select(Ingredient)).all()}


def last_trading_day(db: Session, on_or_before: date) -> date | None:
    """Latest day with sales on or before the given day (skips Sundays and holidays)."""
    from sqlalchemy import func

    return db.scalar(select(func.max(Sale.date)).where(Sale.date <= on_or_before))
