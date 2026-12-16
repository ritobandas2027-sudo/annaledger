"""Nightly WhatsApp message (plan + buy list) and replies from the manager.

Delivery goes through a provider (Gupshup today; any WhatsApp Business Cloud API
provider can be added). With WHATSAPP_PROVIDER=log, messages are only written
to the outbox and shown on the Today screen, which is how the app runs until a
WhatsApp Business number and approved template exist.

Replies: "ok" / "haan" approves the plan; "<dish> <number>" changes a dish
(e.g. "dal makhani 150"). Kitchen data can come the same way: "cooked dal makhani
120, rajma 80", "paneer 4 kg bacha", "phenka: rice 3 kg", a voice note saying it,
or a photo of a bill. Every message is logged.
"""
import difflib
import re
from datetime import date

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .engine import plan as plan_engine
from .engine import waste as waste_engine
from .models import Outbox, Plan
from .util import get_setting, inr, today_ist

LABELS = {
    "en": dict(title="AnnaLedger plan for", cook="Cook", buy="Buy list", total="Total", waste="Yesterday's waste",
               reply="Reply OK to approve, or send a dish and number to change it (e.g. dal makhani 150).",
               stale="price not updated", closed="Cafe closed", portions="portions"),
    "hi": dict(title="AnnaLedger प्लान", cook="बनाना है", buy="खरीद सूची", total="कुल", waste="कल की बर्बादी",
               reply="मंज़ूरी के लिए OK लिखें, या बदलने के लिए डिश और संख्या भेजें (जैसे dal makhani 150)।",
               stale="भाव अपडेट नहीं", closed="कैफ़े बंद", portions="प्लेट"),
}
SLOT_NAMES = {"en": {"breakfast": "Breakfast", "lunch": "Lunch", "snacks": "Snacks"},
              "hi": {"breakfast": "नाश्ता", "lunch": "लंच", "snacks": "स्नैक्स"}}


def render_plan_message(db: Session, plan: Plan, lang: str | None = None) -> str:
    lang = lang or get_setting(db, "whatsapp_language") or "en"
    L = LABELS.get(lang, LABELS["en"])
    lines = [f"*{L['title']} {plan.target_date:%a %d %b}*"]
    if not plan.lines or all(l.final == 0 for l in plan.lines):
        lines.append(L["closed"])
        return "\n".join(lines)
    for slot in ("breakfast", "lunch", "snacks"):
        sl = [l for l in plan.lines if l.slot == slot and l.final > 0]
        if not sl:
            continue
        lines.append(f"\n*{SLOT_NAMES[lang][slot]}* ({L['cook']})")
        for l in sorted(sl, key=lambda x: -x.final):
            lines.append(f"• {l.dish.name}: {l.final} {L['portions']} (~{l.cooked_kg} kg)")
    buys = [b for b in plan.buy_lines if b.to_buy > 0]
    if buys:
        lines.append(f"\n*{L['buy']}*")
        for b in sorted(buys, key=lambda x: -x.cost):
            flag = f" ({L['stale']})" if b.price_stale else ""
            q = f"{b.to_buy:g} {b.ingredient.unit}"
            lines.append(f"• {b.ingredient.name}: {q} ≈ {inr(b.cost)}{flag}")
        lines.append(f"{L['total']}: {inr(sum(b.cost for b in buys))}")
    from .engine.data import last_trading_day

    yday = last_trading_day(db, plan.target_date.fromordinal(plan.target_date.toordinal() - 1))
    w = waste_engine.report(db, yday) if yday else {"total_value": 0}
    if w["total_value"] > 0:
        extra = f", {w['top_share']:.0%} from {w['top_name']}" if w["top_name"] else ""
        lines.append(f"\n{L['waste']}: {inr(w['total_value'])}{extra}")
    lines.append(f"\n{L['reply']}")
    return "\n".join(lines)


def send(db: Session, body: str, plan: Plan | None = None) -> Outbox:
    to = get_setting(db, "manager_phone")
    msg = Outbox(direction="out", to=to, body=body, plan_id=plan.id if plan else None, status="logged")
    db.add(msg)
    if config.WHATSAPP_PROVIDER == "gupshup" and to and config.GUPSHUP_API_KEY:
        try:
            r = httpx.post("https://api.gupshup.io/wa/api/v1/msg",
                           headers={"apikey": config.GUPSHUP_API_KEY},
                           data={"channel": "whatsapp", "source": config.GUPSHUP_SOURCE_NUMBER, "destination": to,
                                 "src.name": config.GUPSHUP_APP_NAME,
                                 "message": '{"type":"text","text":' + __import__("json").dumps(body) + "}"},
                           timeout=config.HTTP_TIMEOUT)
            msg.status = "sent" if r.status_code < 300 else "failed"
        except httpx.HTTPError:
            msg.status = "failed"
    db.commit()
    return msg


