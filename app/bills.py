"""Bill photos: stored unchanged, read by Claude into line items, confirmed by the manager.

Parsing is optional. It runs when Anthropic credentials are available
(ANTHROPIC_API_KEY, or a profile from `ant auth login`) and LLM_BILL_PARSING is
not "off". Parsed lines land as *pending* purchases in the Data inbox; nothing
reaches the ledger until the manager confirms it. Hindi voice notes are planned
next: speech-to-text, then the same parser on the transcript.
"""
import base64
import difflib
import json
import logging
import mimetypes
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .models import Bill, Ingredient, Purchase

log = logging.getLogger("annaledger.bills")

BILL_SCHEMA = {
    "type": "object",
    "properties": {
        "supplier": {"type": "string"},
        "bill_date": {"type": "string", "description": "YYYY-MM-DD, empty if not printed"},
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "item": {"type": "string", "description": "item name as printed"},
                    "ingredient": {"type": "string", "description": "best match from the ingredient list, or empty"},
                    "qty": {"type": "number"},
                    "unit": {"type": "string", "enum": ["kg", "l", "pc"]},
                    "unit_price": {"type": "number", "description": "rupees per unit"},
                    "confidence": {"type": "number", "description": "0 to 1"},
                },
                "required": ["item", "ingredient", "qty", "unit", "unit_price", "confidence"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["supplier", "bill_date", "lines"],
    "additionalProperties": False,
}

PROMPT = """This is a purchase bill from an Indian cafe kitchen's supplier (vegetables, dairy, groceries).
It may be handwritten, in Hindi or English, with quantities in kg, grams, litres, dozens or pieces.
Extract every line item. Convert quantities to kg, l or pc (grams to kg, ml to l, a dozen to 12 pc) and give the rupee price per that unit.
Match each item to one name from this ingredient list, or leave ingredient empty if none fits:
{ingredients}
Set confidence below 0.7 for anything you had to guess."""


def save_bill_file(db: Session, filename: str, content: bytes) -> Bill:
    stamp = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y%m%d-%H%M%S")
    safe = "".join(c for c in Path(filename).name if c.isalnum() or c in "._-") or "bill"
    path = config.UPLOAD_DIR / "bills" / f"{stamp}-{safe}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    bill = Bill(file_path=str(path), status="pending", message="waiting to be read")
    db.add(bill)
    db.commit()
    return bill


def llm_enabled() -> bool:
    if config.LLM_BILL_PARSING == "off":
        return False
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False
    return True


def parse_bill(db: Session, bill: Bill) -> Bill:
    if not llm_enabled():
        bill.status, bill.message = "pending", "LLM parsing is off; enter the lines by hand below"
        db.commit()
        return bill
    import anthropic

    path = Path(bill.file_path)
    media_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    data_b64 = base64.standard_b64encode(path.read_bytes()).decode()
    if media_type == "application/pdf":
        block = {"type": "document", "source": {"type": "base64", "media_type": media_type, "data": data_b64}}
    elif media_type.startswith("image/"):
        block = {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data_b64}}
    else:
        bill.status, bill.message = "failed", f"unsupported file type {media_type}"
        db.commit()
        return bill
    names = [i.name for i in db.scalars(select(Ingredient))]
    try:
        client = anthropic.Anthropic()
        resp = client.beta.messages.create(
            model=config.LLM_MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": BILL_SCHEMA}},
            messages=[{"role": "user", "content": [block, {"type": "text", "text": PROMPT.format(ingredients=", ".join(names))}]}],
        )
    except (anthropic.AuthenticationError, TypeError):
        # TypeError: the SDK found no credentials at all
        bill.status, bill.message = "pending", "no Anthropic credentials; run `ant auth login` or set ANTHROPIC_API_KEY"
        db.commit()
        return bill
    except anthropic.APIConnectionError as exc:
        bill.status, bill.message = "failed", f"could not reach the Claude API: {exc}"
        db.commit()
        return bill
    except anthropic.APIStatusError as exc:
        bill.status, bill.message = "failed", f"Claude API error {exc.status_code}: {exc.message}"
        db.commit()
        return bill
    if resp.stop_reason == "refusal":
        bill.status, bill.message = "failed", "the model declined to read this file"
        db.commit()
        return bill
    text = "".join(b.text for b in resp.content if b.type == "text")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        bill.status, bill.message = "failed", "could not read the model's answer"
        db.commit()
        return bill
    store_parsed(db, bill, parsed)
    return bill


def store_parsed(db: Session, bill: Bill, parsed: dict):
    ings = {i.name.lower(): i for i in db.scalars(select(Ingredient))}
    bill.supplier = parsed.get("supplier", "")[:80]
    try:
        bill.bill_date = date.fromisoformat(parsed.get("bill_date") or "")
    except ValueError:
        bill.bill_date = None
    d = bill.bill_date or date.today()
    n = 0
    for line in parsed.get("lines", []):
        name = (line.get("ingredient") or "").lower()
        ing = ings.get(name)
        if ing is None:
            m = difflib.get_close_matches((line.get("item") or "").lower(), list(ings), n=1, cutoff=0.75)
            ing = ings[m[0]] if m else None
        db.add(Purchase(date=d, ingredient_id=ing.id if ing else None, raw_name=line.get("item", "")[:120],
                        qty=float(line.get("qty") or 0), unit_price=float(line.get("unit_price") or 0),
                        supplier=bill.supplier, status="pending", source="bill-llm", bill_id=bill.id))
        n += 1
    bill.status = "parsed"
    bill.message = f"{n} lines read; check and confirm"
    db.commit()


