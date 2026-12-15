"""Ask AnnaLedger: plain questions in, a worked answer out.

The manager types or says a question ("why is our paneer bill up?", "kal kitna banana hai?").
`answer()` picks what the question is about, runs the same engine the plan uses, and returns a
structured answer the Ask screen draws: the steps it checked, a short "read" with a confidence and
the sources behind it, charts, number tiles, and the next step to take.

No language model is needed: questions are matched by keywords (English, Hindi and Hinglish) and
every number comes from the kitchen's own data. Unknown questions get the list of things it can
answer, so nothing is made up.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import quote

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import ui
from ..models import MandiPrice, Plan, Purchase
from ..util import get_float, get_setting, inr, now_ist, today_ist
from . import accuracy, data, ledger, recommend
from . import waste as waste_engine

SUGGESTIONS = [
    "How much should we cook tomorrow?",
    "Why is our paneer bill up?",
    "What did we waste this week?",
    "How accurate was the forecast?",
    "What should I order tomorrow?",
    "Where can we save money?",
]

# keyword lists per topic; Hindi and Hinglish words sit beside English
TOPICS = {
    "cost": ["bill", "cost", "spend", "spending", "expensive", "price", "prices", "kharcha", "kharch", "mehenga",
             "mehnga", "mahanga", "rate", "bhav", "खर्च", "महंगा", "दाम", "बिल"],
    "plan": ["tomorrow", "cook", "plan", "prepare", "make", "kal", "banana", "banaye", "kitna", "portions",
             "कल", "बनाना", "प्लान"],
    "waste": ["waste", "wasted", "wastage", "bin", "leftover", "leftovers", "thrown", "bacha", "fenk", "barbad",
              "बर्बाद", "बचा", "फेंक"],
    "accuracy": ["accurate", "accuracy", "forecast", "right", "correct", "error", "target", "sahi", "सही"],
    "buy": ["buy", "order", "purchase", "kharid", "kharidna", "mangana", "supplier", "vendor", "खरीद"],
    "stock": ["stock", "inventory", "missing", "theft", "low", "count", "chori", "gayab", "स्टॉक", "गायब"],
    "ideas": ["save", "saving", "savings", "ideas", "idea", "reduce", "cut", "profit", "margin", "bachat", "बचत"],
    "sales": ["sales", "sold", "sell", "selling", "best", "popular", "revenue", "bikri", "becha", "बिक्री"],
}


# ------------------------------------------------------------------ helpers
def _words(q: str) -> list[str]:
    return re.findall(r"[\wऀ-ॿ]+", q.lower())


def _match_ingredient(db: Session, q: str):
    ql = q.lower()
    best = None
    for ing in data.ingredients(db).values():
        names = {ing.name.lower(), ing.name.lower().split(" (")[0]}
        names |= {w for w in ing.name.lower().replace("(", " ").replace(")", " ").split() if len(w) >= 4}
        for n in names:
            if n and re.search(r"\b" + re.escape(n) + r"\b", ql):
                if best is None or len(n) > best[1]:
                    best = (ing, len(n))
    return best[0] if best else None


def _match_dish(db: Session, q: str):
    ql = q.lower()
    for d in sorted(data.dishes(db).values(), key=lambda d: -len(d.name)):
        if d.name.lower() in ql:
            return d
    return None


def classify(db: Session, q: str) -> tuple[str, object]:
    words = _words(q)
    ing = _match_ingredient(db, q)

    def hit(k):  # "costs", "wasted", "ordering" match "cost", "waste", "order"
        return any(w == k or (len(k) >= 4 and k.isascii() and w.startswith(k)) for w in words)

    scores = {t: sum(1 for k in ks if hit(k)) for t, ks in TOPICS.items()}
    if ing is not None and (scores["cost"] or not any(scores.values())):
        return "cost", ing
    if scores["cost"] and not scores["buy"]:
        return "cost", None
    if scores["buy"] and scores["buy"] >= scores["plan"] - 1:
        return "buy", ing
    top = max(scores, key=lambda t: scores[t])
    if scores[top] == 0:
        return "unknown", None
    return top, ing


def _pct(a, b):
    return None if not b else a / b - 1


def _spct(x, d=0):
    if x is None:
        return "–"
    v = round(x * 100, d)
    return "0%" if v == 0 else f"{v:+.{d}f}%".replace("-", "−")


def _num(x, d=0):
    return ui.group_in(x, d)


def _greeting() -> str:
    h = now_ist().hour
    return "Good morning." if h < 12 else ("Good afternoon." if h < 17 else "Good evening.")


def _confidence(days_with_data: int, days_wanted: int, extra: float = 0.0) -> float:
    cov = min(1.0, days_with_data / max(1, days_wanted))
    return round(min(0.97, 0.55 + 0.38 * cov + extra), 2)


def _weeks(end: date, n: int) -> list[tuple[date, date]]:
    return [(end - timedelta(days=7 * (n - i) - 1), end - timedelta(days=7 * (n - i - 1))) for i in range(n)]


def _reply(q, topic, title, steps, blocks, read=None, followups=None):
    return dict(q=q, topic=topic, title=title, greeting=_greeting(), steps=steps, read=read, blocks=blocks,
                followups=[f for f in (followups or SUGGESTIONS) if f.lower() != q.lower()][:3])


def _wa(text: str) -> str:
    return "https://wa.me/?text=" + quote(text)


# ------------------------------------------------------------------ cost of one ingredient
def _sold_portions_using(db: Session, ing_id: int, start: date, end: date) -> tuple[float, float]:
    """(portions sold of dishes that use it, recipe need in purchase units for those portions)"""
    rec = data.recipe_units(db)
    users = {d: u for d, lines in rec.items() for i, u in lines if i == ing_id}
    s = data.sales(db, start, end)
    if s.empty or not users:
        return 0.0, 0.0
    s = s[s.dish_id.isin(users)]
    return float(s.qty.sum()), float(sum(r.qty * users[r.dish_id] for r in s.itertuples(index=False)))


def _cost_window(db: Session, ing, start: date, end: date) -> dict:
    p = data.purchases(db, start, end)
    p = p[p.ingredient_id == ing.id] if not p.empty else p
    qty = float(p.qty.sum()) if not p.empty else 0.0
    spend = float((p.qty * p.unit_price).sum()) if not p.empty else 0.0
    used = ledger.usage_by_day(db, start, end)
    used = float(used[used.ingredient_id == ing.id].used.sum()) if not used.empty else 0.0
    plates, need = _sold_portions_using(db, ing.id, start, end)
    return dict(qty=qty, spend=spend, price=(spend / qty if qty else None), used=used, plates=plates, need=need,
                bills=int(len(p)))


def _biggest_mover(db: Session, end: date):
    cur = data.purchases(db, end - timedelta(days=27), end)
    prev = data.purchases(db, end - timedelta(days=55), end - timedelta(days=28))
    if cur.empty:
        return None
    a = (cur.qty * cur.unit_price).groupby(cur.ingredient_id).sum()
    b = (prev.qty * prev.unit_price).groupby(prev.ingredient_id).sum() if not prev.empty else pd.Series(dtype=float)
    diff = a.sub(b, fill_value=0).sort_values(ascending=False)
    if diff.empty:
        return None
    return data.ingredients(db).get(int(diff.index[0]))


def _mandi_weekly(db: Session, commodity: str | None, weeks) -> list[float | None]:
    if not commodity:
        return [None] * len(weeks)
    out = []
    for a, b in weeks:
        v = db.scalar(select(func.avg(MandiPrice.modal_price)).where(
            MandiPrice.commodity == commodity, MandiPrice.date >= a, MandiPrice.date <= b))
        out.append(round(v / 100, 1) if v else None)  # ₹/quintal -> ₹/kg
    return out


def answer_cost(db: Session, q: str, ing) -> dict:
    end = data.last_trading_day(db, today_ist()) or today_ist()
    picked = ing is None
    if ing is None:
        ing = _biggest_mover(db, end)
        if ing is None:
            return answer_unknown(db, q, note="I don't have any bills yet, so I can't see what you spend. Upload purchases in Data first.")
    cur = _cost_window(db, ing, end - timedelta(days=27), end)
    prev = _cost_window(db, ing, end - timedelta(days=55), end - timedelta(days=28))
    unit = ing.unit
    steps = [f"Read {cur['bills'] + prev['bills']} {ing.name.lower()} bills from the last 8 weeks",
             f"Matched them against {_num(cur['plates'] + prev['plates'])} plates sold and your recipes",
             "Compared what you paid with mandi prices",
             "Checked cooking against sales, and the stock ledger"]
    if not cur["qty"]:
        return _reply(q, "cost", f"Why is the {ing.name.lower()} bill up?", steps,
                      [dict(type="text", text=f"I found no {ing.name.lower()} bills in the last 4 weeks, so the bill isn't up. "
                                              f"If you bought it, upload the bills in Data.")])

    dspend = cur["spend"] - prev["spend"]
    price_ch = _pct(cur["price"], prev["price"]) if prev["price"] else None
    qty_ch = _pct(cur["qty"], prev["qty"]) if prev["qty"] else None
    plates_ch = _pct(cur["plates"], prev["plates"]) if prev["plates"] else None
    price_eff = (cur["price"] - prev["price"]) * cur["qty"] if prev["price"] else 0.0
    vol_eff = dspend - price_eff
    per100 = (cur["qty"] / cur["plates"] * 100) if cur["plates"] else None
    target100 = (cur["need"] / cur["plates"] * 100) if cur["plates"] else None
    over = _pct(per100, target100) if per100 and target100 else None
    sales_eff = (cur["need"] - prev["need"]) * (prev["price"] or cur["price"])

    findings = []
    findings.append(dict(label=f"Supplier price {_spct(price_ch)}" if price_ch is not None else "Supplier price: new",
                         tone="bad" if (price_ch or 0) > 0.03 else "ok"))
    findings.append(dict(label=f"Plates sold {_spct(plates_ch)}" if plates_ch is not None else "Plates sold: new",
                         tone="neutral"))
    if over is not None:
        findings.append(dict(label=f"Bought vs recipe {_spct(over)}", tone="bad" if over > 0.10 else "ok"))

    # what explains most of the change
    parts = [("price", price_eff), ("sales", sales_eff), ("over", vol_eff - sales_eff)]
    main = max(parts, key=lambda p: p[1])[0] if dspend > 0 else None
    pc = price_ch or 0
    price_line = ("Your supplier's price hasn't moved." if abs(pc) < 0.03 else
                  f"Your supplier's price is {'down' if pc < 0 else 'only up'} {abs(pc):.0%}, so that's not it.")
    if dspend <= 0:
        verdict = (f"Good news: you spent {inr(abs(dspend))} less on {ing.name.lower()} in the last 4 weeks than the 4 weeks before.")
    elif main == "price":
        verdict = (f"Found it. You're paying {_spct(price_ch)} more per {unit} than a month ago. "
                   f"Usage is in line with what you sold.")
    elif main == "sales":
        verdict = (f"Found it. {price_line} "
                   f"You sold {abs(plates_ch or 0):.0%} more plates that use {ing.name.lower()}, so you bought more.")
        if (over or 0) > 0.10:
            verdict += f" On top of that, you buy {over:.0%} more than the recipes need for what you sold."
    else:
        verdict = (f"Found it. {price_line} "
                   f"You're buying {abs(over or 0):.0%} more {ing.name.lower()} than the recipes need for what you sold.")
    read = dict(text=f"Compared {cur['bills'] + prev['bills']} {ing.name.lower()} bills from the last 8 weeks with "
                     f"what you sold, your recipes and mandi prices.",
                confidence=_confidence(cur["bills"] + prev["bills"], 16, 0.02),
                sources=["Bills", "Sales", "Recipes", "Mandi"], findings=findings)

    weeks = _weeks(end, 8)
    labels, per_w, price_w = [], [], []
    for a, b in weeks:
        w = _cost_window(db, ing, a, b)
        labels.append(f"{b:%d %b}")
        per_w.append(round(w["qty"] / w["plates"] * 100, 2) if w["plates"] and w["qty"] else None)
        price_w.append(round(w["price"], 1) if w["price"] else None)
    mandi = _mandi_weekly(db, ing.mandi_commodity, weeks)
    markup = get_float(db, "mandi_markup", 1.35)
    blocks = []
    if picked:
        blocks.append(dict(type="text", text=f"Your biggest jump in spend over the last 4 weeks is **{ing.name}**, so I looked at that."))
    blocks.append(dict(type="text", text=verdict))
    blocks.append(dict(type="kpis", items=[
        dict(label="Change in spend", value=("+" if dspend > 0 else "−") + inr(abs(dspend)), note="last 4 weeks vs the 4 before",
             tone="bad" if dspend > 0 else "good"),
        dict(label="Price you pay", value=f"₹{cur['price']:,.0f}/{unit}", note=f"{_spct(price_ch)} vs last month",
             tone="bad" if (price_ch or 0) > 0.03 else "neutral"),
        dict(label="Bought per 100 plates", value=f"{_num(per100, 1)} {unit}" if per100 else "–",
             note=f"recipe needs {_num(target100, 1)} {unit}" if target100 else "no recipe yet",
             tone="bad" if (over or 0) > 0.10 else "neutral"),
    ]))
    if target100 and any(v is not None for v in per_w):
        high = [i for i, v in enumerate(per_w) if v is not None and v > target100 * 1.1]
        run = []  # the latest unbroken run of weeks above the recipe, shaded on the chart
        for i in range(len(per_w) - 1, -1, -1):
            if i in high:
                run.insert(0, i)
            elif run:
                break
        blocks.append(dict(type="chart", kind="line", title=f"{ing.name} bought per 100 plates, by week ({unit})",
                           labels=labels, series=[dict(label="Bought", data=per_w, tone="main")],
                           target=dict(value=round(target100, 2), label=f"Recipe {_num(target100, 1)} {unit}"), unit=unit,
                           highlight=[run[0], run[-1]] if run and len(run) < len(per_w) else None,
                           note=dict(text=(f"Above the recipe in {len(high)} of the last 8 weeks." if high else
                                           "Within 10% of the recipe every week."), tone="bad" if high else "good")))
    if any(v is not None for v in price_w):
        series = [dict(label="You paid", data=price_w, tone="main")]
        if any(v is not None for v in mandi):
            series.append(dict(label=f"Mandi × {markup:.2f}", data=[round(v * markup, 1) if v else None for v in mandi], tone="muted"))
        blocks.append(dict(type="chart", kind="line", title=f"Price per {unit}, by week (₹)", labels=labels, series=series, unit="₹",
                           end_labels=True,
                           note=dict(text=(f"You paid {_spct(price_ch)} more per {unit} than the month before." if (price_ch or 0) > 0.03
                                           else "Your price is steady."), tone="bad" if (price_ch or 0) > 0.03 else "good")))
    if dspend > 0 and main == "price":
        sup = ui.last_suppliers(db).get(ing.id, "")
        body = (f"Namaste{(' ' + sup) if sup else ''}, our {ing.name.lower()} rate has gone from ₹{prev['price']:,.0f} to "
                f"₹{cur['price']:,.0f} per {unit} this month. We buy about {_num(cur['qty'] / 4)} {unit} a week. "
                f"Can you hold last month's rate for us?")
        blocks.append(dict(type="choice", question="Should I draft a message to your supplier?",
                           sub="Asks them to hold last month's rate.",
                           options=[dict(label="Yes, draft it", reveal="draft"), dict(label="Show mandi prices", href="/insights?tab=prices"),
                                    dict(label="Not now", dismiss=True)]))
        blocks.append(dict(type="draft", id="draft", hidden=True, title=f"Message to {sup or 'supplier'}", body=body,
                           tag=f"saves about {inr(max(0.0, price_eff))} a month", share=_wa(body)))
    elif dspend > 0 and main == "over":
        extra = max(0.0, vol_eff - sales_eff)
        blocks.append(dict(type="text", text=f"Buying to the recipe would save about **{inr(extra)} a month**."))
        blocks.append(dict(type="choice", question="Want to see where it's going?",
                           options=[dict(label="Check stock losses", href="/inventory"), dict(label="See waste", ask="What did we waste this week?"),
                                    dict(label="Not now", dismiss=True)]))
    return _reply(q, "cost", f"Why is the {ing.name.lower()} bill {'up' if dspend > 0 else 'down'}?", steps, blocks, read,
                  ["What did we waste this week?", "What should I order tomorrow?", "Where can we save money?"])


# ------------------------------------------------------------------ tomorrow's plan
def answer_plan(db: Session, q: str, dish=None) -> dict:
    t = today_ist() + timedelta(days=1)
    plan = db.scalars(select(Plan).where(Plan.target_date == t)).first() or \
        db.scalars(select(Plan).order_by(Plan.target_date.desc())).first()
    steps = ["Read the last 8 weeks of sales", "Checked weather, holidays and office headcount",
             "Ran the forecast for every dish", "Worked out the buy list from your stock"]
    if plan is None:
        return _reply(q, "plan", "How much should we cook?", steps,
                      [dict(type="text", text="There's no plan yet. I build one every night by 10:30 pm, or you can build it now."),
                       dict(type="choice", question="Build tomorrow's plan now?", options=[dict(label="Build it", post="/run", fields={"refresh": "0"}),
                                                                                         dict(label="Not now", dismiss=True)])])
    cards = ui.plan_cards(db, plan)
    lines = [c for cs in cards.values() for c in cs]
    portions = sum(c["line"].final for c in lines)
    usual = sum(c["usual"] or 0 for c in lines)
    buys = [b for b in plan.buy_lines if b.to_buy > 0]
    buy_total = sum(b.cost for b in buys)
    moves = sorted([c for c in lines if c["usual"]], key=lambda c: -abs(c["line"].final - c["usual"]))[:4]
    day = ui.day_label(plan.target_date, today_ist())
    if dish is not None:
        c = next((c for c in lines if c["line"].dish_id == dish.id), None)
        if c:
            l = c["line"]
            blocks = [dict(type="text", text=f"Cook **{l.final} portions of {dish.name}** {day.lower()} ({l.cooked_kg} kg"
                                             f"{', ' + str(l.batches) + ' batches' if l.batches else ''}). {c['why']}."),
                      dict(type="kpis", items=[dict(label="To cook", value=_num(l.final), note=f"likely range {_num(l.low)}–{_num(l.high)}", tone="neutral"),
                                               dict(label="Usual", value=_num(c["usual"]) if c["usual"] else "–", note="same weekday, recent weeks", tone="neutral"),
                                               dict(label="Forecast", value=_num(l.forecast), note=(f"enough on about {round(l.service_level * 10)} days in 10" if l.service_level is not None
                                                                                              else f"+{plan.buffer_pct:.0f}% buffer on top"), tone="neutral")])]
            if l.reasons:
                blocks.append(dict(type="list", title="Why", items=[dict(title=r) for r in l.reasons]))
            return _reply(q, "plan", f"How much {dish.name} {day.lower()}?", steps, blocks, None,
                          ["How much should we cook tomorrow?", "What should I order tomorrow?"])
    ch = _pct(portions, usual)
    read = dict(text=f"Forecast {len(lines)} dishes for {plan.target_date:%a %d %b} from sales, weather, holidays and headcount.",
                confidence=_confidence(56, 56, -0.04), sources=["Sales", "Weather", "Holidays", "Stock"],
                findings=[dict(label=f"{_num(portions)} portions", tone="neutral"),
                          dict(label=f"{_spct(ch)} vs usual", tone="warn" if abs(ch or 0) > 0.1 else "ok"),
                          dict(label=f"{sum(1 for c in lines if c['line'].edited)} edited by you", tone="neutral")])
    blocks = [dict(type="text", text=f"{day}, cook **{_num(portions)} portions** across {len(lines)} dishes, "
                                     f"{_spct(ch)} vs a usual {plan.target_date:%A}. You'll need to buy **{inr(buy_total)}** of ingredients.")]
    if moves:
        blocks.append(dict(type="chart", kind="bar", title="Biggest changes vs usual (portions)",
                           labels=[c["line"].dish.name for c in moves],
                           series=[dict(label="Change", data=[round(c["line"].final - c["usual"]) for c in moves], tone="signed")],
                           note=dict(text="; ".join(f"{c['line'].dish.name}: {c['why']}" for c in moves[:2]), tone="neutral")))
    blocks.append(dict(type="kpis", items=[
        dict(label="To cook", value=_num(portions), note=f"{len(lines)} dishes", tone="neutral"),
        dict(label="To buy", value=inr(buy_total), note=f"{len(buys)} items", tone="neutral"),
        dict(label="Status", value="Approved" if plan.status == "approved" else "Waiting", note=("by " + plan.approved_by) if plan.approved_by else "for your OK",
             tone="good" if plan.status == "approved" else "warn")]))
    if plan.status != "approved":
        blocks.append(dict(type="choice", question="Should I approve this plan?", sub="The kitchen can start prep and you get the buy list.",
                           options=[dict(label="Yes, approve it", post=f"/plan/{plan.id}/approve", fields={"who": get_setting(db, "approver_role") or "Manager"}),
                                    dict(label="Let me edit first", href="/"), dict(label="Show the buy list", href=f"/buy?d={plan.target_date}")]))
    else:
        blocks.append(dict(type="choice", question="It's approved. Send the order?", options=[
            dict(label="Open the buy list", href=f"/buy?d={plan.target_date}"), dict(label="Not now", dismiss=True)]))
    return _reply(q, "plan", f"How much should we cook {day.lower()}?", steps, blocks, read,
                  ["What should I order tomorrow?", "How accurate was the forecast?", "What did we waste this week?"])


# ------------------------------------------------------------------ waste
def answer_waste(db: Session, q: str) -> dict:
    end = data.last_trading_day(db, today_ist()) or today_ist()
    df = waste_engine.daily_series(db, end - timedelta(days=27), end)
    steps = ["Compared what was cooked with what sold, every day", "Read the stock ledger for losses",
             "Added up bin weights by source", "Priced everything at what you paid"]
    if df.empty or df.total_value.sum() == 0:
        return _reply(q, "waste", "What did we waste this week?", steps,
                      [dict(type="text", text="I can't see any waste yet. It shows up once I have what you cooked and what you sold.")])
    df["d"] = pd.to_datetime(df.date)
    open_days = df[df.total_value > 0]
    wk = open_days[open_days.date > end - timedelta(days=7)]
    pw = open_days[(open_days.date <= end - timedelta(days=7)) & (open_days.date > end - timedelta(days=14))]
    w, p = float(wk.total_value.sum()), float(pw.total_value.sum())
    ch = _pct(w, p)
    tops = defaultdict(float)
    for d in wk.date:
        r = waste_engine.report(db, d)
        for t in r["top_dishes"]:
            tops[t["dish"]] += t["value"]
    top = sorted(tops.items(), key=lambda x: -x[1])[:5]
    avg = float(open_days.total_value.mean())
    labels = [f"{d:%d %b}" for d in open_days.date]
    vals = [round(v) for v in open_days.total_value]
    hi = [i for i, v in enumerate(vals) if v > avg * 1.25]
    unsold = float(wk.unsold_value.sum())
    read = dict(text=f"Checked {len(open_days)} days of cooking, sales, stock counts and bin weights.",
                confidence=_confidence(len(open_days), 24), sources=["Sales", "Production", "Stock", "Bin"],
                findings=[dict(label=f"This week {_spct(ch)}", tone="bad" if (ch or 0) > 0.05 else "ok"),
                          dict(label=f"Unsold food {inr(unsold)}", tone="warn"),
                          dict(label=f"Stock gaps {inr(float(wk.inventory_value.sum()))}", tone="neutral")])
    blocks = [dict(type="text", text=f"You lost **{inr(w)}** to waste in the last 7 days, {_spct(ch)} on the week before. "
                                     + (f"**{top[0][0]}** was the biggest at {inr(top[0][1])}." if top else "")),
              dict(type="chart", kind="line", title="Waste per day, last 4 weeks (₹)", labels=labels,
                   series=[dict(label="Waste", data=vals, tone="bad")], target=dict(value=round(avg), label=f"Avg {inr(avg)}"), unit="₹",
                   highlight=[hi[-1], hi[-1]] if hi else None,
                   note=dict(text=f"About {inr(avg * 26)} a month at this rate.", tone="bad")),
              dict(type="kpis", items=[dict(label="This week", value=inr(w), note=f"{_spct(ch)} vs last week", tone="bad" if (ch or 0) > 0 else "good"),
                                       dict(label="Unsold food", value=inr(unsold), note="cooked but not sold", tone="neutral"),
                                       dict(label="Per open day", value=inr(w / max(1, len(wk))), note=f"{len(wk)} days", tone="neutral")])]
    if top:
        blocks.append(dict(type="list", title="Where it went, this week", items=[dict(title=n, value=inr(v)) for n, v in top]))
    over = [r for r in recommend.recommendations(db, today_ist()) if r["kind"] in ("Over-cooking", "Portion size")]
    if over:
        blocks.append(dict(type="text", text=f"{over[0]['action']}. That's {over[0]['impact']}."))
    blocks.append(dict(type="choice", question="What next?", options=[dict(label="See tomorrow's plan", href="/"),
                       dict(label="Open waste report", href="/insights?tab=waste"), dict(label="Where can we save?", ask="Where can we save money?")]))
    return _reply(q, "waste", "What did we waste this week?", steps, blocks, read,
                  ["Where can we save money?", "How much should we cook tomorrow?", "Where is stock going missing?"])


# ------------------------------------------------------------------ accuracy
def answer_accuracy(db: Session, q: str) -> dict:
    end = data.last_trading_day(db, today_ist()) or today_ist()
    sr = accuracy.series(db, end - timedelta(days=27), end)
    steps = ["Matched every next-day forecast with what actually sold", "Did the same for the kitchen's own plan",
             "Worked out the error per day and per dish"]
    if sr.empty:
        return _reply(q, "accuracy", "How accurate was the forecast?", steps,
                      [dict(type="text", text="Not enough history yet. Accuracy shows up after a few days of forecasts and sales.")])
    tot = sr.actual.sum()
    ours = float(sr.abs_f.sum() / tot)
    theirs = float(sr.abs_c.sum() / tot) if sr.abs_c.notna().all() else None
    day = accuracy.day_summary(db, end)
    worst = accuracy.per_dish(db, end - timedelta(days=27), end)[:3]
    labels = [f"{d:%d %b}" for d in sr.date]
    series = [dict(label="AnnaLedger", data=[round(v * 100, 1) for v in sr.wape], tone="good")]
    if theirs is not None:
        series.append(dict(label="Kitchen's own plan", data=[round(v * 100, 1) for v in sr.wape_cafe], tone="bad"))
    read = dict(text=f"Compared {len(sr)} days of forecasts and the kitchen's own plan with real sales.",
                confidence=_confidence(len(sr), 24), sources=["Forecasts", "Sales", "Production"],
                findings=[dict(label=f"Error {ours:.0%}", tone="ok" if ours < 0.15 else "warn")]
                + ([dict(label=f"Kitchen plan {theirs:.0%}", tone="bad")] if theirs is not None else []))
    blocks = [dict(type="text", text=f"Over the last 4 weeks the forecast was off by **{ours:.0%}** on average"
                                     + (f", against {theirs:.0%} for the kitchen's own plan." if theirs is not None else ".")
                                     + (f" Yesterday {day['within10']} of {day['dishes']} dishes were within 10%." if day["dishes"] else "")),
              dict(type="chart", kind="line", title="Daily error, last 4 weeks (%)", labels=labels, series=series, unit="%", end_labels=True,
                   note=dict(text="Lower is better.", tone="good")),
              dict(type="kpis", items=[dict(label="Forecast error", value=f"{ours:.0%}", note="last 4 weeks", tone="good" if ours < 0.15 else "neutral"),
                                       dict(label="Kitchen's own plan", value=f"{theirs:.0%}" if theirs is not None else "–", note="same days", tone="neutral"),
                                       dict(label="On target yesterday", value=f"{day['within10']}/{day['dishes']}" if day["dishes"] else "–",
                                            note="dishes within 10%", tone="neutral")])]
    if worst:
        blocks.append(dict(type="list", title="Hardest dishes to call", items=[
            dict(title=w["dish"], sub=("runs high" if w["bias"] > 0.03 else "runs low" if w["bias"] < -0.03 else "no bias"),
                 value=f"{w['wape']:.0%}") for w in worst]))
    return _reply(q, "accuracy", "How accurate was the forecast?", steps, blocks, read,
                  ["How much should we cook tomorrow?", "What did we waste this week?"])


# ------------------------------------------------------------------ buy list
def answer_buy(db: Session, q: str) -> dict:
    t = today_ist() + timedelta(days=1)
    plan = db.scalars(select(Plan).where(Plan.target_date == t)).first() or \
        db.scalars(select(Plan).order_by(Plan.target_date.desc())).first()
    steps = ["Took tomorrow's plan", "Turned portions into ingredients with your recipes",
             "Took off what's in stock", "Rounded up to pack sizes and priced it"]
    if plan is None:
        return answer_plan(db, q)
    groups, _ = ui.buy_groups(db, plan)
    total = sum(g["total"] for g in groups)
    items = sum(len(g["items"]) for g in groups)
    ups = sorted([x for g in groups for x in g["items"] if (x["change"] or 0) >= 0.05], key=lambda x: -x["change"])
    naive = sum(b.naive_buy * b.unit_price for b in plan.buy_lines)
    read = dict(text=f"Built from {len(plan.lines)} dishes, your recipes, tonight's stock and the latest prices.",
                confidence=_confidence(1, 1, -0.06), sources=["Plan", "Recipes", "Stock", "Prices"],
                findings=[dict(label=f"{items} items", tone="neutral"),
                          dict(label=f"{len(ups)} prices up 5%+", tone="bad" if ups else "ok")])
    blocks = [dict(type="text", text=f"For {plan.target_date:%a %d %b}, order **{items} items for {inr(total)}** from {len(groups)} suppliers."
                                     + (f" Your usual way of ordering would buy about {inr(naive)}." if naive > total * 1.02 else "")),
              dict(type="chart", kind="bar", title="Order by supplier (₹)", labels=[g["name"] for g in groups[:6]],
                   series=[dict(label="Order", data=[round(g["total"]) for g in groups[:6]], tone="main")], unit="₹")]
    if ups:
        blocks.append(dict(type="list", title="Prices that went up", items=[
            dict(title=x["b"].ingredient.name, sub=f"₹{x['b'].unit_price:,.0f}/{x['b'].ingredient.unit}", value=_spct(x["change"]), tone="bad")
            for x in ups[:4]]))
    msg = ui.buy_message(get_setting(db, "kitchen_name"), plan, groups)
    blocks.append(dict(type="choice", question="Should I get the order ready to send?", sub="Opens WhatsApp with the list, grouped by supplier.",
                       options=[dict(label="Yes, draft it", reveal="draft"), dict(label="Open the buy list", href=f"/buy?d={plan.target_date}"),
                                dict(label="Not now", dismiss=True)]))
    blocks.append(dict(type="draft", id="draft", hidden=True, title="Order on WhatsApp", body=msg, tag=f"{items} items · {inr(total)}", share=_wa(msg)))
    return _reply(q, "buy", "What should I order tomorrow?", steps, blocks, read,
                  ["Why is our paneer bill up?", "How much should we cook tomorrow?"])


# ------------------------------------------------------------------ stock
def answer_stock(db: Session, q: str) -> dict:
    end = data.last_trading_day(db, today_ist()) or today_ist()
    led = ledger.ingredient_ledger(db, end - timedelta(days=13), end)
    steps = ["Opened the stock ledger for 14 days", "Opening + bought − used, per ingredient per day",
             "Compared it with your counts", "Priced the gaps"]
    gaps = led.dropna(subset=["gap"]) if not led.empty else led
    if gaps.empty:
        return _reply(q, "stock", "Where is stock going missing?", steps,
                      [dict(type="text", text="I need stock counts to see losses. Count tonight's stock on the Stock screen."),
                       dict(type="choice", question="Count stock now?", options=[dict(label="Open stock count", href="/inventory"), dict(label="Not now", dismiss=True)])])
    g = gaps[gaps.gap > 0].groupby(["ingredient", "unit"], as_index=False).agg(gap=("gap", "sum"), value=("gap_value", "sum"),
                                                                                 days=("gap", "count")).sort_values("value", ascending=False)
    total = float(g.value.sum())
    by_day = gaps.assign(v=gaps.gap_value.clip(lower=0)).groupby("date").v.sum()
    blocks = [dict(type="text", text=f"Over the last 14 days, **{inr(total)}** of stock is unaccounted for: bought, not used by any recipe, "
                                     f"and not on the shelf. " + (f"**{g.iloc[0].ingredient}** is the biggest gap." if len(g) else "")),
              dict(type="chart", kind="bar", title="Unaccounted stock per day (₹)", labels=[f"{d:%d %b}" for d in by_day.index],
                   series=[dict(label="Gap", data=[round(v) for v in by_day.values], tone="bad")], unit="₹",
                   note=dict(text="Spoilage, over-use or loss. Count weekly to narrow it down.", tone="neutral")),
              dict(type="list", title="Biggest gaps", items=[dict(title=r.ingredient, sub=f"{ui.qty(r.gap, r.unit)} over {r.days} days",
                                                                 value=inr(r.value), tone="bad") for r in g.head(5).itertuples(index=False)]),
              dict(type="choice", question="What next?", options=[dict(label="Open stock", href="/inventory"),
                                                                  dict(label="What did we waste?", ask="What did we waste this week?")])]
    read = dict(text="Ran opening + bought − used against your counts for every ingredient.",
                confidence=_confidence(int(gaps.date.nunique()), 14), sources=["Bills", "Recipes", "Counts"],
                findings=[dict(label=f"{len(g)} items short", tone="bad" if len(g) else "ok")])
    return _reply(q, "stock", "Where is stock going missing?", steps, blocks, read)


# ------------------------------------------------------------------ ideas
def answer_ideas(db: Session, q: str) -> dict:
    recs = recommend.recommendations(db, today_ist())
    steps = ["Looked at 4 weeks of sales, cooking and plate waste", "Checked food cost against menu prices",
             "Scanned mandi prices for spikes and dips"]
    if not recs:
        return _reply(q, "ideas", "Where can we save money?", steps,
                      [dict(type="text", text="Nothing stands out right now. I'll tell you as soon as something does.")])
    recs = sorted(recs, key=lambda r: -r["priority"])[:4]
    blocks = [dict(type="text", text=f"I found {len(recs)} things worth doing. The first one matters most."),
              dict(type="list", title="Ideas, most valuable first", items=[
                  dict(title=r["action"], sub=r["evidence"], value=r["impact"].replace("about ", "≈ "), tag=r["kind"]) for r in recs]),
              dict(type="choice", question="Want the full list?", options=[dict(label="Open ideas", href="/insights?tab=ideas"),
                                                                          dict(label="Not now", dismiss=True)])]
    read = dict(text="Looked for over-cooking, plate waste, low-margin dishes and price moves.",
                confidence=_confidence(28, 28, -0.08), sources=["Sales", "Production", "Bin", "Mandi"],
                findings=[dict(label=r["kind"], tone="neutral") for r in recs[:3]])
    return _reply(q, "ideas", "Where can we save money?", steps, blocks, read)


# ------------------------------------------------------------------ sales
def answer_sales(db: Session, q: str) -> dict:
    end = data.last_trading_day(db, today_ist()) or today_ist()
    s = data.sales(db, end - timedelta(days=27), end)
    steps = ["Read 4 weeks of sales", "Compared this week with last week", "Ranked dishes by revenue"]
    if s.empty:
        return answer_unknown(db, q, note="I don't have sales yet. Upload them in Data.")
    s["rev"] = s.qty * s.price
    by_day = s.groupby("date").rev.sum()
    wk = s[s.date > end - timedelta(days=7)]
    pw = s[(s.date <= end - timedelta(days=7)) & (s.date > end - timedelta(days=14))]
    ch = _pct(wk.rev.sum(), pw.rev.sum())
    names = data.dishes(db)
    top = wk.groupby("dish_id").agg(rev=("rev", "sum"), qty=("qty", "sum")).sort_values("rev", ascending=False).head(5)
    blocks = [dict(type="text", text=f"You sold **{inr(wk.rev.sum())}** in the last 7 days ({_num(wk.qty.sum())} plates), {_spct(ch)} on the week before."),
              dict(type="chart", kind="line", title="Sales per day, last 4 weeks (₹)", labels=[f"{d:%d %b}" for d in by_day.index],
                   series=[dict(label="Sales", data=[round(v) for v in by_day.values], tone="good")], unit="₹",
                   note=dict(text=f"Best day: {by_day.idxmax():%a %d %b}, {inr(by_day.max())}.", tone="good")),
              dict(type="list", title="Top dishes this week", items=[dict(title=names[i].name, sub=f"{_num(r.qty)} plates", value=inr(r.rev))
                                                                      for i, r in top.iterrows() if i in names])]
    read = dict(text="Read every sale from the last 4 weeks.", confidence=_confidence(int(by_day.size), 24), sources=["Sales"],
                findings=[dict(label=f"Week {_spct(ch)}", tone="ok" if (ch or 0) >= 0 else "bad")])
    return _reply(q, "sales", "How are sales doing?", steps, blocks, read)


def answer_unknown(db: Session, q: str, note: str = "") -> dict:
    text = note or ("I can't answer that one yet. I'm best at tomorrow's plan, what to buy, waste, stock, costs and the forecast. "
                    "Try one of these:")
    return _reply(q, "unknown", q.strip().rstrip("?") + "?", [], [dict(type="text", text=text)], None, SUGGESTIONS)


def answer(db: Session, q: str) -> dict:
    q = (q or "").strip()[:300]
    if not q:
        return answer_unknown(db, q)
    topic, ent = classify(db, q)
    dish = _match_dish(db, q)
    if topic == "cost":
        return answer_cost(db, q, ent)
    if topic == "plan":
        return answer_plan(db, q, dish)
    fn = dict(waste=answer_waste, accuracy=answer_accuracy, buy=answer_buy, stock=answer_stock, ideas=answer_ideas,
              sales=answer_sales).get(topic)
    return fn(db, q) if fn else answer_unknown(db, q)


# ------------------------------------------------------------------ the morning brief
def brief(db: Session, limit: int = 3) -> list[dict]:
    """Things worth knowing tonight, found without being asked. Each card: label, headline, one line,
    a tiny series to sketch, and two actions."""
    out = []
    end = data.last_trading_day(db, today_ist())
    if end is None:
        return out
    try:
        df = waste_engine.daily_series(db, end - timedelta(days=13), end)
        df = df[df.total_value > 0]
        if len(df) >= 6:
            wk, pw = df[df.date > end - timedelta(days=7)], df[df.date <= end - timedelta(days=7)]
            ch = _pct(wk.total_value.mean(), pw.total_value.mean()) if len(pw) else None
            if ch is not None:
                out.append(dict(label="Waste", tone="bad" if ch > 0 else "good",
                                title=(f"Waste is {_spct(ch)} on last week." if abs(ch) >= 0.03 else "Waste is flat on last week."),
                                text=f"{inr(wk.total_value.sum())} lost in the last 7 days.", spark=[round(v) for v in df.total_value],
                                ask="What did we waste this week?", action=("See where", "/insights?tab=waste"), prio=abs(ch)))
    except Exception:  # a brief card must never break the plan page
        pass
    try:
        mover = _biggest_mover(db, end)
        if mover is not None:
            cur = _cost_window(db, mover, end - timedelta(days=27), end)
            prev = _cost_window(db, mover, end - timedelta(days=55), end - timedelta(days=28))
            d = cur["spend"] - prev["spend"]
            if d > 0:
                weeks = _weeks(end, 6)
                spark = [round(_cost_window(db, mover, a, b)["spend"]) for a, b in weeks]
                out.append(dict(label="Costs", tone="bad", title=f"{mover.name} spend is up {inr(d)}.",
                                text="Last 4 weeks against the 4 before.", spark=spark,
                                ask=f"Why is our {mover.name.lower()} bill up?", action=("Open buy list", "/buy"), prio=0.5))
    except Exception:
        pass
    try:
        sr = accuracy.series(db, end - timedelta(days=13), end)
        if not sr.empty:
            ours = float(sr.abs_f.sum() / sr.actual.sum())
            out.append(dict(label="Forecast", tone="good" if ours < 0.15 else "warn",
                            title=f"Forecast is within {ours:.0%} over two weeks.",
                            text="Off by this much on average, across every dish.", spark=[round(v * 100, 1) for v in sr.wape],
                            ask="How accurate was the forecast?", action=("See accuracy", "/insights?tab=accuracy"), prio=0.2))
    except Exception:
        pass
    out.sort(key=lambda c: -c["prio"])
    return out[:limit]
