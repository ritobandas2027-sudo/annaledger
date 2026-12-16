"""Presentation helpers for the web screens: plain-language reasons, number formats,
buy-list grouping and price changes. Nothing here changes the forecast or the plan."""
import re
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .collectors.mandi import latest_price
from .models import Forecast, Plan, Purchase
from .util import get_float

SLOT_LABELS = {"breakfast": ("Breakfast", "नाश्ता"), "lunch": ("Lunch", "लंच"), "snacks": ("Snacks", "स्नैक्स")}


def group_in(x, d: int = 0) -> str:
    """Indian digit grouping without a currency sign: 1,23,456 (and 1,23,456.5 with d=1)."""
    if x is None:
        return "–"
    neg = float(x) < 0
    whole, _, frac = f"{abs(float(x)):.{d}f}".partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return ("-" if neg and float(x) != 0 else "") + whole + (f".{frac}" if frac else "")


def qty(x: float, unit: str) -> str:
    """Purchase quantity with a sensible number of decimals: 12 kg, 2.5 kg, 30 pc."""
    if x is None:
        return "–"
    unit = "L" if unit == "l" else unit
    if unit == "pc" or abs(x - round(x)) < 1e-9:
        return f"{group_in(round(x))} {unit}"
    return f"{group_in(x, 1)} {unit}"


# ------------------------------------------------------------------ reasons
_SHORT = [
    (re.compile(r"^Holiday: (.+)"), lambda m: m.group(1)),
    (re.compile(r"^Office headcount (\d+)% \(usually (\d+)%\)"),
     lambda m: "Fewer people in office" if float(m.group(1)) < float(m.group(2)) else "More people in office"),
    (re.compile(r"^Fasting period: (.+)"), lambda m: f"{m.group(1)} fasting"),
    (re.compile(r"^Rain expected"), lambda m: "Rain"),
    (re.compile(r"^Cold day"), lambda m: "Cold day"),
    (re.compile(r"^Up (\d+)% over the last week"), lambda m: "Selling more lately"),
    (re.compile(r"^Down (\d+)% over the last week"), lambda m: "Selling less lately"),
    (re.compile(r"^Cafe closed \((.+)\)"), lambda m: f"Closed: {m.group(1)}"),
    (re.compile(r"^Week before a major festival"), lambda m: "Festival week"),
    (re.compile(r"^Very poor air"), lambda m: "Smog"),
    (re.compile(r"^(.+): [+−-]?\d+% \((?:learned|first time)"), lambda m: m.group(1)),
]


def econ_line(line) -> str:
    """'Leftovers ≈ ₹110 · missed sales ≈ ₹54' for a plan line, or '' when the dish has no recipe cost."""
    from .util import inr

    if line.exp_leftover_value is None:
        return ""
    return f"Leftovers ≈ {inr(line.exp_leftover_value)} · missed sales ≈ {inr(line.exp_lost_margin)}"


def cover_line(line) -> str:
    if line.service_level is None:
        return ""
    return f"Enough on about {round(line.service_level * 10)} days in 10"


def short_reasons(reasons: list[str]) -> list[str]:
    out = []
    for r in reasons or []:
        for rx, fn in _SHORT:
            m = rx.match(r)
            if m:
                out.append(fn(m))
                break
    return out


def plain_reason(reasons: list[str], delta: float | None) -> str:
    """One line a manager reads at a glance, e.g. "Rain + holiday, +18%"."""
    tags = short_reasons(reasons)
    pct = "" if delta is None or abs(delta) < 0.05 else f"{delta * 100:+.0f}%".replace("-", "−")
    if tags:
        head = " + ".join([tags[0]] + [t[0].lower() + t[1:] for t in tags[1:3]])
        return f"{head}, {pct} vs usual" if pct else head
    if not pct:
        return "A normal day for this dish"
    return f"Recent sales point {'up' if delta > 0 else 'down'}, {pct} vs usual"


def usual_by_line(db: Session, plan: Plan) -> dict[tuple[int, str], float]:
    """Same-weekday average for each (dish, slot) from the forecast run behind the plan."""
    run = db.scalar(select(func.max(Forecast.run_date)).where(Forecast.target_date == plan.target_date))
    if run is None:
        return {}
    rows = db.execute(select(Forecast.dish_id, Forecast.slot, Forecast.baseline)
                      .where(Forecast.target_date == plan.target_date, Forecast.run_date == run)).all()
    return {(r.dish_id, r.slot): r.baseline for r in rows}


