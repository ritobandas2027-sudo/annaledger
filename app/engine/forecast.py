"""Demand forecast: portions per dish per meal slot.

Two models, both backtested on the cafe's own history:

* baseline: average of the same weekday over the last 4 weeks (what a good
  kitchen manager does in their head)
* model: gradient boosting (Poisson loss) on recent levels, weekday,
  office headcount, holidays, the week before a major festival, fasting
  periods, temperature, rain and air quality (AQI)

Local events (matches, bandhs, dry days, offers) are applied on top as a
multiplier learned per kind of event (engine/events.py).

The engine uses whichever had the lower error over the last 4 weeks, and gives
a low-high range from the errors it actually made in that backtest.
"""
import json
import math
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import Dish, Forecast
from ..util import get_setting, set_setting
from ..reference import MAJOR_FESTIVALS, PRE_FESTIVAL_DAYS, SEASONAL_AQI
from . import data
from . import events as event_engine

FEATURES = ["key_code", "dow", "headcount_pct", "is_holiday", "pre_festival", "is_fasting", "tmax", "rain_mm", "aqi",
            "sw_mean4", "lag7", "roll7", "roll28", "month"]
MIN_HISTORY_DAYS = 28
SOLD_OUT_UPLIFT = 1.05  # when everything cooked was sold, true demand was at least that


@dataclass
class Panel:
    keys: list  # [(dish_id, slot)]
    dates: pd.DatetimeIndex
    y: np.ndarray  # shape (n_keys, n_dates), NaN on closed days / no data
    cooked: np.ndarray
    cal: pd.DataFrame  # indexed by date
    wx: pd.DataFrame  # indexed by date
    start: date = field(default=None)

    def pos(self, d: date) -> int:
        return (d - self.start).days


def build_panel(db: Session, end: date, horizon_end: date | None = None) -> Panel | None:
    s = data.sales(db, end=end)
    if s.empty:
        return None
    dishes = {d.id: d for d in db.scalars(select(Dish).where(Dish.active.is_(True)))}
    s = s[s.dish_id.isin(dishes)]
    keys = sorted({(r.dish_id, r.slot) for r in s.itertuples(index=False)})
    start = s.date.min()
    last = horizon_end or end
    dates = pd.date_range(start, last, freq="D")
    n = len(dates)
    y = np.full((len(keys), n), np.nan)
    cooked = np.full((len(keys), n), np.nan)
    kidx = {k: i for i, k in enumerate(keys)}
    for r in s.itertuples(index=False):
        y[kidx[(r.dish_id, r.slot)], (r.date - start).days] = r.qty
    p = data.production(db, end=end)
    for r in p.itertuples(index=False):
        k = (r.dish_id, r.slot)
        if k in kidx and r.date >= start:
            cooked[kidx[k], (r.date - start).days] = r.cooked
    cal = data.calendar(db)
    cal = cal.set_index("date") if not cal.empty else pd.DataFrame()
    wx = data.weather(db)
    wx = wx.set_index("date") if not wx.empty else pd.DataFrame()
    # days with no calendar row: treat as open if there were sales
    panel = Panel(keys, dates, y, cooked, cal, wx, start)
    panel.festivals = sorted(d for d, name in (cal.holiday_name.items() if not cal.empty else [])
                             if any(f in str(name).lower() for f in MAJOR_FESTIVALS))
    return panel


def _pre_festival(panel: Panel, d: date) -> int:
    """1 in the week before a major festival (not on the day itself)."""
    for f in getattr(panel, "festivals", []):
        if 0 < (f - d).days <= PRE_FESTIVAL_DAYS:
            return 1
    return 0


def _cal(panel: Panel, d: date):
    if d in panel.cal.index:
        c = panel.cal.loc[d]
        return bool(c.office_open), float(c.headcount_pct), bool(c.is_holiday), bool(c.is_fasting), c.holiday_name, c.fasting_name
    return d.weekday() != 6, 100.0 if d.weekday() < 5 else 35.0, False, False, "", ""


