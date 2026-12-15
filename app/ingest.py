"""CSV / Excel uploads for kitchen data.

Each kind has required columns (with common aliases accepted, e.g. "Item" for
"dish"). Rows that fail are reported back with their row number and reason; the
rest are saved. Re-uploading the same day and dish replaces the old value.
"""
import io
import re
from datetime import date, datetime

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    SLOTS, BinEvent, CalendarDay, Dish, Ingredient, Production, Purchase, RecipeLine, Sale, StockCount, Upload,
)

KINDS = {
    "sales": dict(required=["date", "slot", "dish", "qty"], optional=["price"],
                  help="One row per dish per meal slot per day: portions sold."),
    "production": dict(required=["date", "slot", "dish", "cooked"], optional=[],
                       help="Portions the kitchen cooked (its plan), per dish per slot per day."),
    "menu": dict(required=["dish", "slots", "price"], optional=["category", "portion_g", "batch_kg", "min_portions", "active"],
                 help="Dishes on the menu. slots is a comma-separated list: breakfast, lunch, snacks."),
    "ingredients": dict(required=["ingredient", "unit"], optional=["category", "pack_size", "price", "mandi_commodity", "shelf_life_days"],
                        help="Ingredient master. unit is kg, l or pc; price is ₹ per unit."),
    "recipes": dict(required=["dish", "ingredient", "qty_per_portion"], optional=["prep_loss_pct", "unit"],
                    help="Grams (ml, pieces) of each ingredient per portion. Unknown ingredients are created."),
    "purchases": dict(required=["date", "ingredient", "qty"], optional=["unit_price", "supplier"],
                      help="Bills: what was bought, in purchase units (kg, l, pc)."),
    "stock": dict(required=["date", "ingredient", "qty"], optional=[],
                  help="Closing stock count per ingredient at the end of the day."),
    "waste": dict(required=["date", "item", "kg"], optional=["source"],
                  help="Food thrown away, when there is no smart bin or it missed something: a dish or ingredient and kg. source is kitchen (leftovers, spoiled) or plate."),
    "calendar": dict(required=["date"], optional=["office_open", "headcount_pct", "holiday_name", "note"],
                     help="Client office calendar: closures and expected headcount %."),
}

FIELD_LABELS = {"date": "Date", "slot": "Meal (breakfast, lunch or snacks)", "dish": "Dish name", "qty": "Quantity",
                "cooked": "Portions cooked", "price": "Price (₹)", "slots": "Meals it's served at", "ingredient": "Ingredient",
                "unit": "Unit (kg, l or pc)", "qty_per_portion": "Grams per portion", "unit_price": "Price per unit (₹)",
                "pack_size": "Pack size", "shelf_life_days": "Shelf life (days)", "prep_loss_pct": "Prep loss (%)",
                "supplier": "Supplier", "category": "Category", "portion_g": "Portion (g)", "batch_kg": "Batch (kg)",
                "min_portions": "Contracted minimum", "active": "On the menu", "mandi_commodity": "Mandi name",
                "item": "Dish or ingredient", "kg": "Weight (kg)", "source": "Where (kitchen or plate)",
                "office_open": "Office open", "headcount_pct": "Headcount (%)", "holiday_name": "Holiday", "note": "Note"}

ALIASES = {
    "date": ["date", "day", "sale_date", "bill_date", "business_date"],
    "slot": ["slot", "meal", "meal_slot", "session", "shift"],
    "dish": ["dish", "item", "item_name", "dish_name", "menu_item", "product"],
    "qty": ["qty", "quantity", "portions", "sold", "count", "units"],
    "cooked": ["cooked", "produced", "prepared", "planned", "production"],
    "price": ["price", "rate", "selling_price", "mrp", "unit_price"],
    "slots": ["slots", "meal_slots", "served_in"],
    "ingredient": ["ingredient", "item", "item_name", "material", "raw_material", "name"],
    "unit": ["unit", "uom"],
    "qty_per_portion": ["qty_per_portion", "grams_per_portion", "g_per_portion", "quantity_per_portion", "grams"],
    "unit_price": ["unit_price", "rate", "price", "price_per_unit"],
    "pack_size": ["pack_size", "pack", "pack_qty"],
    "shelf_life_days": ["shelf_life_days", "shelf_life"],
}


def _norm(c: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(c).strip().lower()).strip("_")


def read_table(filename: str, content: bytes) -> pd.DataFrame:
    if filename.lower().endswith((".xlsx", ".xls")):
        df = pd.read_excel(io.BytesIO(content))
    else:
        df = pd.read_csv(io.BytesIO(content))
    df.columns = [_norm(c) for c in df.columns]
    return df


def map_columns(df: pd.DataFrame, kind: str) -> tuple[pd.DataFrame, list[str]]:
    spec = KINDS[kind]
    out = {}
    missing = []
    for col in spec["required"] + spec["optional"]:
        for alias in [col] + ALIASES.get(col, []):
            if alias in df.columns and alias not in out.values():
                out[col] = alias
                break
        else:
            if col in spec["required"]:
                missing.append(col)
    return df.rename(columns={v: k for k, v in out.items()})[list(out)], missing


