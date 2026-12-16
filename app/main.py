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
from urllib.parse import quote
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import bills, bins, collectors, config, ingest, ui, whatsapp
from .collectors.holidays import default_day
from .db import SessionLocal, get_db, init_db, session_scope
from .engine import accuracy, ask as ask_engine, data, forecast, ledger, recommend
from .engine import plan as plan_engine
from .engine import waste as waste_engine
from .collectors import macro
from .models import (
    EVENT_KINDS, Alert, Bill, BinDevice, BinEvent, CalendarDay, Dish, Forecast, Ingredient, LocalEvent, MandiPrice,
    Outbox, Plan, Purchase, RecipeLine, SourceRun, StockCount, Upload, Weather, SLOTS, WASTE_SOURCES,
)
from .pipeline import nightly_run
from .reference import season_for
from .util import all_settings, get_setting, inr, set_setting, today_ist

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("annaledger")
HERE = os.path.dirname(__file__)


SETUP = {"ready": True, "error": ""}


def _build_sample_cafe():
    """Load the sample cafe and build tomorrow's plan (raises on failure)."""
    from .seed import seed

    seed()
    with session_scope() as db:
        forecast.backfill(db, today_ist() - timedelta(days=1), 28)
    with session_scope() as db:
        collectors.refresh(db, "macro")  # the sample cafe's own cost index (no network unless MOSPI is set up)
        nightly_run(db, refresh_sources=False, send=False)


def _seed_worker():
    """Entry point of the seeding process. It runs at low priority so the web server, which has
    its own process and its own CPU share, keeps answering health checks within Render's 5 seconds."""
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    from .db import engine

    engine.dispose(close=False)  # forked: never reuse the web server's open database connections
    _build_sample_cafe()


def _seed_sample_cafe(in_process: bool = False):
    """Load the sample cafe on first start. On a small host this takes minutes, so by default it runs
    in a separate process: a thread would share the web server's interpreter lock and starve it."""
    try:
        if in_process:
            _build_sample_cafe()
        else:
            import multiprocessing

            # fork, not spawn: the child shares the already-imported libraries with the web server
            # instead of loading a second copy, which keeps the pair under the free plan's 512 MB.
            method = "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"
            proc = multiprocessing.get_context(method).Process(target=_seed_worker, name="seed", daemon=True)
            proc.start()
            proc.join()
            if proc.exitcode != 0:
                raise RuntimeError(f"seeding process exited with code {proc.exitcode}")
        log.info("Sample cafe ready")
    except Exception as exc:  # noqa: BLE001 - shown on the setup page and in the log
        log.exception("Loading the sample cafe failed")
        SETUP["error"] = str(exc)
    finally:
        SETUP["ready"] = True
        _start_scheduler()  # only now: its data fetches would collide with the seed's rows


def _start_scheduler():
    if config.SCHEDULER_ENABLED:
        from . import scheduler

        scheduler.start()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with session_scope() as db:
        empty = db.scalar(select(func.count()).select_from(Dish)) == 0
    if empty and os.getenv("AUTO_SEED", "1") == "1":
        log.info("Empty database: loading the sample cafe in the background")
        SETUP["ready"] = False
        if os.getenv("SEED_IN_BACKGROUND", "1") == "1":
            import threading

            # The thread only waits for the seeding process; the work happens in that process.
            threading.Thread(target=_seed_sample_cafe, name="seed-wait", daemon=True).start()
        else:
            _seed_sample_cafe(in_process=True)
    else:
        _start_scheduler()
    yield