def _wx(panel: Panel, d: date):
    """(max temperature, rain mm, US AQI) with monthly normals where a value is missing."""
    from ..reference import SEASONAL_WEATHER

    if d in panel.wx.index:
        w = panel.wx.loc[d]
        aqi = w.get("aqi") if hasattr(w, "get") else None
        aqi = float(aqi) if aqi is not None and not pd.isna(aqi) else float(SEASONAL_AQI[d.month])
        return float(w.tmax), float(w.rain_mm), aqi
    tmax, _tmin, p, mm = SEASONAL_WEATHER[d.month]
    return float(tmax), p * mm, float(SEASONAL_AQI[d.month])


def _nanmean(a):
    a = a[~np.isnan(a)]
    return float(a.mean()) if a.size else np.nan


def feature_row(panel: Panel, k: int, target: date, run: date) -> dict | None:
    """Features for predicting `target` using only data up to and including `run`."""
    t = panel.pos(target)
    r = panel.pos(run)
    if r < 0:
        return None
    series = panel.y[k]
    same_wd = [series[t - 7 * i] for i in range(1, 5) if 0 <= t - 7 * i <= r]
    sw = _nanmean(np.array(same_wd)) if same_wd else np.nan
    lag7 = series[t - 7] if 0 <= t - 7 <= r else np.nan
    roll7 = _nanmean(series[max(0, r - 6): r + 1])
    roll28 = _nanmean(series[max(0, r - 27): r + 1])
    if np.isnan(sw):
        sw = roll28
    if np.isnan(sw):
        return None
    is_open, hc, hol, fast, hol_name, fast_name = _cal(panel, target)
    tmax, rain, aqi = _wx(panel, target)
    return dict(key_code=k, dow=target.weekday(), headcount_pct=hc, is_holiday=int(hol), pre_festival=_pre_festival(panel, target),
                is_fasting=int(fast), tmax=tmax, rain_mm=rain, aqi=aqi, sw_mean4=sw, lag7=lag7 if not np.isnan(lag7) else sw,
                roll7=roll7 if not np.isnan(roll7) else sw, roll28=roll28 if not np.isnan(roll28) else sw,
                month=target.month, _open=is_open, _holiday_name=hol_name, _fasting_name=fast_name)


def training_set(panel: Panel, until: date) -> pd.DataFrame:
    rows = []
    last = min(panel.pos(until), panel.y.shape[1] - 1)
    for k in range(len(panel.keys)):
        for t in range(MIN_HISTORY_DAYS, last + 1):
            yv = panel.y[k, t]
            if np.isnan(yv):
                continue
            target = panel.start + timedelta(days=t)
            f = feature_row(panel, k, target, target - timedelta(days=1))
            if f is None or not f["_open"]:
                continue
            c = panel.cooked[k, t]
            if not np.isnan(c) and c > 0 and yv >= c:
                yv = yv * SOLD_OUT_UPLIFT
            f["y"] = yv
            rows.append(f)
    return pd.DataFrame(rows)


def train(df: pd.DataFrame):
    if len(df) < 50:
        return None
    m = HistGradientBoostingRegressor(loss="poisson", max_iter=250, learning_rate=0.06, max_leaf_nodes=24,
                                      min_samples_leaf=15, categorical_features=[0], random_state=0)
    m.fit(df[FEATURES].to_numpy(dtype=float), df["y"].to_numpy(dtype=float))
    return m


