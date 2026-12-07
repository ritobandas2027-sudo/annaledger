"""AnnaLedger web app and API.

    uvicorn app.main:app --reload

On first start with an empty database it loads the sample cafe (set
AUTO_SEED=0 to start empty).
"""
import io
import json
import logging
import os

import pandas as pd
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import bills, collectors, config, ingest, whatsapp
from .collectors.holidays import WEEKDAY_HEADCOUNT
from .db import get_db, init_db, session_scope
from .engine import accuracy, data, forecast, ledger, recommend
from .engine import plan as plan_engine
from .engine import waste as waste_engine
from .models import (
    Alert, Bill, BinEvent, CalendarDay, Dish, Forecast, Ingredient, MandiPrice, Outbox, Plan, Purchase,
    RecipeLine, SourceRun, StockCount, Upload, Weather, SLOTS, WASTE_SOURCES,
)
from .pipeline import nightly_run
from .reference import season_for
from .util import all_settings, get_setting, inr, set_setting, today_ist

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("annaledger")
HERE = os.path.dirname(__file__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with session_scope() as db:
        empty = db.scalar(select(func.count()).select_from(Dish)) == 0
    if empty and os.getenv("AUTO_SEED", "1") == "1":
        log.info("Empty database: loading the sample cafe (about 15 seconds)")
        from .seed import seed

        seed()
        with session_scope() as db:
            forecast.backfill(db, today_ist() - timedelta(days=1), 28)
        with session_scope() as db:
            nightly_run(db, refresh_sources=False, send=False)
    if config.SCHEDULER_ENABLED:
        from . import scheduler

        scheduler.start()
    yield


app = FastAPI(title="AnnaLedger", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))
templates.env.filters["inr"] = inr
templates.env.filters["num"] = lambda x, d=0: "–" if x is None else f"{x:,.{d}f}"
templates.env.filters["pct"] = lambda x, d=0: "–" if x is None else f"{x * 100:.{d}f}%"
templates.env.filters["dmy"] = lambda d: d.strftime("%a %d %b") if d else ""


def render(request: Request, name: str, db: Session, **ctx):
    ctx.update(request=request, kitchen=get_setting(db, "kitchen_name"), today=today_ist(),
               sample=get_setting(db, "sample_data") == "1", path=request.url.path,
               open_alerts=db.scalar(select(func.count()).select_from(Alert).where(Alert.resolved.is_(False))))
    return templates.TemplateResponse(request, name, ctx)


def back(url: str, msg: str = ""):
    sep = "&" if "?" in url else "?"
    return RedirectResponse(url + (f"{sep}msg={msg}" if msg else ""), status_code=303)


def run_date() -> date:
    return today_ist()


def current_plan(db: Session, target: date | None = None) -> Plan | None:
    if target:
        return db.scalars(select(Plan).where(Plan.target_date == target)).first()
    t = today_ist() + timedelta(days=1)
    return db.scalars(select(Plan).where(Plan.target_date == t)).first() or db.scalars(
        select(Plan).order_by(Plan.target_date.desc())).first()


# ------------------------------------------------------------------ Today
@app.get("/", response_class=HTMLResponse)
def today_page(request: Request, db: Session = Depends(get_db)):
    plan = current_plan(db)
    yday = data.last_trading_day(db, today_ist())
    w = waste_engine.report(db, yday) if yday else None
    acc = accuracy.day_summary(db, yday) if yday else None
    acc_series = accuracy.series(db, today_ist() - timedelta(days=28), today_ist())
    bt = forecast.latest_backtest(db)
    alerts = db.scalars(select(Alert).where(Alert.resolved.is_(False)).order_by(Alert.created_at.desc()).limit(8)).all()
    msg = db.scalars(select(Outbox).where(Outbox.direction == "out").order_by(Outbox.created_at.desc()).limit(1)).first()
    preview = whatsapp.render_plan_message(db, plan) if plan else ""
    buy_total = sum(b.cost for b in plan.buy_lines if b.to_buy > 0) if plan else 0
    portions = sum(l.final for l in plan.lines) if plan else 0
    cal = db.get(CalendarDay, plan.target_date) if plan else None
    wx = db.get(Weather, plan.target_date) if plan else None
    chart = dict(labels=[d.strftime("%d %b") for d in acc_series.date] if not acc_series.empty else [],
                 ours=[round(x * 100, 1) for x in acc_series.wape] if not acc_series.empty else [],
                 cafe=[round(x * 100, 1) for x in acc_series.wape_cafe] if not acc_series.empty else [])
    return render(request, "today.html", db, plan=plan, waste=w, yday=yday, acc=acc, bt=bt, alerts=alerts,
                  last_msg=msg, preview=preview, buy_total=buy_total, portions=portions, cal=cal, wx=wx,
                  chart=json.dumps(chart), season=season_for(plan.target_date) if plan else "")