def _date(v) -> date:
    if isinstance(v, (datetime, pd.Timestamp)):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d-%b-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unreadable date '{s}'")


def _slot(v) -> str:
    s = str(v).strip().lower()
    for slot in SLOTS:
        if s.startswith(slot[:4]):
            return slot
    if s in ("bf", "morning"):
        return "breakfast"
    if s in ("evening", "snack", "hi-tea", "high tea"):
        return "snacks"
    raise ValueError(f"unknown slot '{v}' (use breakfast, lunch or snacks)")


def _bool(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y", "open")


class Lookup:
    def __init__(self, db: Session):
        self.db = db
        self.dishes = {d.name.lower(): d for d in db.scalars(select(Dish))}
        self.ings = {i.name.lower(): i for i in db.scalars(select(Ingredient))}

    def dish(self, name) -> Dish:
        d = self.dishes.get(str(name).strip().lower())
        if d is None:
            raise ValueError(f"unknown dish '{name}' (add it on the Menu screen or upload the menu first)")
        return d

    def ingredient(self, name, create=False, unit="kg") -> Ingredient:
        key = str(name).strip().lower()
        i = self.ings.get(key)
        if i is None:
            if not create:
                raise ValueError(f"unknown ingredient '{name}'")
            i = Ingredient(name=str(name).strip(), unit=unit)
            self.db.add(i)
            self.db.flush()
            self.ings[key] = i
        return i


def _upsert(db, model, keys: dict, values: dict):
    row = db.scalars(select(model).filter_by(**keys)).first()
    if row is None:
        db.add(model(**keys, **values))
    else:
        for k, v in values.items():
            setattr(row, k, v)


def import_rows(db: Session, kind: str, df: pd.DataFrame, commit: bool = True) -> tuple[int, list[str]]:
    """Save the rows. With commit=False nothing is committed, so the caller can roll back (a dry run)."""
    lk = Lookup(db)
    ok, errors = 0, []
    for i, r in enumerate(df.to_dict("records"), start=2):  # row 1 is the header
        try:
            r = {k: (None if (isinstance(v, float) and pd.isna(v)) else v) for k, v in r.items()}
            if kind == "sales":
                d = lk.dish(r["dish"])
                _upsert(db, Sale, dict(date=_date(r["date"]), slot=_slot(r["slot"]), dish_id=d.id),
                        dict(qty=float(r["qty"]), price=float(r.get("price") or d.price), source="upload"))
            elif kind == "production":
                d = lk.dish(r["dish"])
                _upsert(db, Production, dict(date=_date(r["date"]), slot=_slot(r["slot"]), dish_id=d.id),
                        dict(cooked=float(r["cooked"]), source="upload"))
            elif kind == "menu":
                slots = ",".join(_slot(s) for s in str(r["slots"]).split(",") if s.strip())
                name = str(r["dish"]).strip()
                d = lk.dishes.get(name.lower())
                vals = dict(slots=slots, price=float(r["price"]), category=r.get("category") or "main",
                            portion_g=float(r.get("portion_g") or 250), batch_kg=float(r.get("batch_kg") or 10),
                            min_portions=int(r.get("min_portions") or 0),
                            active=_bool(r["active"]) if r.get("active") is not None else True)
                if d is None:
                    d = Dish(name=name, **vals)
                    db.add(d)
                    db.flush()
                    lk.dishes[name.lower()] = d
                else:
                    for k, v in vals.items():
                        setattr(d, k, v)
            elif kind == "ingredients":
                unit = str(r["unit"]).strip().lower()
                unit = {"kgs": "kg", "kilo": "kg", "litre": "l", "liter": "l", "ltr": "l", "pcs": "pc", "piece": "pc", "nos": "pc"}.get(unit, unit)
                if unit not in ("kg", "l", "pc"):
                    raise ValueError(f"unit must be kg, l or pc, got '{r['unit']}'")
                ing = lk.ingredient(r["ingredient"], create=True, unit=unit)
                ing.unit = unit
                if r.get("category"):
                    ing.category = str(r["category"])
                if r.get("pack_size"):
                    ing.pack_size = float(r["pack_size"])
                if r.get("price"):
                    ing.price_per_unit = float(r["price"])
                if r.get("mandi_commodity"):
                    ing.mandi_commodity = str(r["mandi_commodity"]).strip().lower()
                if r.get("shelf_life_days"):
                    ing.shelf_life_days = int(r["shelf_life_days"])
            elif kind == "recipes":
                d = lk.dish(r["dish"])
                unit = "pc" if str(r.get("unit") or "").lower() in ("pc", "pcs", "piece", "nos") else "kg"
                ing = lk.ingredient(r["ingredient"], create=True, unit=unit)
                _upsert(db, RecipeLine, dict(dish_id=d.id, ingredient_id=ing.id),
                        dict(qty_per_portion=float(r["qty_per_portion"]), prep_loss_pct=float(r.get("prep_loss_pct") or 0)))
            elif kind == "purchases":
                ing = lk.ingredient(r["ingredient"])
                price = float(r.get("unit_price") or ing.price_per_unit)
                db.add(Purchase(date=_date(r["date"]), ingredient_id=ing.id, raw_name=str(r["ingredient"]), qty=float(r["qty"]),
                                unit_price=price, supplier=str(r.get("supplier") or ""), status="confirmed", source="upload"))
                ing.price_per_unit = price
            elif kind == "stock":
                ing = lk.ingredient(r["ingredient"])
                _upsert(db, StockCount, dict(date=_date(r["date"]), ingredient_id=ing.id), dict(qty=float(r["qty"]), source="upload"))
            elif kind == "waste":
                kg = float(r["kg"])
                if not 0 < kg <= 200:
                    raise ValueError(f"weight {kg} kg looks wrong (between 0 and 200)")
                src = str(r.get("source") or "kitchen").strip().lower()
                if src not in ("kitchen", "plate", "washing"):
                    raise ValueError("source must be kitchen, plate or washing")
                name = str(r["item"]).strip()
                dish = lk.dishes.get(name.lower())
                if dish is None and name.lower() not in lk.ings:
                    raise ValueError(f"'{name}' is not a dish or ingredient on your lists")
                d = _date(r["date"])
                db.add(BinEvent(bin_id="manual", received_via="manual", ts=datetime.combine(d, datetime.min.time()).replace(hour=21),
                                weight_before_g=0.0, weight_after_g=kg * 1000, source=src, dish_id=dish.id if dish else None,
                                dish_guess=dish.name if dish else name, confidence=1.0, reviewed=True, label_correct=None,
                                media=[], firmware_version=""))
            elif kind == "calendar":
                d = _date(r["date"])
                row = db.get(CalendarDay, d)
                if row is None:
                    row = CalendarDay(date=d, office_open=d.weekday() != 6, headcount_pct=100.0 if d.weekday() != 6 else 0.0,
                                      is_holiday=False, holiday_name="", is_fasting=False, fasting_name="")
                if r.get("office_open") is not None:
                    row.office_open = _bool(r["office_open"])
                if r.get("headcount_pct") is not None:
                    row.headcount_pct = float(r["headcount_pct"])
                    row.office_open = row.office_open and row.headcount_pct > 0
                if r.get("holiday_name"):
                    row.is_holiday, row.holiday_name = True, str(r["holiday_name"])
                row.source = "client"
                db.merge(row)
            ok += 1
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f"row {i}: {exc}")
    if commit:
        db.commit()
    return ok, errors