app = FastAPI(title="AnnaLedger", lifespan=lifespan)
SETUP_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="8">
<title>Setting up · AnnaLedger</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;
font:16px/1.5 system-ui,sans-serif;background:#F7F4EE;color:#1B1F1C;text-align:center;padding:24px}
.s{width:40px;height:40px;margin:0 auto 16px;border-radius:50%;border:4px solid #1F6B4A;border-right-color:transparent;
animation:r .8s linear infinite}@keyframes r{to{transform:rotate(360deg)}}p{color:#5C645E;max-width:36ch;margin:8px auto 0}
@media (prefers-reduced-motion:reduce){.s{animation-duration:2s}}</style></head><body><div><div class="s"></div>
<b>Setting up the sample cafe…</b><p>AnnaLedger is building six months of sample sales and tomorrow's plan.
This takes a few minutes the first time. The page refreshes by itself.</p></div></body></html>"""


@app.middleware("http")
async def setup_gate(request: Request, call_next):
    # Render's health check hits "/" every few seconds (the dashboard default) and gives up after 5 s.
    # The full plan page takes seconds on the free plan's tenth of a CPU, so answer the checker cheaply.
    if request.url.path == "/" and request.headers.get("user-agent", "").startswith("Render"):
        return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})
    # Uptime pingers and some health checks send HEAD; answer it instead of 405.
    if request.method == "HEAD" and request.url.path in ("/", "/api/health"):
        return Response(status_code=200, headers={"Cache-Control": "no-store"})
    if not SETUP["ready"] and not request.url.path.startswith(("/static", "/api/health")):
        # 200, not 503: a host whose health check points at "/" must see the app as up while it sets up.
        return HTMLResponse(SETUP_PAGE, status_code=200, headers={"Cache-Control": "no-store"})
    return await call_next(request)


app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))
templates.env.filters["inr"] = inr
templates.env.filters["num"] = lambda x, d=0: ui.group_in(x, d)
templates.env.filters["pct"] = lambda x, d=0: "–" if x is None else f"{x * 100:.{d}f}%"
templates.env.filters["spct"] = lambda x, d=0: "–" if x is None else ("0%" if round(x * 100, d) == 0 else f"{x * 100:+.{d}f}%".replace("-", "−"))
templates.env.filters["dmy"] = lambda d: d.strftime("%a %d %b") if d else ""
templates.env.filters["qty"] = ui.qty
templates.env.globals["ui_econ"] = ui.econ_line
templates.env.globals["ui_cover"] = ui.cover_line
templates.env.globals["SLOT_LABELS"] = ui.SLOT_LABELS
STATIC_VERSION = "5"


def render(request: Request, name: str, db: Session, status_code: int = 200, **ctx):
    pending = db.scalar(select(func.count()).select_from(Purchase).where(Purchase.status == "pending")) or 0
    ctx.update(request=request, kitchen=get_setting(db, "kitchen_name"), today=today_ist(),
               sample=get_setting(db, "sample_data") == "1", path=request.url.path, v=STATIC_VERSION,
               open_alerts=db.scalar(select(func.count()).select_from(Alert).where(Alert.resolved.is_(False))),
               inbox_pending=pending, send_time_global=get_setting(db, "whatsapp_send_time") or "22:30", msg=request.query_params.get("msg", ""), msg_kind=request.query_params.get("kind", "ok"))
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def back(url: str, msg: str = "", kind: str = "ok"):
    sep = "&" if "?" in url else "?"
    q = ""
    if msg:
        q = f"{sep}msg={quote(msg, safe=',/:()')}" + (f"&kind={kind}" if kind != "ok" else "")
    return RedirectResponse(url + q, status_code=303)


def wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def run_date() -> date:
    return today_ist()


def current_plan(db: Session, target: date | None = None) -> Plan | None:
    if target:
        return db.scalars(select(Plan).where(Plan.target_date == target)).first()
    t = today_ist() + timedelta(days=1)
    return db.scalars(select(Plan).where(Plan.target_date == t)).first() or db.scalars(
        select(Plan).order_by(Plan.target_date.desc())).first()


def parse_day(d: str | None) -> date | None:
    try:
        return date.fromisoformat(d) if d else None
    except ValueError:
        return None


def plan_totals(plan: Plan | None) -> dict:
    if plan is None:
        return dict(portions=0, buy_total=0.0, buy_items=0, edited=0, status="none")
    buys = [b for b in plan.buy_lines if b.to_buy > 0]
    return dict(portions=sum(l.final for l in plan.lines), buy_total=sum(b.cost for b in buys), buy_items=len(buys),
                edited=sum(1 for l in plan.lines if l.edited), status=plan.status)


# ------------------------------------------------------------------ Plan (home)
@app.get("/", response_class=HTMLResponse)
def home(request: Request, d: str | None = None, db: Session = Depends(get_db)):
    plan = current_plan(db, parse_day(d))
    plans = db.scalars(select(Plan).order_by(Plan.target_date.desc()).limit(14)).all()
    yday = data.last_trading_day(db, today_ist())
    w = waste_engine.report(db, yday) if yday else None
    acc = accuracy.day_summary(db, yday) if yday else None
    alerts = db.scalars(select(Alert).where(Alert.resolved.is_(False)).order_by(Alert.created_at.desc()).limit(5)).all()
    msg = db.scalars(select(Outbox).where(Outbox.direction == "out").order_by(Outbox.created_at.desc()).limit(1)).first()
    cal = db.get(CalendarDay, plan.target_date) if plan else None
    wx = db.get(Weather, plan.target_date) if plan else None
    week = []
    if plan:
        run = db.scalar(select(func.max(Forecast.run_date)))
        rows = db.execute(select(Forecast.target_date, func.sum(Forecast.predicted)).where(Forecast.run_date == run)
                          .group_by(Forecast.target_date).order_by(Forecast.target_date)).all()
        week = [dict(d=r[0], total=r[1]) for r in rows]
    return render(request, "plan.html", db, plan=plan, plans=plans, cards=ui.plan_cards(db, plan) if plan else {},
                  totals=plan_totals(plan), waste=w, yday=yday, acc=acc, alerts=alerts, last_msg=msg,
                  preview=whatsapp.render_plan_message(db, plan) if plan else "", cal=cal, wx=wx, week=week,
                  season=season_for(plan.target_date) if plan else "", approver=get_setting(db, "approver_role"),
                  day_label=ui.day_label(plan.target_date, today_ist()) if plan else "",
                  just_approved=request.query_params.get("approved") == "1",
                  send_time=get_setting(db, "whatsapp_send_time"), brief=_safe_brief(db),
                  econ=plan_engine.plan_economics(db, plan) if plan and plan.buffer_mode == "smart" else None,
                  office=get_setting(db, "kitchen_type") in ("", "office_cafe"),
                  day_events=db.scalars(select(LocalEvent).where(LocalEvent.date == plan.target_date)).all() if plan else [])


def _safe_brief(db: Session) -> list[dict]:
    try:
        return ask_engine.brief(db)
    except Exception:  # the brief is extra; the plan page must always load
        log.exception("brief failed")
        return []


# ------------------------------------------------------------------ Ask AnnaLedger
@app.get("/ask", response_class=HTMLResponse)
def ask_page(request: Request, q: str = "", db: Session = Depends(get_db)):
    return render(request, "ask.html", db, q=q[:300], suggestions=ask_engine.SUGGESTIONS)


class AskIn(BaseModel):
    q: str


@app.post("/api/ask")
def api_ask(body: AskIn, db: Session = Depends(get_db)):
    return JSONResponse(ask_engine.answer(db, body.q))


@app.get("/plan")
def plan_page(d: str | None = None):
    return RedirectResponse("/" + (f"?d={quote(d)}" if d else ""), status_code=307)


@app.post("/run")
def run_now(refresh: str = Form("0"), db: Session = Depends(get_db)):
    res = nightly_run(db, refresh_sources=refresh == "1", send=False)
    return back("/", f"Plan rebuilt for {res['target_date']:%a %d %b}" if isinstance(res.get("target_date"), date)
                else f"Plan rebuilt for {res['target_date']}")


@app.post("/send")
def send_now(db: Session = Depends(get_db)):
    plan = current_plan(db)
    if plan is None:
        return back("/", "There's no plan to send yet", "bad")
    m = whatsapp.send(db, whatsapp.render_plan_message(db, plan), plan)
    if m.to:
        return back("/", f"WhatsApp message {m.status}")
    return back("/", "Saved, not sent: add the manager's WhatsApp number in Settings", "warn")


@app.post("/alerts/{alert_id}/resolve")
def resolve_alert(alert_id: int, db: Session = Depends(get_db)):
    a = db.get(Alert, alert_id)
    if a:
        a.resolved = True
        db.commit()
    return back("/", "Alert cleared")


@app.post("/plan/{plan_id}/line/{line_id}")
def plan_edit(request: Request, plan_id: int, line_id: int, final: int = Form(...), db: Session = Depends(get_db)):
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(404)
    try:
        plan_engine.edit_line(db, plan, line_id, final, run_date())
    except ValueError:
        raise HTTPException(404, "That dish is no longer in the plan")
    if wants_json(request):
        line = next(l for l in plan.lines if l.id == line_id)
        t = plan_totals(plan)
        return JSONResponse(dict(final=line.final, suggested=line.suggested, edited=line.edited, cooked_kg=line.cooked_kg,
                                 batches=line.batches, portions=t["portions"], portions_fmt=ui.group_in(t["portions"]),
                                 buy_total=t["buy_total"], buy_total_fmt=inr(t["buy_total"]), buy_items=t["buy_items"],
                                 edited_count=t["edited"], status=plan.status, econ_fmt=ui.econ_line(line),
                                 cover_fmt=ui.cover_line(line)))
    return back(f"/?d={plan.target_date}")


@app.post("/plan/{plan_id}/approve")
def plan_approve(plan_id: int, who: str = Form(""), db: Session = Depends(get_db)):
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(404)
    plan_engine.approve(db, plan, who or get_setting(db, "approver_role"))
    return RedirectResponse(f"/?d={plan.target_date}&approved=1", status_code=303)


@app.post("/plan/{plan_id}/reset")
def plan_reset(plan_id: int, db: Session = Depends(get_db)):
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(404)
    fc = data.food_cost(db)
    for l in plan.lines:
        l.final, l.edited = l.suggested, False
        plan_engine.line_economics(l, plan_engine.unit_costs(db, l.dish, fc))
    plan.status = "draft"
    db.flush()
    plan_engine.build_buy_list(db, plan, run_date())
    db.commit()
    return back(f"/?d={plan.target_date}", "Changes cleared: back to the suggested plan")


# ------------------------------------------------------------------ Buy list
@app.get("/buy", response_class=HTMLResponse)
def buy_page(request: Request, d: str | None = None, db: Session = Depends(get_db)):
    plan = current_plan(db, parse_day(d))
    groups, skipped, savings, share = [], [], 0.0, ""
    if plan:
        groups, skipped = ui.buy_groups(db, plan)
        for b in plan.buy_lines:
            if b.naive_buy > b.to_buy:
                savings += (b.naive_buy - b.to_buy) * b.unit_price
        share = ui.buy_message(get_setting(db, "kitchen_name"), plan, groups)
    lines = [x["b"] for g in groups for x in g["items"]]
    up = [x for g in groups for x in g["items"] if x["change"] is not None and x["change"] >= 0.05]
    return render(request, "buy.html", db, plan=plan, groups=groups, skipped=skipped, total=sum(b.cost for b in lines),
                  savings=savings, share=share, items=len(lines), stale=sum(1 for b in lines if b.price_stale), up=up,
                  day_label=ui.day_label(plan.target_date, today_ist()) if plan else "")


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


# ------------------------------------------------------------------ Stock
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
    stock_now = {r["ing"].id: r for r in rows}
    groups = {}
    for i in sorted(ings.values(), key=lambda i: (i.category, i.name)):
        groups.setdefault(ui.CATEGORY_NAMES.get(i.category, i.category.title()), []).append(i)
    counted_today = db.scalar(select(func.count()).select_from(StockCount).where(StockCount.date == today_ist(),
                                                                                StockCount.source == "count")) or 0
    return render(request, "inventory.html", db, rows=rows, start=start, end=end, chart=json.dumps(chart),
                  groups=groups, stock_now=stock_now, total_lost=sum(r["gap_value"] for r in rows),
                  counted_today=counted_today, n_ings=len(ings))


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
    if n == 0:
        return back("/inventory", "Nothing saved: type at least one count", "warn")
    return back("/inventory", f"Saved {n} counts for {d:%d %b}")


# ------------------------------------------------------------------ Insights (with waste)
@app.get("/waste")
def waste_page(d: str | None = None):
    return RedirectResponse("/insights?tab=waste" + (f"&d={quote(d)}" if d else ""), status_code=307)


@app.get("/insights", response_class=HTMLResponse)
def insights_page(request: Request, tab: str = "waste", d: str | None = None, db: Session = Depends(get_db)):
    t = today_ist()
    tab = tab if tab in ("waste", "accuracy", "ideas", "prices") else "waste"
    ctx = dict(tab=tab)
    if tab == "waste":
        day = parse_day(d) or data.last_trading_day(db, t)
        end = t - timedelta(days=1)
        ser = waste_engine.daily_series(db, end - timedelta(days=27), end)
        ctx.update(rep=waste_engine.report(db, day) if day else None, day=day,
                   chart=json.dumps(dict(labels=[x.strftime("%d %b") for x in ser.date],
                                         unsold=[round(v) for v in ser.unsold_value],
                                         inventory=[round(v) for v in ser.inventory_value],
                                         plate=[round(v, 1) for v in ser.bin_plate_kg], kitchen=[round(v, 1) for v in ser.bin_kitchen_kg],
                                         washing=[round(v, 1) for v in ser.bin_washing_kg])),
                   month=dict(unsold=ser.unsold_value.sum(), inventory=ser.inventory_value.sum(),
                              bin_kg=(ser.bin_plate_kg + ser.bin_kitchen_kg + ser.bin_washing_kg).sum()),
                   clips=db.scalars(select(BinEvent).order_by(BinEvent.ts.desc()).limit(8)).all())
        plans = db.scalars(select(Plan).where(Plan.target_date >= end - timedelta(days=27))).all()
        saved = 0.0
        for p in plans:
            for b in p.buy_lines:
                if b.naive_buy > b.to_buy:
                    saved += (b.naive_buy - b.to_buy) * b.unit_price
        ctx["saved"] = saved
    elif tab == "accuracy":
        acc_series = accuracy.series(db, t - timedelta(days=28), t)
        bt = forecast.latest_backtest(db)
        yday = data.last_trading_day(db, t)
        ctx.update(per=accuracy.per_dish(db, t - timedelta(days=28), t), bt=bt,
                   acc=accuracy.day_summary(db, yday) if yday else None, yday=yday,
                   chart=json.dumps(dict(labels=[x.strftime("%d %b") for x in acc_series.date] if not acc_series.empty else [],
                                         ours=[round(x * 100, 1) for x in acc_series.wape] if not acc_series.empty else [],
                                         cafe=[round(x * 100, 1) if x == x else None for x in acc_series.wape_cafe] if not acc_series.empty else [])),
                   bin_acc=accuracy.bin_recognition(db))
    elif tab == "ideas":
        ctx["recs"] = recommend.recommendations(db, t)
        names = data.dishes(db)
        s = data.sales(db, t - timedelta(days=56), t)
        trend = []
        if not s.empty:
            s["week"] = s.date.apply(lambda x: x - timedelta(days=x.weekday()))
            wk = s.groupby(["dish_id", "week"]).qty.sum().unstack(fill_value=0)
            weeks = sorted(wk.columns)
            for dish_id, row in wk.iterrows():
                vals = [row[w] for w in weeks]
                ch = (vals[-2] / vals[-6] - 1) if len(vals) >= 6 and vals[-6] else None
                trend.append(dict(dish=names[dish_id].name, vals=vals, change=ch, max=max(vals) or 1))
            trend.sort(key=lambda r: -(r["change"] or 0))
        ctx["trend"] = trend
    else:
        from .collectors.mandi import latest_price, price_change

        mandi = []
        for ing in db.scalars(select(Ingredient).where(Ingredient.mandi_commodity.is_not(None)).order_by(Ingredient.name)):
            p, pd_ = latest_price(db, ing.mandi_commodity)
            mandi.append(dict(name=ing.name, commodity=ing.mandi_commodity, price=p, date=pd_,
                              change=price_change(db, ing.mandi_commodity)))
        mandi.sort(key=lambda r: -(r["change"] or 0))
        ctx["mandi"] = mandi
    return render(request, "insights.html", db, **ctx)


# ------------------------------------------------------------------ More (phone)
@app.get("/inputs", response_class=HTMLResponse)
def inputs_page(request: Request, db: Session = Depends(get_db)):
    from .engine import inputs

    items = inputs.check(db, today_ist())
    return render(request, "inputs.html", db, items=items, sc=inputs.score(items), bt=forecast.latest_backtest(db),
                  mode=get_setting(db, "buffer_mode") or "smart", token=bool(config.BIN_API_TOKEN))


@app.get("/api/inputs")
def api_inputs(db: Session = Depends(get_db)):
    from .engine import inputs

    return inputs.check(db, today_ist())


@app.get("/more", response_class=HTMLResponse)
def more_page(request: Request, db: Session = Depends(get_db)):
    return render(request, "more.html", db)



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
KIND_HINTS = {"sales": "Portions sold per dish", "production": "Portions cooked per dish", "menu": "Dishes, slots, prices",
              "ingredients": "Units, packs, prices", "recipes": "Grams per portion", "purchases": "What was bought",
              "stock": "Closing stock counts", "waste": "Food thrown (no bin)", "calendar": "Closures and headcount"}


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
                  llm=bills.llm_enabled(), kind_hints=KIND_HINTS)


@app.post("/inbox/upload")
async def inbox_upload(kind: str = Form(...), file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    up = ingest.handle_upload(db, kind, file.filename or "upload.csv", content)
    return back("/inbox", f"{up.filename}: {up.rows_ok} rows saved, {up.rows_failed} failed",
                "ok" if up.status == "ok" else "warn" if up.status == "partial" else "bad")


PENDING_DIR = config.UPLOAD_DIR / "pending"


def _pending_path(token: str):
    if not token.isalnum():
        raise HTTPException(404)
    meta = PENDING_DIR / f"{token}.json"
    if not meta.exists():
        raise HTTPException(404, "That upload has expired. Please drop the file again.")
    info = json.loads(meta.read_text())
    return info, (PENDING_DIR / token).read_bytes()


def _preview(request: Request, db: Session, token: str, kind: str, filename: str, content: bytes, mapping: dict | None,
             note: str = "", unmatched: list | None = None):
    try:
        raw = ingest.read_table(filename, content)
    except Exception as exc:  # noqa: BLE001 - shown to the person
        return back("/inbox", f"Couldn't read {filename}: {exc}. Save it as CSV or .xlsx and try again.", "bad")
    if raw.empty:
        return back("/inbox", f"{filename} has no rows", "bad")
    spec = ingest.KINDS[kind]
    mapping = mapping if mapping is not None else ingest.guess_mapping(raw, kind)
    df, missing = ingest.apply_mapping(raw, kind, mapping)
    ok, errors = 0, []
    if not missing:
        dry = SessionLocal()
        try:
            ok, errors = ingest.import_rows(dry, kind, df, commit=False)
        finally:
            dry.rollback()
            dry.close()
    return render(request, "inbox_map.html", db, token=token, kind=kind, spec=spec, filename=filename,
                  columns=list(raw.columns), mapping=mapping, labels=ingest.FIELD_LABELS, missing=missing, rows=raw.head(6).fillna("").to_dict("records"),
                  n_rows=len(raw), ok=ok, errors=errors, note=note, unmatched=unmatched or [])


def _mapping_from_form(form, kind: str) -> dict:
    spec = ingest.KINDS[kind]
    return {f: str(form.get(f"map_{f}") or "") for f in spec["required"] + spec["optional"]}


def _stage(kind: str, filename: str, content: bytes) -> str:
    """Keep an upload until the person has checked it; returns its token."""
    import secrets

    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(8)
    (PENDING_DIR / token).write_bytes(content)
    (PENDING_DIR / f"{token}.json").write_text(json.dumps(dict(kind=kind, filename=filename)))
    return token


def _rows_csv(kind: str, rows: list[dict]) -> bytes:
    spec = ingest.KINDS[kind]
    cols = [c for c in spec["required"] + spec["optional"] if any(c in r for r in rows)]
    return pd.DataFrame(rows).reindex(columns=cols).to_csv(index=False).encode()


DOC_TYPES = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic")


@app.post("/inbox/preview", response_class=HTMLResponse)
async def inbox_preview(request: Request, kind: str = Form(...), file: UploadFile = File(...), db: Session = Depends(get_db)):
    if kind not in ingest.KINDS:
        return back("/inbox", "Pick what kind of data this is", "bad")
    content = await file.read()
    if not content:
        return back("/inbox", "That file is empty", "bad")
    filename = os.path.basename(file.filename or "upload.csv")
    if filename.lower().endswith(DOC_TYPES):
        # a photo or PDF of a menu, recipe sheet, stock register…: Claude reads it into rows, then the same check step
        rows, message = bills.extract_rows(db, kind, filename, content)
        if not rows:
            return back("/inbox", message, "bad")
        filename = os.path.splitext(filename)[0] + " (read from file).csv"
        content = _rows_csv(kind, rows)
    token = _stage(kind, filename, content)
    return _preview(request, db, token, kind, filename, content, None)


@app.post("/inbox/note", response_class=HTMLResponse)
async def inbox_note(request: Request, text: str = Form(""), kind: str = Form(""), audio: UploadFile | None = File(None),
                     db: Session = Depends(get_db)):
    """A typed, dictated or recorded note ("dal makhani 120, rajma 80 banaya") -> rows -> the same check step."""
    from . import notes, voice

    if audio is not None and audio.filename:
        try:
            text = voice.transcribe(await audio.read(), audio.filename, audio.content_type or "audio/ogg")
        except voice.VoiceError as exc:
            return back("/inbox#note", str(exc).capitalize(), "bad")
    text = (text or "").strip()
    if not text:
        return back("/inbox#note", "Type or say what was cooked, counted, bought or thrown", "bad")
    res = notes.parse(db, text, today_ist(), kind if kind in ingest.KINDS else None)
    if not res["rows"]:
        hint = f" Not on your lists: {', '.join(res['unmatched'][:4])}." if res["unmatched"] else ""
        return back("/inbox#note", f"Couldn't find a name and a number in “{text[:80]}”.{hint}", "bad")
    filename = f"Note, {today_ist():%d %b}.csv"
    content = _rows_csv(res["kind"], res["rows"])
    token = _stage(res["kind"], filename, content)
    return _preview(request, db, token, res["kind"], filename, content, None, note=text, unmatched=res["unmatched"])


@app.post("/inbox/preview/{token}", response_class=HTMLResponse)
async def inbox_recheck(request: Request, token: str, db: Session = Depends(get_db)):
    info, content = _pending_path(token)
    form = await request.form()
    return _preview(request, db, token, info["kind"], info["filename"], content, _mapping_from_form(form, info["kind"]))


@app.post("/inbox/import/{token}")
async def inbox_import(request: Request, token: str, db: Session = Depends(get_db)):
    info, content = _pending_path(token)
    form = await request.form()
    up = ingest.handle_upload(db, info["kind"], info["filename"], content, _mapping_from_form(form, info["kind"]))
    for f in (PENDING_DIR / token, PENDING_DIR / f"{token}.json"):
        f.unlink(missing_ok=True)
    kind = "ok" if up.status == "ok" else ("warn" if up.status == "partial" else "bad")
    return back("/inbox", f"{up.filename}: {up.rows_ok} rows saved" + (f", {up.rows_failed} need fixing" if up.rows_failed else ""), kind)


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
                llm=bills.llm_enabled(), whatsapp=config.WHATSAPP_PROVIDER, mospi=bool(config.MOSPI_EMAIL),
                bin_token=bool(config.BIN_API_TOKEN), bin_pull=bool(config.BIN_VENDOR_URL), stt=bool(config.SARVAM_API_KEY))
    events = db.scalars(select(LocalEvent).where(LocalEvent.date >= t, LocalEvent.date <= t + timedelta(days=45))
                        .order_by(LocalEvent.date)).all()
    try:
        effects = json.loads(get_setting(db, "last_event_effects") or "{}")
    except json.JSONDecodeError:
        effects = {}
    return render(request, "sources.html", db, status=status, mandi_rows=mandi_rows, latest_mandi=latest_mandi, wx=wx,
                  cal=cal, runs=runs, settings=all_settings(db), keys=keys, season=season_for(t), events=events,
                  effects=effects, event_kinds=EVENT_KINDS, basket=macro.series(db, "kitchen_basket", 6),
                  plate=macro.series(db, "plate_cost", 6), cpi=macro.latest(db, "cpi_food_yoy"))


@app.post("/sources/event")
def sources_event(d: str = Form(...), name: str = Form(...), kind: str = Form("other"), impact: str = Form(""),
                  slots: str = Form(""), db: Session = Depends(get_db)):
    day = parse_day(d)
    name = name.strip()[:160]
    if day is None or not name:
        return back("/sources", "Give the event a date and a name", "bad")
    if kind not in EVENT_KINDS:
        kind = "other"
    try:
        imp = float(impact) if impact.strip() else None
    except ValueError:
        imp = None
    row = db.scalars(select(LocalEvent).where(LocalEvent.date == day, LocalEvent.name == name)).first()
    if row is None:
        row = LocalEvent(date=day, name=name)
        db.add(row)
    row.kind, row.impact_pct, row.slots, row.source = kind, imp, slots if slots in SLOTS else "", "manual"
    db.commit()
    _replan_if_soon(db, day)
    return back("/sources", f"{name} on {day:%d %b} saved")


@app.post("/sources/event/{eid}/delete")
def sources_event_delete(eid: int, db: Session = Depends(get_db)):
    row = db.get(LocalEvent, eid)
    if row:
        day = row.date
        db.delete(row)
        db.commit()
        _replan_if_soon(db, day)
    return back("/sources", "Event removed")


@app.post("/sources/macro")
def sources_macro(name: str = Form(...), month: str = Form(...), value: float = Form(...), db: Session = Depends(get_db)):
    if name not in macro.LABELS:
        raise HTTPException(422)
    try:
        m = date.fromisoformat(month + "-01")
    except ValueError:
        return back("/sources", "Pick a month", "bad")
    macro.save(db, m, name, value, "manual")
    db.commit()
    return back("/sources", f"{macro.LABELS[name][0]} for {m:%b %Y} saved")


def _replan_if_soon(db: Session, day: date):
    """An event or day change inside the forecast window re-runs the forecast and tomorrow's draft plan."""
    t = today_ist()
    if t < day <= t + timedelta(days=7):
        forecast.run_forecast(db, run_date(), days=7)
        plan = current_plan(db, t + timedelta(days=1))
        if plan is None or plan.status == "draft":
            plan_engine.build_plan(db, t + timedelta(days=1), run_date(), rebuild=True)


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
        is_open, hc = default_day(db, day)
        row = CalendarDay(date=day, office_open=is_open, headcount_pct=hc, is_holiday=False,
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
    _replan_if_soon(db, day)
    return back("/sources", f"{day:%d %b} saved")


@app.post("/settings")
async def settings_save(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    before = all_settings(db)
    for k in config.DEFAULT_SETTINGS:
        if k in form:
            set_setting(db, k, str(form[k]).strip())
    if "mandi_markup" in form:
        set_setting(db, "mandi_markup", str(form["mandi_markup"]).strip())
    db.commit()
    after = all_settings(db)
    changed = {k for k in after if after.get(k) != before.get(k)}
    if changed & {"kitchen_type", "closed_weekdays"}:
        # new calendar rules for every day not typed in by the team, then a fresh forecast
        from .collectors.holidays import build_calendar
        from .reference import holiday_table

        t = today_ist()
        build_calendar(db, holiday_table(), t - timedelta(days=400), t + timedelta(days=60), "builtin")
        collectors.refresh(db, "holidays")
        forecast.run_forecast(db, run_date(), days=7)
    plan = current_plan(db)
    if plan and plan.status == "draft" and changed & {"buffer_pct", "buffer_mode", "substitution_pct", "leftover_salvage_pct",
                                                      "kitchen_type", "closed_weekdays"}:
        plan_engine.build_plan(db, plan.target_date, run_date(), rebuild=True)
    return back("/sources", "Settings saved")


# ------------------------------------------------------------------ Offline support and error pages
@app.get("/sw.js")
def service_worker():
    with open(os.path.join(HERE, "static", "sw.js"), encoding="utf-8") as f:
        body = f.read().replace("__VERSION__", STATIC_VERSION)
    return Response(body, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/offline", response_class=HTMLResponse)
def offline_page(request: Request, db: Session = Depends(get_db)):
    return render(request, "offline.html", db)


@app.get("/manifest.webmanifest")
def manifest(db: Session = Depends(get_db)):
    return JSONResponse(dict(name="AnnaLedger", short_name="AnnaLedger", start_url="/", display="standalone",
                             background_color="#F7F4EE", theme_color="#1F6B4A",
                             icons=[dict(src="/static/icon.svg", sizes="any", type="image/svg+xml", purpose="any maskable")]),
                        media_type="application/manifest+json")


from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith("/api/") or "text/html" not in request.headers.get("accept", ""):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    with session_scope() as db:
        return render(request, "error.html", db, status_code=exc.status_code, code=exc.status_code,
                      detail=exc.detail if exc.status_code != 404 else "")


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):
    log.exception("Unhandled error on %s", request.url.path)
    if request.url.path.startswith("/api/") or "text/html" not in request.headers.get("accept", ""):
        return JSONResponse({"detail": "Internal error"}, status_code=500)
    with session_scope() as db:
        return render(request, "error.html", db, status_code=500, code=500, detail="")


# ------------------------------------------------------------------ JSON API
def bin_auth(authorization: str | None = Header(None), x_api_key: str | None = Header(None)):
    if not bins.check_token(authorization, x_api_key):
        raise HTTPException(401, "missing or wrong bin access token", headers={"WWW-Authenticate": "Bearer"})


@app.post("/api/bin/events", dependencies=[Depends(bin_auth)])
def api_bin_event(ev: bins.BinEventIn, db: Session = Depends(get_db)):
    res = bins.ingest_event(db, ev)
    if res["status"] == "rejected":
        db.commit()  # keeps the device's last-seen time
        raise HTTPException(422, res["reason"])
    db.commit()
    return res


class BinBatchIn(BaseModel):
    events: list[bins.BinEventIn]


@app.post("/api/bin/events/batch", dependencies=[Depends(bin_auth)])
def api_bin_batch(batch: BinBatchIn, db: Session = Depends(get_db)):
    if len(batch.events) > 500:
        raise HTTPException(413, "send at most 500 events per batch")
    results = [bins.ingest_event(db, ev) for ev in batch.events]
    db.commit()
    return {"saved": sum(r["status"] == "saved" for r in results),
            "duplicates": sum(r["status"] == "duplicate" for r in results),
            "rejected": sum(r["status"] == "rejected" for r in results), "results": results}


@app.post("/api/bin/heartbeat", dependencies=[Depends(bin_auth)])
def api_bin_heartbeat(hb: bins.HeartbeatIn, db: Session = Depends(get_db)):
    bins.touch_device(db, hb.bin_id, firmware=hb.firmware_version, battery=hb.battery_pct, location=hb.location)
    db.commit()
    return {"ok": True}


@app.get("/api/bin/status", dependencies=[Depends(bin_auth)])
def api_bin_status(db: Session = Depends(get_db)):
    return [{**d, "last_seen": str(d["last_seen"]) if d["last_seen"] else None,
             "last_event_at": str(d["last_event_at"]) if d["last_event_at"] else None} for d in bins.device_status(db)]


class InboundMsg(BaseModel):
    sender: str
    text: str = ""
    media_url: str | None = None  # a photo, PDF or voice note, as the WhatsApp provider hosts it
    media_type: str | None = None  # e.g. image/jpeg, application/pdf, audio/ogg


@app.post("/api/whatsapp/inbound")
def api_whatsapp_inbound(msg: InboundMsg, db: Session = Depends(get_db)):
    if msg.media_url:
        return {"reply": whatsapp.handle_media(db, msg.sender, msg.media_url, msg.media_type or "", msg.text, run_date())}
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
def api_health(request: Request):
    if not SETUP["ready"]:
        return {"ok": True, "ready": False}
    with session_scope() as db:
        return {"ready": True, **_health(db)}


def _health(db: Session):
    return {"ok": True, "dishes": db.scalar(select(func.count()).select_from(Dish)),
            "last_plan": str(db.scalar(select(func.max(Plan.target_date))))}