def backtest(db: Session, panel: Panel, end: date, weeks: int = 4) -> dict:
    """Weekly walk-forward over the last `weeks` weeks. Returns errors and per-key error quantiles."""
    recs = []
    for w in range(weeks, 0, -1):
        fold_start = end - timedelta(days=7 * w - 1)
        fold_end = fold_start + timedelta(days=6)
        model = train(training_set(panel, fold_start - timedelta(days=1)))
        for k in range(len(panel.keys)):
            for i in range(7):
                target = fold_start + timedelta(days=i)
                t = panel.pos(target)
                if t >= panel.y.shape[1] or np.isnan(panel.y[k, t]):
                    continue
                f = feature_row(panel, k, target, target - timedelta(days=1))
                if f is None or not f["_open"]:
                    continue
                pred = float(model.predict(np.array([[f[c] for c in FEATURES]], dtype=float))[0]) if model else f["sw_mean4"]
                recs.append(dict(key=k, date=target, actual=panel.y[k, t], model=pred, baseline=f["sw_mean4"],
                                 cafe=panel.cooked[k, t]))
        if fold_end >= end:
            break
    df = pd.DataFrame(recs)
    if df.empty:
        return {"n": 0}

    def wape(col):
        sub = df.dropna(subset=[col])
        return float((sub[col] - sub.actual).abs().sum() / max(1.0, sub.actual.sum()))

    res = {"n": int(len(df)), "wape_model": wape("model"), "wape_baseline": wape("baseline"),
           "wape_cafe": wape("cafe") if df.cafe.notna().any() else None,
           "from": str(df.date.min()), "to": str(df.date.max())}
    res["chosen"] = "model" if res["wape_model"] <= res["wape_baseline"] else "baseline"
    col = res["chosen"]
    ratio = (df.actual / df[col].clip(lower=1)).clip(0.2, 3)
    df["ratio"] = ratio
    q = {}
    for k, g in df.groupby("key"):
        if len(g) >= 8:
            q[str(k)] = [float(g.ratio.quantile(0.1)), float(g.ratio.quantile(0.9))]
    res["quantiles"] = q
    res["global_q"] = [float(ratio.quantile(0.1)), float(ratio.quantile(0.9))]
    # per-dish error for the insights screen
    per = []
    for k, g in df.groupby("key"):
        a = g.actual.sum()
        per.append(dict(dish_id=panel.keys[k][0], slot=panel.keys[k][1],
                        wape_model=float((g.model - g.actual).abs().sum() / max(1, a)),
                        wape_baseline=float((g.baseline - g.actual).abs().sum() / max(1, a)),
                        wape_cafe=float((g.cafe - g.actual).abs().sum() / max(1, a)) if g.cafe.notna().all() else None))
    res["per_key"] = per
    return res


def explain(f: dict, pred: float, panel: Panel, k: int, target: date, dish_name: str) -> list[str]:
    reasons = [f"Same weekday, last 4 weeks: {f['sw_mean4']:.0f}"]
    if f["_holiday_name"]:
        reasons.append(f"Holiday: {f['_holiday_name']}")
    past_hc = []
    for i in range(1, 5):
        is_open, hc, *_ = _cal(panel, target - timedelta(days=7 * i))
        if is_open:
            past_hc.append(hc)
    if past_hc and abs(f["headcount_pct"] - np.mean(past_hc)) >= 10:
        reasons.append(f"Office headcount {f['headcount_pct']:.0f}% (usually {np.mean(past_hc):.0f}%)")
    if f["is_fasting"]:
        reasons.append(f"Fasting period: {f['_fasting_name']}")
    if f.get("pre_festival"):
        reasons.append("Week before a major festival")
    if f.get("aqi", 0) >= 300:
        reasons.append(f"Very poor air expected (AQI {f['aqi']:.0f})")
    if f["rain_mm"] >= 5:
        reasons.append(f"Rain expected ({f['rain_mm']:.0f} mm)")
    if f["tmax"] <= 18 and "chai" in dish_name.lower():
        reasons.append(f"Cold day ({f['tmax']:.0f}°C max)")
    if f["roll28"] > 0:
        tr = f["roll7"] / f["roll28"] - 1
        if abs(tr) >= 0.08:
            reasons.append(f"{'Up' if tr > 0 else 'Down'} {abs(tr) * 100:.0f}% over the last week")
    if f["sw_mean4"] > 0:
        d = pred / f["sw_mean4"] - 1
        if abs(d) >= 0.05:
            reasons.append(f"Forecast is {abs(d) * 100:.0f}% {'above' if d > 0 else 'below'} the same-weekday average")
    return reasons