def plan_cards(db: Session, plan: Plan) -> dict[str, list[dict]]:
    usual = usual_by_line(db, plan)
    by_slot = defaultdict(list)
    for l in plan.lines:
        u = usual.get((l.dish_id, l.slot))
        delta = (l.forecast / u - 1) if u else None
        by_slot[l.slot].append(dict(line=l, usual=u, delta=delta, why=plain_reason(l.reasons, delta),
                                    tags=short_reasons(l.reasons)))
    out = {}
    for slot in SLOT_LABELS:
        if by_slot.get(slot):
            out[slot] = sorted(by_slot[slot], key=lambda c: -c["line"].final)
    return out


# ------------------------------------------------------------------ buy list
CATEGORY_NAMES = {"vegetable": "Vegetables", "dairy": "Dairy", "grain": "Grains and atta", "pulse": "Dals and pulses",
                  "bakery": "Bakery", "beverage": "Tea and beverages", "grocery": "Grocery", "oil": "Oil and ghee"}


def last_suppliers(db: Session) -> dict[int, str]:
    rows = db.execute(select(Purchase.ingredient_id, Purchase.supplier, Purchase.date)
                      .where(Purchase.status == "confirmed", Purchase.supplier != "")
                      .order_by(Purchase.date)).all()
    return {r.ingredient_id: r.supplier for r in rows}


def previous_prices(db: Session, plan: Plan) -> dict[int, float]:
    """Unit price per ingredient on the previous plan, or the mandi price a day earlier."""
    prev = db.scalars(select(Plan).where(Plan.target_date < plan.target_date).order_by(Plan.target_date.desc()).limit(1)).first()
    if prev is not None and prev.buy_lines:
        return {b.ingredient_id: b.unit_price for b in prev.buy_lines}
    markup = get_float(db, "mandi_markup", 1.35)
    out = {}
    for b in plan.buy_lines:
        ing = b.ingredient
        if ing.mandi_commodity and b.price_source.startswith("mandi"):
            _, d = latest_price(db, ing.mandi_commodity, on=plan.target_date - timedelta(days=1))
            if d is not None:
                p, _ = latest_price(db, ing.mandi_commodity, on=d - timedelta(days=1))
                if p is not None:
                    out[b.ingredient_id] = p * markup
    return out


def buy_groups(db: Session, plan: Plan) -> tuple[list[dict], list]:
    sup = last_suppliers(db)
    prev = previous_prices(db, plan)
    groups = defaultdict(list)
    skipped = []
    for b in plan.buy_lines:
        if b.to_buy <= 0:
            skipped.append(b)
            continue
        p0 = prev.get(b.ingredient_id)
        change = (b.unit_price / p0 - 1) if p0 else None
        name = sup.get(b.ingredient_id) or CATEGORY_NAMES.get(b.ingredient.category, b.ingredient.category.title())
        groups[name].append(dict(b=b, change=change, prev=p0))
    out = []
    for name, items in groups.items():
        items.sort(key=lambda x: -x["b"].cost)
        out.append(dict(name=name, items=items, total=sum(x["b"].cost for x in items)))
    out.sort(key=lambda g: -g["total"])
    skipped.sort(key=lambda b: b.ingredient.name)
    return out, skipped


def buy_message(kitchen: str, plan: Plan, groups: list[dict]) -> str:
    rows = [f"*Order for {plan.target_date:%a %d %b}*", kitchen, ""]
    for g in groups:
        rows.append(f"*{g['name']}*")
        for x in g["items"]:
            b = x["b"]
            rows.append(f"• {b.ingredient.name}: {qty(b.to_buy, b.ingredient.unit)}")
        rows.append("")
    return "\n".join(rows).strip()


def day_label(d: date, today: date) -> str:
    if d == today:
        return "Today"
    if d == today + timedelta(days=1):
        return "Tomorrow"
    if d == today - timedelta(days=1):
        return "Yesterday"
    return f"{d:%a %d %b}"