@app.post("/run")
def run_now(refresh: str = Form("0"), db: Session = Depends(get_db)):
    res = nightly_run(db, refresh_sources=refresh == "1", send=False)
    return back("/", f"Plan rebuilt for {res['target_date']}")


@app.post("/send")
def send_now(db: Session = Depends(get_db)):
    plan = current_plan(db)
    if plan is None:
        return back("/", "No plan yet")
    m = whatsapp.send(db, whatsapp.render_plan_message(db, plan), plan)
    return back("/", f"Message {m.status}" + ("" if m.to else " (no manager phone set, logged only)"))


@app.post("/alerts/{alert_id}/resolve")
def resolve_alert(alert_id: int, db: Session = Depends(get_db)):
    a = db.get(Alert, alert_id)
    if a:
        a.resolved = True
        db.commit()
    return back("/")


# ------------------------------------------------------------------ Plan
@app.get("/plan", response_class=HTMLResponse)
def plan_page(request: Request, d: str | None = None, db: Session = Depends(get_db)):
    plan = current_plan(db, date.fromisoformat(d) if d else None)
    plans = db.scalars(select(Plan).order_by(Plan.target_date.desc()).limit(10)).all()
    week = []
    if plan:
        run = db.scalar(select(func.max(Forecast.run_date)))
        rows = db.execute(select(Forecast.target_date, func.sum(Forecast.predicted)).where(Forecast.run_date == run)
                          .group_by(Forecast.target_date).order_by(Forecast.target_date)).all()
        week = [dict(d=r[0], total=r[1]) for r in rows]
    by_slot = {s: sorted([l for l in plan.lines if l.slot == s], key=lambda x: -x.final) for s in SLOTS} if plan else {}
    return render(request, "plan.html", db, plan=plan, plans=plans, by_slot=by_slot, week=week,
                  approver=get_setting(db, "approver_role"))


@app.post("/plan/{plan_id}/line/{line_id}")
def plan_edit(plan_id: int, line_id: int, final: int = Form(...), db: Session = Depends(get_db)):
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(404)
    plan_engine.edit_line(db, plan, line_id, final, run_date())
    return back(f"/plan?d={plan.target_date}")


@app.post("/plan/{plan_id}/approve")
def plan_approve(plan_id: int, who: str = Form(""), db: Session = Depends(get_db)):
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(404)
    plan_engine.approve(db, plan, who or get_setting(db, "approver_role"))
    return back(f"/plan?d={plan.target_date}", "Plan approved")


@app.post("/plan/{plan_id}/reset")
def plan_reset(plan_id: int, db: Session = Depends(get_db)):
    plan = db.get(Plan, plan_id)
    for l in plan.lines:
        l.final, l.edited = l.suggested, False
    plan.status = "draft"
    db.flush()
    plan_engine.build_buy_list(db, plan, run_date())
    db.commit()
    return back(f"/plan?d={plan.target_date}", "Edits cleared")


# ------------------------------------------------------------------ Buy list
@app.get("/buy", response_class=HTMLResponse)
def buy_page(request: Request, d: str | None = None, db: Session = Depends(get_db)):
    plan = current_plan(db, date.fromisoformat(d) if d else None)
    lines = sorted(plan.buy_lines, key=lambda b: (b.to_buy <= 0, -b.cost)) if plan else []
    savings = 0.0
    for b in lines:
        if b.naive_buy > b.to_buy:
            savings += (b.naive_buy - b.to_buy) * b.unit_price
    return render(request, "buy.html", db, plan=plan, lines=lines, total=sum(b.cost for b in lines), savings=savings,
                  share=buy_text(plan) if plan else "")