def run_forecast(db: Session, run_date: date, days: int = 7, store: bool = True) -> list[dict]:
    """Forecast run_date+1 .. run_date+days. Stores rows in `forecasts` and returns them."""
    horizon_end = run_date + timedelta(days=days)
    panel = build_panel(db, run_date, horizon_end)
    if panel is None:
        return []
    bt = backtest(db, panel, run_date)
    model = train(training_set(panel, run_date)) if bt.get("chosen", "model") == "model" else None
    bt_store = {k: v for k, v in bt.items() if k != "quantiles"}
    set_setting(db, "last_backtest", json.dumps(bt_store, default=str))
    names = data.dishes(db)
    effects = event_engine.learn(db, panel, run_date)
    set_setting(db, "last_event_effects", json.dumps(effects))
    day_events = event_engine.events_by_date(db, run_date + timedelta(days=1), horizon_end)
    out = []
    for k, (dish_id, slot) in enumerate(panel.keys):
        dish = names.get(dish_id)
        if dish is None or not dish.active or slot not in dish.slot_list:
            continue
        for h in range(1, days + 1):
            target = run_date + timedelta(days=h)
            f = feature_row(panel, k, target, run_date)
            if f is None:
                continue
            if not f["_open"]:
                pred, lo, hi, reasons = 0.0, 0.0, 0.0, [f"Cafe closed ({f['_holiday_name'] or 'office closed'})"]
            else:
                if model is not None:
                    pred = float(model.predict(np.array([[f[c] for c in FEATURES]], dtype=float))[0])
                else:
                    pred = f["sw_mean4"] * f["headcount_pct"] / 100.0 if f["headcount_pct"] < 60 else f["sw_mean4"]
                pred = max(0.0, pred)
                q = bt.get("quantiles", {}).get(str(k), bt.get("global_q", [0.85, 1.15]))
                widen = 1 + 0.04 * (h - 1)
                lo = pred * max(0.0, 1 - (1 - q[0]) * widen)
                hi = pred * (1 + (q[1] - 1) * widen)
                mult, ev_reasons = event_engine.adjustment(day_events.get(target, []), slot, effects)
                pred, lo, hi = pred * mult, lo * mult, hi * mult
                reasons = explain(f, pred, panel, k, target, dish.name) + ev_reasons
            rec = dict(run_date=run_date, target_date=target, slot=slot, dish_id=dish_id, predicted=round(pred, 1),
                       low=round(min(lo, pred), 1), high=round(max(hi, pred), 1), baseline=round(f["sw_mean4"], 1),
                       model="gbm-poisson" if model is not None else "same-weekday", reasons=reasons)
            out.append(rec)
    if store:
        db.execute(delete(Forecast).where(Forecast.run_date == run_date))
        for rec in out:
            db.add(Forecast(**rec))
        db.commit()
    return out


def backfill(db: Session, end: date, days: int = 28) -> int:
    """Create next-day forecasts for past days (walk-forward, retrained weekly) so accuracy can be tracked from day one."""
    panel = build_panel(db, end)
    if panel is None:
        return 0
    n = 0
    start = end - timedelta(days=days - 1)
    names = data.dishes(db)
    effects = event_engine.learn(db, panel, start - timedelta(days=1))  # no peeking at the days being backfilled
    day_events = event_engine.events_by_date(db, start, end)
    model, trained_until = None, None
    d = start
    while d <= end:
        run = d - timedelta(days=1)
        if trained_until is None or (run - trained_until).days >= 7:
            model = train(training_set(panel, run))
            trained_until = run
        db.execute(delete(Forecast).where(Forecast.run_date == run, Forecast.target_date == d))
        for k, (dish_id, slot) in enumerate(panel.keys):
            f = feature_row(panel, k, d, run)
            if f is None or not f["_open"]:
                continue
            pred = float(model.predict(np.array([[f[c] for c in FEATURES]], dtype=float))[0]) if model else f["sw_mean4"]
            mult, ev_reasons = event_engine.adjustment(day_events.get(d, []), slot, effects)
            pred *= mult
            dish = names[dish_id]
            db.add(Forecast(run_date=run, target_date=d, slot=slot, dish_id=dish_id, predicted=round(max(0, pred), 1),
                            low=round(pred * 0.85, 1), high=round(pred * 1.15, 1), baseline=round(f["sw_mean4"], 1),
                            model="gbm-poisson" if model else "same-weekday",
                            reasons=explain(f, pred, panel, k, d, dish.name) + ev_reasons))
            n += 1
        d += timedelta(days=1)
    db.commit()
    return n


def latest_backtest(db: Session) -> dict:
    try:
        return json.loads(get_setting(db, "last_backtest") or "{}")
    except json.JSONDecodeError:
        return {}