def confirm_purchase(db: Session, purchase: Purchase, ingredient_id: int | None, qty: float, unit_price: float):
    if ingredient_id is None:
        raise ValueError("pick an ingredient first")
    purchase.ingredient_id = ingredient_id
    purchase.qty = qty
    purchase.unit_price = unit_price
    purchase.status = "confirmed"
    ing = db.get(Ingredient, ingredient_id)
    if ing and unit_price > 0:
        ing.price_per_unit = unit_price
    db.flush()
    if purchase.bill_id:
        bill = db.get(Bill, purchase.bill_id)
        left = db.scalars(select(Purchase).where(Purchase.bill_id == bill.id, Purchase.status == "pending")).all()
        if not left:
            bill.status = "confirmed"
    db.commit()


# ------------------------------------------------------------------ other documents (menus, recipes, stock sheets)
DOC_PROMPT = """This is a {what} from an Indian kitchen (a photo, scan or PDF; it may be handwritten, in Hindi or English).
Extract every row as a table with these columns: {columns}.
{rules}
Dish names known to the kitchen: {dishes}
Ingredient names known to the kitchen: {ingredients}
Use those exact names where an item clearly matches one; otherwise write the name as printed.
Leave a cell empty rather than guess. Dates as YYYY-MM-DD."""

DOC_RULES = {
    "menu": ("menu card", "slots is a comma-separated list of breakfast, lunch, snacks (guess from the section of the menu); price in rupees."),
    "recipes": ("recipe sheet", "qty_per_portion is grams (or ml, or pieces when unit is pc) of the ingredient in ONE portion; divide batch recipes by the number of portions they make."),
    "stock": ("stock register or store-room count", "qty is in kg, litres or pieces; convert grams to kg."),
    "production": ("kitchen production sheet", "slot is breakfast, lunch or snacks; cooked is portions."),
    "sales": ("sales report", "slot is breakfast, lunch or snacks; qty is portions sold."),
    "purchases": ("purchase bill or register", "qty in kg, litres or pieces; unit_price is rupees per that unit."),
    "ingredients": ("ingredient or price list", "unit is kg, l or pc; price is rupees per unit."),
    "waste": ("waste register", "kg is the weight thrown; source is kitchen or plate."),
}


def extract_rows(db: Session, kind: str, filename: str, content: bytes) -> tuple[list[dict], str]:
    """Read a photo or PDF into rows of an upload kind with Claude. Returns (rows, message)."""
    from .ingest import KINDS
    from .models import Dish

    if kind not in DOC_RULES:
        return [], f"reading {kind} from a photo or PDF isn't supported; upload a CSV or Excel file"
    if not llm_enabled():
        return [], "reading photos and PDFs needs Claude (set ANTHROPIC_API_KEY); upload a CSV or Excel file instead"
    import anthropic

    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    data_b64 = base64.standard_b64encode(content).decode()
    if media_type == "application/pdf":
        block = {"type": "document", "source": {"type": "base64", "media_type": media_type, "data": data_b64}}
    elif media_type.startswith("image/"):
        block = {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data_b64}}
    else:
        return [], f"can't read a {media_type} file; send a photo, PDF, CSV or Excel file"
    cols = KINDS[kind]["required"] + KINDS[kind]["optional"]
    schema = {"type": "object", "additionalProperties": False, "required": ["rows"], "properties": {"rows": {
        "type": "array", "items": {"type": "object", "additionalProperties": False, "required": cols,
                                   "properties": {c: {"type": ["string", "number", "null"]} for c in cols}}}}}
    what, rules = DOC_RULES[kind]
    prompt = DOC_PROMPT.format(what=what, columns=", ".join(cols), rules=rules,
                               dishes=", ".join(d.name for d in db.scalars(select(Dish))) or "none yet",
                               ingredients=", ".join(i.name for i in db.scalars(select(Ingredient))) or "none yet")
    try:
        resp = anthropic.Anthropic().beta.messages.create(
            model=config.LLM_MODEL, max_tokens=16000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": [block, {"type": "text", "text": prompt}]}])
    except (anthropic.AuthenticationError, TypeError):
        return [], "no Anthropic credentials; set ANTHROPIC_API_KEY to read photos and PDFs"
    except anthropic.APIError as exc:
        return [], f"Claude couldn't read the file: {str(exc)[:150]}"
    if resp.stop_reason == "refusal":
        return [], "the model declined to read this file"
    try:
        rows = json.loads("".join(b.text for b in resp.content if b.type == "text")).get("rows", [])
    except json.JSONDecodeError:
        return [], "could not read the model's answer"
    return rows, f"{len(rows)} rows read from {filename}; check them before importing"
