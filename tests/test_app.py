"""End-to-end and unit tests. Run: pytest -q (takes about a minute: it seeds the sample cafe once)."""
import os
import tempfile
from datetime import date, timedelta

os.environ.setdefault("ANNALEDGER_DATA_DIR", tempfile.mkdtemp(prefix="annaledger-test-"))
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ["SEED_IN_BACKGROUND"] = "0"  # tests need the sample cafe before the first request

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.collectors.mandi import normalise_rows  # noqa: E402
from app.collectors.weather import parse_open_meteo  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.engine import accuracy, forecast, recommend  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Plan  # noqa: E402
from app.util import inr, today_ist  # noqa: E402
from app.whatsapp import render_plan_message  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:  # startup seeds the sample cafe and builds tomorrow's plan
        yield c


def test_pages_render(client):
    for url in ["/", "/plan", "/buy", "/buy.txt", "/inventory", "/waste", "/insights", "/menu", "/inbox", "/sources",
                "/api/plan", "/api/forecast", "/api/health"]:
        assert client.get(url).status_code == 200, url


def test_forecast_beats_kitchen_plan_in_backtest(client):
    db = SessionLocal()
    bt = forecast.latest_backtest(db)
    assert bt["n"] > 100
    assert bt["wape_model"] < bt["wape_cafe"]
    assert bt["wape_model"] < 0.2


def test_plan_has_buffer_and_buy_list(client):
    db = SessionLocal()
    plan = db.query(Plan).filter(Plan.target_date == today_ist() + timedelta(days=1)).first()
    assert plan is not None and plan.lines
    for line in plan.lines:
        if line.forecast > 0 and not line.edited:
            assert line.suggested >= line.forecast * (1 + plan.buffer_pct / 100) - 0.01
            assert line.suggested % 5 == 0
    assert any(b.to_buy > 0 for b in plan.buy_lines)
    for b in plan.buy_lines:
        if b.to_buy > 0:
            assert abs(b.to_buy / b.ingredient.pack_size - round(b.to_buy / b.ingredient.pack_size)) < 1e-6
    assert "Reply OK" in render_plan_message(db, plan)


def test_whatsapp_reply_edits_and_approves(client):
    r = client.post("/api/whatsapp/inbound", json={"sender": "91999", "text": "paneer butter masala 77"})
    assert "77" in r.json()["reply"]
    r = client.post("/api/whatsapp/inbound", json={"sender": "91999", "text": "OK"})
    assert "approved" in r.json()["reply"]


def test_accuracy_and_recommendations(client):
    db = SessionLocal()
    t = today_ist()
    assert accuracy.per_dish(db, t - timedelta(days=28), t)
    kinds = {r["kind"] for r in recommend.recommendations(db, t)}
    assert {"Portion size", "Over-cooking", "Hero product", "Cheaper swap"} <= kinds


def test_bin_event_api(client):
    r = client.post("/api/bin/events", json={"bin_id": "BIN-01", "timestamp": "2026-12-07T13:05:00+05:30",
                                             "weight_before_g": 4000, "weight_after_g": 4420, "dish_guess": "Poha"})
    assert r.status_code == 200 and r.json()["grams"] == 420


def test_upload_with_bad_rows(client):
    csv = b"Date,Meal,Item,Portions\n2026-12-01,lunch,Dal makhani,120\n2026-12-01,dinner,Dal makhani,5\n2026-12-01,lunch,Pizza,3\n"
    r = client.post("/inbox/upload", data={"kind": "sales"}, files={"file": ("s.csv", csv)}, follow_redirects=False)
    assert "1%20rows%20saved,%202%20failed" in r.headers["location"]


def test_parsers():
    payload = {"daily": {"time": ["2026-12-07", "2026-12-08"], "temperature_2m_max": [22.1, 70],
                         "temperature_2m_min": [8.0, 9.0], "precipitation_sum": [0.0, 1.0]}}
    rows = parse_open_meteo(payload)
    assert len(rows) == 1 and rows[0]["tmax"] == 22.1  # 70°C fails the sanity check
    raw = [
        {"state": "Haryana", "market": "Gurgaon", "commodity": "Onion", "variety": "Red", "arrival_date": "06/12/2026",
         "min_price": "2000", "max_price": "2800", "modal_price": "2400"},
        {"state": "Haryana", "market": "Gurgaon", "commodity": "Tomato", "arrival_date": "06/12/2026",
         "min_price": "3000", "max_price": "2000", "modal_price": "2500"},  # min > max: dropped
        {"state": "Haryana", "market": "Hisar", "commodity": "Onion", "arrival_date": "06/12/2026",
         "min_price": "2000", "max_price": "2800", "modal_price": "2400"},  # other market: dropped
    ]
    out = normalise_rows(raw, ["Gurgaon"], {"onion", "tomato"})
    assert len(out) == 1 and out[0]["commodity"] == "onion" and out[0]["date"] == date(2026, 12, 6)