def buy_text(plan: Plan) -> str:
    rows = [f"Order for {plan.target_date:%a %d %b} ({get_setting_cached('kitchen_name')})"]
    by_supplier = {}
    for b in plan.buy_lines:
        if b.to_buy > 0:
            by_supplier.setdefault(b.ingredient.category, []).append(b)
    for cat, items in sorted(by_supplier.items()):
        rows.append(f"\n{cat.title()}")
        for b in items:
            rows.append(f"- {b.ingredient.name}: {b.to_buy:g} {b.ingredient.unit}")
    return "\n".join(rows)


def get_setting_cached(key):
    with session_scope() as db:
        return get_setting(db, key)


@app.get("/buy.txt", response_class=PlainTextResponse)
def buy_txt(db: Session = Depends(get_db)):
    plan = current_plan(db)
    return buy_text(plan) if plan else "No plan yet"


# ------------------------------------------------------------------ Inventory
@app.get("/inventory", response_class=HTMLResponse)
def inventory_page(request: Request, db: Session = Depends(get_db)):
    end = today_ist() - timedelta(days=1)
    start = end - timedelta(days=13)
    led = ledger.ingredient_ledger(db, start, end)
    ings = data.ingredients(db)
    rows = []
    if not led.empty:
        for ing_id, g in led.groupby("ingredient_id"):
            ing = ings[ing_id]
            last = g.sort_values("date").iloc[-1]
            gap = g.gap.clip(lower=0).sum()
            bought = g.bought.sum()
            counted = last.counted if pd.notna(last.counted) else None
            rows.append(dict(ing=ing, stock=counted if counted is not None else max(0.0, last.expected),
                             counted_on=last.date if counted is not None else None, bought=bought, used=g.used.sum(),
                             gap=gap, gap_value=gap * ing.price_per_unit, gap_share=(gap / bought if bought else 0)))
    rows.sort(key=lambda r: -r["gap_value"])
    daily = led.groupby("date").gap_value.sum().reset_index() if not led.empty else None
    chart = dict(labels=[d.strftime("%d %b") for d in daily.date] if daily is not None else [],
                 values=[round(max(0, v or 0)) for v in daily.gap_value] if daily is not None else [])
    return render(request, "inventory.html", db, rows=rows, start=start, end=end, chart=json.dumps(chart),
                  ingredients=sorted(ings.values(), key=lambda i: (i.category, i.name)))