def apply_mapping(df: pd.DataFrame, kind: str, mapping: dict[str, str]) -> tuple[pd.DataFrame, list[str]]:
    """Use the columns the person picked (field -> column in the file) instead of guessing."""
    spec = KINDS[kind]
    chosen = {f: c for f, c in mapping.items() if c and c in df.columns and f in spec["required"] + spec["optional"]}
    missing = [f for f in spec["required"] if f not in chosen]
    return df[list(chosen.values())].set_axis(list(chosen.keys()), axis=1), missing


def guess_mapping(df: pd.DataFrame, kind: str) -> dict[str, str]:
    """field -> column in the file, using the same aliases as the import."""
    spec = KINDS[kind]
    out = {}
    for col in spec["required"] + spec["optional"]:
        for alias in [col] + ALIASES.get(col, []):
            if alias in df.columns and alias not in out.values():
                out[col] = alias
                break
    # Second pass: a column whose name contains a known alias, e.g. "sold_qty" or "item_name_en".
    for col in spec["required"] + spec["optional"]:
        if col in out:
            continue
        for alias in [col] + ALIASES.get(col, []):
            hit = next((c for c in df.columns if alias in str(c).split("_") and c not in out.values()), None)
            if hit:
                out[col] = hit
                break
    return out


def handle_upload(db: Session, kind: str, filename: str, content: bytes, mapping: dict[str, str] | None = None) -> Upload:
    if kind not in KINDS:
        raise ValueError(f"unknown upload type '{kind}'")
    try:
        df = read_table(filename, content)
        df, missing = apply_mapping(df, kind, mapping) if mapping else map_columns(df, kind)
        if missing:
            raise ValueError(f"missing column(s): {', '.join(missing)}")
        ok, errors = import_rows(db, kind, df)
        status = "ok" if not errors else ("partial" if ok else "failed")
    except Exception as exc:  # noqa: BLE001 - report any parse failure to the user
        db.rollback()
        ok, errors, status = 0, [str(exc)], "failed"
    up = Upload(filename=filename, kind=kind, status=status, rows_ok=ok, rows_failed=len(errors), errors=errors[:50])
    db.add(up)
    db.commit()
    return up
