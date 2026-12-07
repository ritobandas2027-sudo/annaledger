"""Forecast accuracy: next-day forecast vs actual sales, compared with the kitchen's own plan."""
from datetime import date, timedelta

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import BinEvent, Forecast
from . import data


def _next_day_forecasts(db: Session, start: date, end: date) -> pd.DataFrame:
    rows = db.execute(select(Forecast.run_date, Forecast.target_date, Forecast.slot, Forecast.dish_id,
                             Forecast.predicted, Forecast.baseline).where(
        Forecast.target_date >= start, Forecast.target_date <= end)).all()
    df = pd.DataFrame(rows, columns=["run_date", "date", "slot", "dish_id", "forecast", "baseline"])
    if df.empty:
        return df
    df = df[(pd.to_datetime(df.date) - pd.to_datetime(df.run_date)).dt.days == 1]
    return df.drop(columns=["run_date"])


def compare(db: Session, start: date, end: date) -> pd.DataFrame:
    """Rows per dish per day: forecast, baseline, kitchen plan (cooked), actual."""
    f = _next_day_forecasts(db, start, end)
    if f.empty:
        return pd.DataFrame()
    s = data.sales(db, start, end)
    p = data.production(db, start, end)
    m = f.merge(s[["date", "slot", "dish_id", "qty"]], on=["date", "slot", "dish_id"], how="inner")
    if not p.empty:
        m = m.merge(p, on=["date", "slot", "dish_id"], how="left")
    else:
        m["cooked"] = float("nan")
    m = m.groupby(["date", "dish_id"], as_index=False)[["forecast", "baseline", "cooked", "qty"]].sum(min_count=1)
    return m.rename(columns={"qty": "actual"})


def day_summary(db: Session, day: date) -> dict:
    m = compare(db, day, day)
    if m.empty:
        return dict(date=day, dishes=0, within10=0, wape=None, wape_cafe=None, rows=[])
    names = data.dishes(db)
    m["err"] = (m.forecast - m.actual) / m.actual.clip(lower=1)
    m["within10"] = m.err.abs() <= 0.10
    rows = [dict(dish=names[r.dish_id].name, forecast=r.forecast, actual=r.actual, cafe=r.cooked, err=r.err)
            for r in m.sort_values("err", key=lambda x: -x.abs()).itertuples(index=False)]
    return dict(date=day, dishes=len(m), within10=int(m.within10.sum()),
                wape=float((m.forecast - m.actual).abs().sum() / max(1, m.actual.sum())),
                wape_cafe=(float((m.cooked - m.actual).abs().sum() / max(1, m.actual.sum())) if m.cooked.notna().all() else None),
                rows=rows)


def series(db: Session, start: date, end: date) -> pd.DataFrame:
    m = compare(db, start, end)
    if m.empty:
        return m
    g = m.assign(abs_f=(m.forecast - m.actual).abs(), abs_c=(m.cooked - m.actual).abs(),
                 abs_b=(m.baseline - m.actual).abs())
    out = g.groupby("date").agg(actual=("actual", "sum"), abs_f=("abs_f", "sum"), abs_c=("abs_c", "sum"),
                                abs_b=("abs_b", "sum")).reset_index()
    out["wape"] = out.abs_f / out.actual.clip(lower=1)
    out["wape_cafe"] = out.abs_c / out.actual.clip(lower=1)
    out["wape_baseline"] = out.abs_b / out.actual.clip(lower=1)
    return out


def per_dish(db: Session, start: date, end: date) -> list[dict]:
    m = compare(db, start, end)
    if m.empty:
        return []
    names = data.dishes(db)
    out = []
    for dish_id, g in m.groupby("dish_id"):
        a = g.actual.sum()
        out.append(dict(dish=names[dish_id].name, actual=a,
                        wape=float((g.forecast - g.actual).abs().sum() / max(1, a)),
                        wape_cafe=float((g.cooked - g.actual).abs().sum() / max(1, a)) if g.cooked.notna().all() else None,
                        bias=float((g.forecast - g.actual).sum() / max(1, a))))
    return sorted(out, key=lambda r: -r["wape"])


def bin_recognition(db: Session, days: int = 14, today: date | None = None) -> dict:
    q = select(BinEvent).where(BinEvent.label_correct.is_not(None))
    rows = db.scalars(q).all()
    if not rows:
        return dict(reviewed=0, correct=0, share=None)
    correct = sum(1 for r in rows if r.label_correct)
    return dict(reviewed=len(rows), correct=correct, share=correct / len(rows))