@app.post("/inventory/count")
async def inventory_count(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    d = date.fromisoformat(form.get("date") or str(today_ist()))
    n = 0
    for k, v in form.items():
        if k.startswith("qty_") and str(v).strip() != "":
            ing_id = int(k[4:])
            row = db.scalars(select(StockCount).where(StockCount.date == d, StockCount.ingredient_id == ing_id)).first()
            if row is None:
                db.add(StockCount(date=d, ingredient_id=ing_id, qty=float(v), source="count"))
            else:
                row.qty, row.source = float(v), "count"
            n += 1
    db.commit()
    return back("/inventory", f"Saved {n} counts for {d:%d %b}")


# ------------------------------------------------------------------ Waste
@app.get("/waste", response_class=HTMLResponse)
def waste_page(request: Request, d: str | None = None, db: Session = Depends(get_db)):
    day = date.fromisoformat(d) if d else data.last_trading_day(db, today_ist())
    rep = waste_engine.report(db, day) if day else None
    end = today_ist() - timedelta(days=1)
    ser = waste_engine.daily_series(db, end - timedelta(days=27), end)
    chart = dict(labels=[x.strftime("%d %b") for x in ser.date], unsold=[round(v) for v in ser.unsold_value],
                 inventory=[round(v) for v in ser.inventory_value],
                 plate=[round(v, 1) for v in ser.bin_plate_kg], kitchen=[round(v, 1) for v in ser.bin_kitchen_kg],
                 washing=[round(v, 1) for v in ser.bin_washing_kg])
    month = dict(unsold=ser.unsold_value.sum(), inventory=ser.inventory_value.sum(),
                 bin_kg=(ser.bin_plate_kg + ser.bin_kitchen_kg + ser.bin_washing_kg).sum())
    clips = db.scalars(select(BinEvent).order_by(BinEvent.ts.desc()).limit(12)).all()
    return render(request, "waste.html", db, rep=rep, day=day, chart=json.dumps(chart), month=month, clips=clips)


# ------------------------------------------------------------------ Insights
@app.get("/insights", response_class=HTMLResponse)
def insights_page(request: Request, db: Session = Depends(get_db)):
    t = today_ist()
    recs = recommend.recommendations(db, t)
    per = accuracy.per_dish(db, t - timedelta(days=28), t)
    bt = forecast.latest_backtest(db)
    names = data.dishes(db)
    for r in bt.get("per_key", []):
        r["dish"] = names[r["dish_id"]].name if r["dish_id"] in names else r["dish_id"]
    s = data.sales(db, t - timedelta(days=56), t)
    trend = []
    if not s.empty:
        s["week"] = s.date.apply(lambda x: x - timedelta(days=x.weekday()))
        wk = s.groupby(["dish_id", "week"]).qty.sum().unstack(fill_value=0)
        weeks = sorted(wk.columns)
        for dish_id, row in wk.iterrows():
            vals = [row[w] for w in weeks]
            ch = (vals[-2] / vals[-6] - 1) if len(vals) >= 6 and vals[-6] else None
            trend.append(dict(dish=names[dish_id].name, vals=vals, change=ch))
        trend.sort(key=lambda r: -(r["change"] or 0))
    mandi = []
    for ing in db.scalars(select(Ingredient).where(Ingredient.mandi_commodity.is_not(None)).order_by(Ingredient.name)):
        from .collectors.mandi import latest_price, price_change

        p, pd_ = latest_price(db, ing.mandi_commodity)
        mandi.append(dict(name=ing.name, commodity=ing.mandi_commodity, price=p, date=pd_,
                          change=price_change(db, ing.mandi_commodity)))
    mandi.sort(key=lambda r: -(r["change"] or 0))
    bin_acc = accuracy.bin_recognition(db)
    return render(request, "insights.html", db, recs=recs, per=per, bt=bt, trend=trend, mandi=mandi, bin_acc=bin_acc)


# ------------------------------------------------------------------ Menu and recipes
@app.get("/menu", response_class=HTMLResponse)
def menu_page(request: Request, dish: int | None = None, db: Session = Depends(get_db)):
    dishes = db.scalars(select(Dish).order_by(Dish.category, Dish.name)).all()
    cost = data.food_cost(db)
    sel = db.get(Dish, dish) if dish is not None else (dishes[0] if dishes else None)
    ings = db.scalars(select(Ingredient).order_by(Ingredient.name)).all()
    return render(request, "menu.html", db, dishes=dishes, cost=cost, sel=sel, ingredients=ings, slots=SLOTS)


@app.post("/menu/dish")
def menu_dish(dish_id: str = Form(""), name: str = Form(...), category: str = Form("main"), slots: list[str] = Form([]),
              price: float = Form(0), portion_g: float = Form(250), batch_kg: float = Form(10),
              min_portions: int = Form(0), active: str = Form(""), db: Session = Depends(get_db)):
    d = db.get(Dish, int(dish_id)) if dish_id else None
    if d is None:
        d = Dish(name=name.strip())
        db.add(d)
    d.name, d.category, d.slots = name.strip(), category, ",".join(slots) or "lunch"
    d.price, d.portion_g, d.batch_kg, d.min_portions, d.active = price, portion_g, batch_kg, min_portions, active == "on"
    db.commit()
    return back(f"/menu?dish={d.id}", "Saved")


@app.post("/menu/dish/{dish_id}/recipe")
def menu_recipe_add(dish_id: int, ingredient_id: str = Form(""), new_ingredient: str = Form(""), unit: str = Form("kg"),
                    qty: float = Form(...), loss: float = Form(0), db: Session = Depends(get_db)):
    if new_ingredient.strip():
        ing = db.scalars(select(Ingredient).where(Ingredient.name == new_ingredient.strip())).first()
        if ing is None:
            ing = Ingredient(name=new_ingredient.strip(), unit=unit)
            db.add(ing)
            db.flush()
    elif ingredient_id:
        ing = db.get(Ingredient, int(ingredient_id))
    else:
        return back(f"/menu?dish={dish_id}", "Pick an ingredient")
    row = db.scalars(select(RecipeLine).where(RecipeLine.dish_id == dish_id, RecipeLine.ingredient_id == ing.id)).first()
    if row is None:
        db.add(RecipeLine(dish_id=dish_id, ingredient_id=ing.id, qty_per_portion=qty, prep_loss_pct=loss))
    else:
        row.qty_per_portion, row.prep_loss_pct = qty, loss
    db.commit()
    return back(f"/menu?dish={dish_id}", "Recipe updated")


@app.post("/menu/recipe/{line_id}/delete")
def menu_recipe_delete(line_id: int, db: Session = Depends(get_db)):
    row = db.get(RecipeLine, line_id)
    dish_id = row.dish_id if row else ""
    if row:
        db.delete(row)
        db.commit()
    return back(f"/menu?dish={dish_id}")


@app.post("/menu/ingredient/{ing_id}")
def menu_ingredient(ing_id: int, price: float = Form(...), pack_size: float = Form(...), shelf_life_days: int = Form(...),
                    mandi_commodity: str = Form(""), dish: str = Form(""), db: Session = Depends(get_db)):
    ing = db.get(Ingredient, ing_id)
    ing.price_per_unit, ing.pack_size, ing.shelf_life_days = price, pack_size, shelf_life_days
    ing.mandi_commodity = mandi_commodity.strip().lower() or None
    db.commit()
    return back(f"/menu?dish={dish}", f"{ing.name} saved")


# ------------------------------------------------------------------ Data inbox
@app.get("/inbox", response_class=HTMLResponse)
def inbox_page(request: Request, db: Session = Depends(get_db)):
    uploads = db.scalars(select(Upload).order_by(Upload.created_at.desc()).limit(15)).all()
    pending = db.scalars(select(Purchase).where(Purchase.status == "pending").order_by(Purchase.date.desc())).all()
    bill_rows = db.scalars(select(Bill).order_by(Bill.received_at.desc()).limit(10)).all()
    to_review = db.scalars(select(BinEvent).where(BinEvent.reviewed.is_(False), BinEvent.source != "washing")
                           .order_by(BinEvent.confidence).limit(15)).all()
    inbound = db.scalars(select(Outbox).where(Outbox.direction == "in").order_by(Outbox.created_at.desc()).limit(10)).all()
    return render(request, "inbox.html", db, uploads=uploads, kinds=ingest.KINDS, pending=pending, bills=bill_rows,
                  to_review=to_review, dishes=db.scalars(select(Dish).order_by(Dish.name)).all(),
                  ingredients=db.scalars(select(Ingredient).order_by(Ingredient.name)).all(), inbound=inbound,
                  llm=bills.llm_enabled())


@app.post("/inbox/upload")
async def inbox_upload(kind: str = Form(...), file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    up = ingest.handle_upload(db, kind, file.filename or "upload.csv", content)
    return back("/inbox", f"{up.filename}: {up.rows_ok} rows saved, {up.rows_failed} failed")


@app.get("/inbox/template/{kind}.csv", response_class=PlainTextResponse)
def inbox_template(kind: str):
    path = os.path.join(config.BASE_DIR, "sample_data", "templates", f"{kind}.csv")
    if not os.path.exists(path):
        raise HTTPException(404)
    with open(path, encoding="utf-8") as f:
        return PlainTextResponse(f.read(), headers={"Content-Disposition": f'attachment; filename="{kind}.csv"'})


@app.post("/inbox/bill")
async def inbox_bill(file: UploadFile = File(...), db: Session = Depends(get_db)):
    bill = bills.save_bill_file(db, file.filename or "bill.jpg", await file.read())
    bills.parse_bill(db, bill)
    return back("/inbox", f"Bill received: {bill.message}")


@app.post("/inbox/bill/{bill_id}/line")
def inbox_bill_line(bill_id: int, ingredient_id: int = Form(...), qty: float = Form(...), unit_price: float = Form(...),
                    d: str = Form(""), db: Session = Depends(get_db)):
    bill = db.get(Bill, bill_id)
    db.add(Purchase(date=date.fromisoformat(d) if d else today_ist(), ingredient_id=ingredient_id, qty=qty,
                    unit_price=unit_price, status="pending", source="bill-manual", bill_id=bill.id,
                    raw_name=db.get(Ingredient, ingredient_id).name))
    db.commit()
    return back("/inbox", "Line added; confirm it below")


@app.post("/inbox/purchase/{pid}/confirm")
def inbox_confirm(pid: int, ingredient_id: str = Form(""), qty: float = Form(...), unit_price: float = Form(...),
                  db: Session = Depends(get_db)):
    p = db.get(Purchase, pid)
    try:
        bills.confirm_purchase(db, p, int(ingredient_id) if ingredient_id else None, qty, unit_price)
    except ValueError as exc:
        return back("/inbox", str(exc))
    return back("/inbox", "Purchase confirmed")


@app.post("/inbox/purchase/{pid}/reject")
def inbox_reject(pid: int, db: Session = Depends(get_db)):
    p = db.get(Purchase, pid)
    if p:
        db.delete(p)
        db.commit()
    return back("/inbox", "Line removed")


@app.post("/inbox/bin/{eid}/review")
def inbox_bin_review(eid: int, dish_id: str = Form(""), db: Session = Depends(get_db)):
    ev = db.get(BinEvent, eid)
    if ev:
        new = db.get(Dish, int(dish_id)) if dish_id else None
        guess = (ev.dish_guess or "").lower()
        ev.label_correct = (new.name.lower() == guess) if new else guess in ("unknown or mixed", "")
        ev.dish_id = new.id if new else None
        ev.reviewed = True
        db.commit()
    return back("/inbox", "Label saved")


# ------------------------------------------------------------------ Sources and settings
@app.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request, db: Session = Depends(get_db)):
    status = {}
    for name in collectors.SOURCES:
        last = db.scalars(select(SourceRun).where(SourceRun.source == name).order_by(SourceRun.ran_at.desc()).limit(1)).first()
        last_ok = db.scalars(select(SourceRun).where(SourceRun.source == name, SourceRun.status == "ok")
                             .order_by(SourceRun.ran_at.desc()).limit(1)).first()
        status[name] = dict(last=last, last_ok=last_ok)
    latest_mandi = db.scalar(select(func.max(MandiPrice.date)))
    mandi_rows = db.scalars(select(MandiPrice).where(MandiPrice.date == latest_mandi).order_by(MandiPrice.commodity)).all() if latest_mandi else []
    t = today_ist()
    wx = db.scalars(select(Weather).where(Weather.date >= t - timedelta(days=3)).order_by(Weather.date).limit(12)).all()
    cal = db.scalars(select(CalendarDay).where(CalendarDay.date >= t, CalendarDay.date <= t + timedelta(days=45),
                                               (CalendarDay.is_holiday.is_(True)) | (CalendarDay.is_fasting.is_(True)) | (CalendarDay.source.in_(["manual", "client"])))
                     .order_by(CalendarDay.date)).all()
    runs = db.scalars(select(SourceRun).order_by(SourceRun.ran_at.desc()).limit(15)).all()
    keys = dict(data_gov=bool(config.DATA_GOV_IN_API_KEY), calendarific=bool(config.CALENDARIFIC_API_KEY),
                llm=bills.llm_enabled(), whatsapp=config.WHATSAPP_PROVIDER)
    return render(request, "sources.html", db, status=status, mandi_rows=mandi_rows, latest_mandi=latest_mandi, wx=wx,
                  cal=cal, runs=runs, settings=all_settings(db), keys=keys, season=season_for(t))


@app.post("/sources/refresh/{name}")
def sources_refresh(name: str, db: Session = Depends(get_db)):
    if name == "all":
        res = collectors.refresh_all(db)
        return back("/sources", "; ".join(f"{k}: {v.status}" for k, v in res.items()))
    if name not in collectors.SOURCES:
        raise HTTPException(404)
    r = collectors.refresh(db, name)
    return back("/sources", f"{name}: {r.status} ({r.rows} rows)")


@app.post("/sources/day")
def sources_day(d: str = Form(...), name: str = Form(""), closed: str = Form(""), headcount: str = Form(""),
                db: Session = Depends(get_db)):
    day = date.fromisoformat(d)
    row = db.get(CalendarDay, day)
    if row is None:
        row = CalendarDay(date=day, office_open=True, headcount_pct=WEEKDAY_HEADCOUNT[day.weekday()], is_holiday=False,
                          holiday_name="", is_fasting=False, fasting_name="")
        db.add(row)
    if name:
        row.is_holiday, row.holiday_name = True, name
    if headcount:
        row.headcount_pct = float(headcount)
    if closed == "on":
        row.office_open, row.headcount_pct = False, 0
    else:
        row.office_open = row.headcount_pct > 0
    row.source = "manual"
    db.commit()
    return back("/sources", f"{day:%d %b} saved")


@app.post("/settings")
async def settings_save(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    for k in config.DEFAULT_SETTINGS:
        if k in form:
            set_setting(db, k, str(form[k]).strip())
    if "mandi_markup" in form:
        set_setting(db, "mandi_markup", str(form["mandi_markup"]).strip())
    db.commit()
    plan = current_plan(db)
    if plan and plan.status == "draft" and "buffer_pct" in form:
        plan_engine.build_plan(db, plan.target_date, run_date())
    return back("/sources", "Settings saved")


# ------------------------------------------------------------------ JSON API
class BinEventIn(BaseModel):
    bin_id: str
    timestamp: datetime
    weight_before_g: float
    weight_after_g: float
    media: list[str] = []
    firmware_version: str = ""
    source: str = "plate"
    dish_guess: str | None = None
    confidence: float | None = None


@app.post("/api/bin/events")
def api_bin_event(ev: BinEventIn, db: Session = Depends(get_db)):
    if ev.source not in WASTE_SOURCES:
        raise HTTPException(422, f"source must be one of {WASTE_SOURCES}")
    if ev.weight_after_g < ev.weight_before_g - 50:
        raise HTTPException(422, "weight_after_g is lower than weight_before_g (bin emptied?)")
    dish = None
    if ev.dish_guess:
        dish = db.scalars(select(Dish).where(func.lower(Dish.name) == ev.dish_guess.lower())).first()
    row = BinEvent(bin_id=ev.bin_id, ts=ev.timestamp.replace(tzinfo=None), weight_before_g=ev.weight_before_g,
                   weight_after_g=ev.weight_after_g, source=ev.source, dish_id=dish.id if dish else None,
                   dish_guess=ev.dish_guess, confidence=ev.confidence, media=ev.media, firmware_version=ev.firmware_version)
    db.add(row)
    db.commit()
    return {"id": row.id, "grams": row.grams, "dish": dish.name if dish else None}


class InboundMsg(BaseModel):
    sender: str
    text: str


@app.post("/api/whatsapp/inbound")
def api_whatsapp_inbound(msg: InboundMsg, db: Session = Depends(get_db)):
    return {"reply": whatsapp.handle_reply(db, msg.sender, msg.text, run_date())}


@app.post("/api/run")
def api_run(refresh: bool = True, send: bool = False, db: Session = Depends(get_db)):
    return nightly_run(db, refresh_sources=refresh, send=send)


@app.get("/api/plan")
def api_plan(d: str | None = None, db: Session = Depends(get_db)):
    plan = current_plan(db, date.fromisoformat(d) if d else None)
    if plan is None:
        raise HTTPException(404, "no plan")
    return dict(target_date=str(plan.target_date), status=plan.status, buffer_pct=plan.buffer_pct,
                approved_by=plan.approved_by,
                lines=[dict(slot=l.slot, dish=l.dish.name, forecast=l.forecast, low=l.low, high=l.high, suggested=l.suggested,
                            final=l.final, cooked_kg=l.cooked_kg, batches=l.batches, reasons=l.reasons) for l in plan.lines],
                buy=[dict(ingredient=b.ingredient.name, unit=b.ingredient.unit, need=b.need, in_stock=b.in_stock,
                          to_buy=b.to_buy, unit_price=b.unit_price, cost=b.cost, price_source=b.price_source,
                          price_stale=b.price_stale) for b in plan.buy_lines])


@app.get("/api/forecast")
def api_forecast(db: Session = Depends(get_db)):
    run = db.scalar(select(func.max(Forecast.run_date)))
    rows = db.scalars(select(Forecast).where(Forecast.run_date == run)).all()
    return [dict(date=str(r.target_date), slot=r.slot, dish=r.dish.name, predicted=r.predicted, low=r.low, high=r.high,
                 model=r.model, reasons=r.reasons) for r in rows]


@app.get("/api/health")
def api_health(db: Session = Depends(get_db)):
    return {"ok": True, "dishes": db.scalar(select(func.count()).select_from(Dish)),
            "last_plan": str(db.scalar(select(func.max(Plan.target_date))))}
