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