APPROVE_WORDS = {"ok", "okay", "haan", "ha", "yes", "approve", "approved", "theek hai", "thik hai", "👍"}


def handle_reply(db: Session, sender: str, text: str, run_date: date | None = None) -> str:
    db.add(Outbox(direction="in", to=sender, body=text, status="received"))
    run_date = run_date or today_ist()
    plan = db.scalars(select(Plan).order_by(Plan.target_date.desc())).first()
    if plan is None:
        db.commit()
        return "No plan to approve yet."
    t = text.strip().lower()
    if t in APPROVE_WORDS:
        plan_engine.approve(db, plan, f"WhatsApp {sender}")
        return f"Plan for {plan.target_date:%d %b} approved."
    from . import notes

    # "cooked: dal 120, rajma 80" or "paneer 4 kg bacha" is kitchen data, not a change to the plan
    if notes.detect_kind(notes._norm(t)) or "," in t or "\n" in t:
        return handle_note(db, sender, text, run_date)
    m = re.match(r"^(.*?)[\s:=-]+(\d+)\s*$", t)
    if m:
        names = {l.dish.name.lower(): l for l in plan.lines}
        match = difflib.get_close_matches(m.group(1).strip(), list(names), n=1, cutoff=0.5)
        if match:
            line = names[match[0]]
            plan_engine.edit_line(db, plan, line.id, int(m.group(2)), run_date)
            return f"{line.dish.name} set to {line.final} portions. Reply OK to approve."
    db.commit()
    return ("Sorry, I did not understand. Reply OK, or a dish and a number to change the plan, "
            "or tell me what was cooked, counted or thrown (e.g. cooked dal makhani 120, rajma 80).")


def handle_note(db: Session, sender: str, text: str, run_date: date | None = None) -> str:
    """Kitchen data sent as a message. Saved at once when every name matched (a resend replaces the
    same day and dish); held on the Data screen for a check when something didn't."""
    import pandas as pd

    from . import ingest, notes

    res = notes.parse(db, text, today_ist())
    if not res["rows"]:
        db.commit()
        return "I couldn't find a name and a number in that. Try: cooked dal makhani 120, rajma 80."
    if res["unmatched"]:
        db.add(Outbox(direction="in", to=sender, body=f"[held for review] {text}", status="received"))
        db.commit()
        return (f"Got {notes.summary(res)}. Some names aren't on your lists, so nothing is saved yet: "
                "open AnnaLedger → Data → Tell AnnaLedger to check it.")
    ok, errors = ingest.import_rows(db, res["kind"], pd.DataFrame(res["rows"]))
    db.add(ingest.Upload(filename=f"WhatsApp note from {sender}", kind=res["kind"], status="ok" if not errors else "partial",
                         rows_ok=ok, rows_failed=len(errors), errors=errors[:20]))
    db.commit()
    return f"Saved {notes.summary(res)}." + (f" {len(errors)} line(s) failed: {errors[0]}" if errors else "")


def handle_media(db: Session, sender: str, url: str, media_type: str, caption: str = "", run_date: date | None = None) -> str:
    """A voice note (to text, then read as a note) or a photo / PDF (read as a supplier bill). Menus, recipe
    sheets and stock registers go through the Data screen, where the rows are checked before import."""
    from . import bills, voice

    db.add(Outbox(direction="in", to=sender, body=f"[{media_type or 'media'}] {caption}".strip(), status="received"))
    db.commit()
    try:
        r = httpx.get(url, timeout=config.HTTP_TIMEOUT, follow_redirects=True)
        r.raise_for_status()
        content = r.content
    except httpx.HTTPError as exc:
        return f"Couldn't download that file ({exc}). Please send it again."
    if media_type.startswith("audio/"):
        try:
            said = voice.transcribe(content, "note." + (media_type.split("/")[-1].split(";")[0] or "ogg"), media_type)
        except voice.VoiceError as exc:
            return f"Got your voice note, but {exc}."
        return f"Heard: “{said[:120]}”. " + handle_note(db, sender, said, run_date)
    ext = {"application/pdf": ".pdf", "image/png": ".png", "image/webp": ".webp"}.get(media_type, ".jpg")
    bill = bills.save_bill_file(db, f"whatsapp-{sender[-4:]}{ext}", content)
    bills.parse_bill(db, bill)
    return f"Bill received: {bill.message}. Confirm the lines in AnnaLedger → Data → Bills."
