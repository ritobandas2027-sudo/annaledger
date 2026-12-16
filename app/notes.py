"""Short notes in, rows out: "aaj dal makhani 120, rajma 80 bana" -> two production rows.

The deck's promise is "no typing": the cook says what was cooked, what is left in the store and
what was thrown, by WhatsApp voice note or into the phone. This module turns that text (typed,
dictated in the browser, or a voice note transcribed by Sarvam) into rows of the same upload kinds
the CSV import uses, so it goes through the same checks and lands in the same tables.

Rules, not a model, so it works with no keys and never invents a number:

* what kind of note: words like cooked / banaya, stock / bacha, bought / kharida, waste / phenka,
  recipe. Without one, items that match dishes are taken as cooked, ingredients as stock.
* which day: "kal" / "yesterday" means yesterday; otherwise today.
* which meal: breakfast / nashta, lunch, snacks / shaam; otherwise the dish's first meal.
* items: "<name> <number> [unit]" or "<number> [unit] <name>", split on commas, new lines, "aur", "and".
  Names are matched loosely to the menu and ingredient list; Hindi number words up to sau (100) work.

Anything it cannot match is listed back, never guessed. With Claude credentials set, a note the rules
could not read at all is passed to Claude as a fallback (engine-free: it only returns rows).
"""
import difflib
import re
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import SLOTS, Dish, Ingredient

KIND_WORDS = {
    "production": ("cooked", "cook", "made", "prepared", "banaya", "banaye", "banai", "bana", "bani", "bane", "pakaya", "production"),
    "stock": ("stock", "bacha", "bachi", "bache", "left", "count", "closing", "store", "godown"),
    "purchases": ("bought", "buy", "kharida", "kharidi", "kharide", "aaya", "aayi", "purchase", "liya", "mangaya"),
    "waste": ("waste", "wasted", "thrown", "threw", "phenka", "phenki", "fenka", "fenki", "phek", "kharab", "spoiled", "bin"),
    "recipes": ("recipe", "recipes", "per plate", "per portion"),
}
SLOT_WORDS = {"breakfast": ("breakfast", "nashta", "naashta", "subah"), "lunch": ("lunch", "dopahar", "khana"),
              "snacks": ("snacks", "snack", "shaam", "evening", "hi-tea", "chai time")}
NUMBER_WORDS = {
    "ek": 1, "one": 1, "do": 2, "two": 2, "teen": 3, "three": 3, "char": 4, "chaar": 4, "four": 4, "paanch": 5, "panch": 5,
    "five": 5, "chhe": 6, "che": 6, "six": 6, "saat": 7, "seven": 7, "aath": 8, "eight": 8, "nau": 9, "nine": 9, "das": 10,
    "ten": 10, "bees": 20, "twenty": 20, "tees": 30, "thirty": 30, "chalis": 40, "chaalis": 40, "forty": 40, "pachas": 50,
    "pachaas": 50, "fifty": 50, "saath": 60, "sixty": 60, "sattar": 70, "seventy": 70, "assi": 80, "eighty": 80,
    "nabbe": 90, "ninety": 90, "sau": 100, "hundred": 100, "dedh": 1.5, "dhai": 2.5, "aadha": 0.5, "half": 0.5,
}
UNITS = {"kg": ("kg", 1.0), "kgs": ("kg", 1.0), "kilo": ("kg", 1.0), "किलो": ("kg", 1.0), "g": ("kg", 0.001), "gm": ("kg", 0.001),
         "gms": ("kg", 0.001), "gram": ("kg", 0.001), "grams": ("kg", 0.001), "l": ("l", 1.0), "ltr": ("l", 1.0),
         "litre": ("l", 1.0), "liter": ("l", 1.0), "ml": ("l", 0.001), "pc": ("pc", 1.0), "pcs": ("pc", 1.0),
         "piece": ("pc", 1.0), "pieces": ("pc", 1.0), "plate": ("plate", 1.0), "plates": ("plate", 1.0),
         "portion": ("plate", 1.0), "portions": ("plate", 1.0), "packet": ("pc", 1.0), "dozen": ("pc", 12.0)}
DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
FILLER = {"aaj", "today", "kal", "yesterday", "and", "aur", "hai", "hain", "tha", "the", "thi", "ka", "ki", "ke", "me",
          "mein", "se", "for", "of", "the", "was", "were", "we", "humne", "maine", "total", "approx", "around", "lagbhag"}
NUM_RX = r"(\d+(?:\.\d+)?)"


def _norm(text: str) -> str:
    return text.translate(DEVANAGARI_DIGITS).lower()


def _number_words(part: str) -> str:
    """'paneer do kilo' -> 'paneer 2 kilo'. Only in a part with no digits, so 'do pyaza 40' stays a dish name."""
    if re.search(r"\d", part):
        return part
    for w, n in NUMBER_WORDS.items():
        if re.search(rf"\b{re.escape(w)}\b", part):
            return re.sub(rf"\b{re.escape(w)}\b", str(n), part, count=1)
    return part


def detect_kind(t: str) -> str | None:
    words = set(re.findall(r"[a-zऀ-ॿ]+", t))
    for kind, kw in KIND_WORDS.items():
        if any((k in words) if " " not in k else (k in t) for k in kw):
            return kind
    return None


def detect_day(t: str, today: date) -> date:
    if re.search(r"\b(kal|yesterday)\b", t):
        return today - timedelta(days=1)
    return today


def detect_slot(t: str) -> str | None:
    for slot, kw in SLOT_WORDS.items():
        if any(re.search(rf"\b{re.escape(k)}\b", t) for k in kw):
            return slot
    return None


def _strip_words(name: str) -> str:
    stop = set(FILLER)
    for kw in list(KIND_WORDS.values()) + list(SLOT_WORDS.values()):
        stop |= set(kw)
    return " ".join(w for w in re.findall(r"[a-zऀ-ॿ()]+", name) if w not in stop and w not in UNITS).strip()


def split_items(t: str) -> list[tuple[str, float, str | None]]:
    """[(name, number, unit or None)]"""
    out = []
    for part in re.split(r"[,;\n]|\s+aur\s+|\s+and\s+|\s+&\s+", t):
        part = _number_words(part.strip(" .:-"))
        if not part:
            continue
        m = re.search(rf"{NUM_RX}\s*([a-zऀ-ॿ]+)?", part)
        if not m:
            continue
        num = float(m.group(1))
        unit = m.group(2) if m.group(2) in UNITS else None
        name = (part[:m.start()] + " " + part[m.end() if unit else m.end(1):]).strip()
        name = _strip_words(name)
        if name:
            out.append((name, num, unit))
    return out


def _match(name: str, choices: dict, cutoff: float = 0.6):
    if name in choices:
        return choices[name], 1.0
    # a choice that contains the spoken name, or the other way round ("paneer" -> "Paneer butter masala")
    contains = [k for k in choices if name in k or k in name]
    if len(contains) == 1:
        return choices[contains[0]], 0.8
    m = difflib.get_close_matches(name, list(choices), n=1, cutoff=cutoff)
    if m:
        return choices[m[0]], difflib.SequenceMatcher(None, name, m[0]).ratio()
    return None, 0.0