def test_inr():
    assert inr(1234567) == "₹12,34,567"
    assert inr(950) == "₹950"


def test_ui_screens_and_redirects(client):
    assert client.get("/plan", follow_redirects=False).status_code == 307
    assert client.get("/waste", follow_redirects=False).headers["location"].startswith("/insights?tab=waste")
    for url in ["/more", "/insights?tab=accuracy", "/insights?tab=ideas", "/insights?tab=prices", "/sw.js", "/offline"]:
        assert client.get(url).status_code == 200, url
    r = client.get("/no-such-page", headers={"accept": "text/html"})
    assert r.status_code == 404 and "find that page" in r.text


def test_plan_edit_returns_json_for_live_stepper(client):
    db = SessionLocal()
    plan = db.query(Plan).filter(Plan.target_date == today_ist() + timedelta(days=1)).first()
    line = plan.lines[0]
    r = client.post(f"/plan/{plan.id}/line/{line.id}", data={"final": line.suggested + 5}, headers={"accept": "application/json"})
    j = r.json()
    assert r.status_code == 200 and j["final"] == line.suggested + 5 and j["edited"] and j["buy_total_fmt"].startswith("₹")
    client.post(f"/plan/{plan.id}/reset")


def test_upload_preview_maps_columns_then_imports(client):
    csv = b"Day,Meal,Item Name,Sold Qty\n2026-12-01,lunch,Dal makhani,120\n2026-12-01,lunch,Biryani,40\n"
    r = client.post("/inbox/preview", data={"kind": "sales"}, files={"file": ("s.csv", csv)})
    assert r.status_code == 200 and "Check the columns" in r.text
    assert 'value="sold_qty" selected' in r.text  # guessed from "Sold Qty"
    assert "unknown dish" in r.text.lower()  # the dry run lists the bad row
    token = r.text.split('action="/inbox/import/')[1].split('"')[0]
    r = client.post(f"/inbox/import/{token}", data={"map_date": "day", "map_slot": "meal", "map_dish": "item_name", "map_qty": "sold_qty"},
                    follow_redirects=False)
    assert "1%20rows%20saved" in r.headers["location"]


def test_indian_number_format():
    from app.ui import group_in

    assert group_in(1234567) == "12,34,567" and group_in(950) == "950" and group_in(123456.78, 1) == "1,23,456.8"


def test_ask_answers_from_kitchen_data(client):
    assert client.get("/ask").status_code == 200
    assert client.get("/ask?q=waste").status_code == 200
    cases = {
        "Why is our paneer bill up?": "cost",
        "why are costs up": "cost",
        "How much should we cook tomorrow?": "plan",
        "kal kitna dal makhani banana hai": "plan",
        "What did we waste this week?": "waste",
        "How accurate was the forecast?": "accuracy",
        "What should I order tomorrow?": "buy",
        "Where is stock going missing?": "stock",
        "Where can we save money?": "ideas",
        "how are sales this week": "sales",
        "what's the weather on mars": "unknown",
    }
    for q, topic in cases.items():
        r = client.post("/api/ask", json={"q": q})
        assert r.status_code == 200, q
        a = r.json()
        assert a["topic"] == topic, (q, a["topic"])
        assert a["blocks"] and a["title"]
        for b in a["blocks"]:
            assert b["type"] in {"text", "kpis", "chart", "list", "choice", "draft"}
            if b["type"] == "chart":
                assert len(b["labels"]) == len(b["series"][0]["data"])
    paneer = client.post("/api/ask", json={"q": "Why is our paneer bill up?"}).json()
    assert paneer["read"]["sources"] and 0.5 <= paneer["read"]["confidence"] <= 0.97
    assert any(b["type"] == "kpis" for b in paneer["blocks"])
    buy = client.post("/api/ask", json={"q": "What should I order tomorrow?"}).json()
    draft = next(b for b in buy["blocks"] if b["type"] == "draft")
    assert draft["share"].startswith("https://wa.me/?text=")


def test_plan_shows_the_brief(client):
    html = client.get("/").text
    assert "While you were closing" in html and "/ask?q=" in html


def test_setup_page_while_sample_cafe_loads(client):
    from app.main import SETUP

    SETUP["ready"] = False
    try:
        r = client.get("/", headers={"accept": "text/html"})
        assert r.status_code == 200 and "Setting up the sample cafe" in r.text
        assert client.get("/api/health").json() == {"ok": True, "ready": False}
    finally:
        SETUP["ready"] = True
    assert client.get("/api/health").json()["ready"] is True


def test_render_health_check_on_root_is_cheap(client):
    r = client.get("/", headers={"User-Agent": "Render/1.0"})
    assert r.status_code == 200 and r.text == "ok"
    assert client.head("/").status_code == 200