def parse(db: Session, text: str, today: date, kind: str | None = None) -> dict:
    """{'kind', 'day', 'rows': [upload rows], 'unmatched': [names], 'matched': [(said, matched)]}"""
    t = _norm(text)
    kind = kind or detect_kind(t)
    day = detect_day(t, today)
    slot = detect_slot(t)
    dishes = {d.name.lower(): d for d in db.scalars(select(Dish).where(Dish.active.is_(True)))}
    ings = {i.name.lower(): i for i in db.scalars(select(Ingredient))}
    items = split_items(t)
    if kind is None:  # decide by what the names match
        nd = sum(1 for n, _, _ in items if _match(n, dishes)[0] is not None)
        ni = sum(1 for n, _, _ in items if _match(n, ings)[0] is not None)
        kind = "production" if nd >= ni and nd else ("stock" if ni else "production")
    rows, unmatched, matched = [], [], []
    if kind == "recipes":
        return _parse_recipe(t, dishes, ings, day)
    for name, num, unit in items:
        if kind in ("production", "waste"):
            d, _ = _match(name, dishes)
            if d is None and kind == "waste":
                i, _ = _match(name, ings)
                if i is not None:
                    u, f = UNITS.get(unit or "kg", ("kg", 1.0))
                    rows.append(dict(date=day.isoformat(), item=i.name, kg=round(num * f, 3), source="kitchen"))
                    matched.append((name, i.name))
                    continue
            if d is None:
                unmatched.append(name)
                continue
            matched.append((name, d.name))
            if kind == "production":
                s = slot if slot in d.slot_list else d.slot_list[0] if d.slot_list else "lunch"
                portions = num if unit in (None, "plate", "plates", "portion", "portions") else num * UNITS[unit][1] * 1000 / d.portion_g
                rows.append(dict(date=day.isoformat(), slot=s, dish=d.name, cooked=round(portions)))
            else:
                kg = num * UNITS[unit][1] if unit and UNITS[unit][0] == "kg" else num * d.portion_g / 1000
                rows.append(dict(date=day.isoformat(), item=d.name, kg=round(kg, 3), source="kitchen"))
        else:  # stock, purchases: ingredients in their purchase unit
            i, _ = _match(name, ings)
            if i is None:
                unmatched.append(name)
                continue
            matched.append((name, i.name))
            qty = num
            if unit:
                u, f = UNITS[unit]
                qty = num * f if u in ("kg", "l") or i.unit == "pc" else num
            row = dict(date=day.isoformat(), ingredient=i.name, qty=round(qty, 3))
            rows.append(row)
    return dict(kind=kind, day=day, rows=rows, unmatched=unmatched, matched=matched)


def _parse_recipe(t: str, dishes: dict, ings: dict, day: date) -> dict:
    """'recipe dal makhani: urad dal 60 g, butter 10 g, cream 15 ml' -> recipe rows (grams per portion)."""
    head, _, body = t.partition(":")
    dish_name = _strip_words(head)
    d, _ = _match(dish_name, dishes)
    rows, unmatched, matched = [], [], []
    if d is None:
        return dict(kind="recipes", day=day, rows=[], unmatched=[dish_name or "(dish name)"], matched=[])
    for name, num, unit in split_items(body or t):
        i, _ = _match(name, ings)
        ing_name = i.name if i else name.strip().capitalize()
        if i is None:
            unmatched.append(name)  # shown as "new ingredient", still importable
        else:
            matched.append((name, i.name))
        u, f = UNITS.get(unit or "g", ("kg", 0.001))
        grams = num if u == "pc" else num * f * 1000
        rows.append(dict(dish=d.name, ingredient=ing_name, qty_per_portion=round(grams, 1),
                         unit="pc" if u == "pc" else "kg"))
    return dict(kind="recipes", day=day, rows=rows, unmatched=unmatched, matched=matched)


def summary(res: dict) -> str:
    labels = {"production": "cooked", "stock": "stock count", "purchases": "bought", "waste": "thrown away", "recipes": "recipe lines"}
    parts = []
    for r in res["rows"][:6]:
        if res["kind"] == "production":
            parts.append(f"{r['dish']} {r['cooked']}")
        elif res["kind"] == "waste":
            parts.append(f"{r['item']} {r['kg']:g} kg")
        elif res["kind"] == "recipes":
            parts.append(f"{r['ingredient']} {r['qty_per_portion']:g}")
        else:
            parts.append(f"{r['ingredient']} {r['qty']:g}")
    more = f" and {len(res['rows']) - 6} more" if len(res["rows"]) > 6 else ""
    s = f"{labels.get(res['kind'], res['kind'])} on {res['day']:%d %b}: " + ", ".join(parts) + more if parts else "nothing I could read"
    if res["unmatched"]:
        s += f". Not on your list: {', '.join(res['unmatched'][:5])}"
    return s
