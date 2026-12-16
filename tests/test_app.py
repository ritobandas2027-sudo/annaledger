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
                "/inputs", "/api/inputs", "/api/plan", "/api/forecast", "/api/health"]:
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
    assert plan is not None and plan.lines and plan.buffer_mode == "smart"
    for line in plan.lines:
        if line.forecast > 0 and not line.edited:
            assert line.suggested % 5 == 0
            assert line.service_level is not None and 0.3 <= line.service_level <= 0.99
            assert line.exp_leftover_value >= 0 and line.exp_lost_margin >= 0
            assert any("days in 10" in r for r in line.reasons)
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


def test_bin_api_is_idempotent_converts_time_and_batches(client):
    from app.models import BinEvent

    ev = {"event_id": "T-1", "bin_id": "BIN-09", "timestamp": "2026-12-07T20:00:00Z", "weight_before_g": 1000,
          "weight_after_g": 1600, "dish_guess": "dal makhni", "source": "kitchen"}  # misspelt on purpose
    first = client.post("/api/bin/events", json=ev).json()
    again = client.post("/api/bin/events", json=ev).json()
    assert first["status"] == "saved" and first["dish"] == "Dal makhani" and again["status"] == "duplicate"
    db = SessionLocal()
    row = db.query(BinEvent).filter(BinEvent.event_id == "T-1").one()
    assert row.ts.hour == 1 and row.ts.day == 8  # 20:00 UTC is 01:30 IST the next day
    r = client.post("/api/bin/events/batch", json={"events": [
        {**ev, "event_id": "T-2"}, {**ev, "event_id": "T-1"}, {**ev, "event_id": "T-3", "weight_after_g": 10}]}).json()
    assert (r["saved"], r["duplicates"], r["rejected"]) == (1, 1, 1)
    assert client.post("/api/bin/heartbeat", json={"bin_id": "BIN-09", "battery_pct": 50}).json()["ok"]
    assert any(b["bin_id"] == "BIN-09" and b["online"] for b in client.get("/api/bin/status").json())


def test_bin_api_token(client, monkeypatch):
    from app import config

    monkeypatch.setattr(config, "BIN_API_TOKEN", "s3cret")
    ev = {"bin_id": "BIN-01", "timestamp": "2026-12-07T13:05:00+05:30", "weight_before_g": 0, "weight_after_g": 100}
    assert client.post("/api/bin/events", json=ev).status_code == 401
    assert client.post("/api/bin/events", json=ev, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post("/api/bin/events", json=ev, headers={"Authorization": "Bearer s3cret"}).status_code == 200


def test_newsvendor_quantity():
    from app.engine.plan import expected_over_under, demand_dist, smart_quantity

    # dear dish, cheap ingredients: cook well above the forecast; cheap dish, dear ingredients: about the forecast
    high = smart_quantity(100, 85, 118, cu=80, co=20)
    low = smart_quantity(100, 85, 118, cu=5, co=15)
    assert high["qty"] > 105 and 0.75 < high["target"] <= 0.97
    assert low["target"] == 0.5 and 90 <= low["qty"] <= 105
    mu, sigma = demand_dist(100, 85, 118)
    over, under, p = expected_over_under(high["qty"], 100, mu, sigma)
    assert over > under and p > 0.7


def test_event_effects_are_learned_from_history(client):
    import json as _json

    from app.util import get_setting

    eff = _json.loads(get_setting(SessionLocal(), "last_event_effects"))
    # the sample cafe sells 12% less on match days; the learner should find a clear dip from 6 past matches
    assert eff["cricket"]["n"] >= 5 and -0.25 < eff["cricket"]["effect"] < -0.05


def test_ics_parser_and_event_kinds():
    from app.collectors.events import parse_ics
    from app.reference import event_kind_for

    ics = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:20261220T133000Z\r\nSUMMARY:India vs Australia\\, 3rd T20\r\n"
           "END:VEVENT\r\nBEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261224\r\nDTEND;VALUE=DATE:20261226\r\nSUMMARY:Bharat bandh\r\n"
           " (transport)\r\nEND:VEVENT\r\nEND:VCALENDAR")
    evs = parse_ics(ics)
    assert (date(2026, 12, 20), "India vs Australia, 3rd T20") in evs  # 13:30 UTC is 19:00 IST, same day
    assert [d for d, t in evs if t.startswith("Bharat")] == [date(2026, 12, 24), date(2026, 12, 25)]
    assert event_kind_for("India vs Australia, 3rd T20") == "cricket" and event_kind_for("Bharat bandh") == "bandh"


def test_notes_become_rows(client):
    from app import notes

    db = SessionLocal()
    t = today_ist()
    r = notes.parse(db, "aaj lunch mein dal makhani 120, rajma chawal 80 aur pizza 5 banaya", t)
    assert r["kind"] == "production" and r["unmatched"] == ["pizza"]
    assert {(x["dish"], x["cooked"], x["slot"]) for x in r["rows"]} == {("Dal makhani", 120, "lunch"), ("Rajma chawal", 80, "lunch")}
    r = notes.parse(db, "kal ka stock: paneer 4 kg, tomato do kilo", t)
    assert r["kind"] == "stock" and r["day"] == t - timedelta(days=1)
    assert {(x["ingredient"].lower(), x["qty"]) for x in r["rows"]} == {("paneer", 4.0), ("tomato", 2.0)}
    r = notes.parse(db, "phenka: rice 3 kg, dal makhani 10 plates", t)
    assert r["kind"] == "waste" and len(r["rows"]) == 2


def test_note_screen_and_whatsapp_note(client):
    r = client.post("/inbox/note", data={"text": "cooked dal makhani 130, poha 70"})
    assert r.status_code == 200 and "Read from your note" in r.text
    r = client.post("/api/whatsapp/inbound", json={"sender": "91999", "text": "cooked: dal makhani 125, mix veg 40"})
    assert r.json()["reply"].startswith("Saved cooked")
    r = client.post("/api/whatsapp/inbound", json={"sender": "91999", "text": "stock: paneer 3 kg, unobtainium 2 kg"})
    assert "nothing is saved yet" in r.json()["reply"]


def test_waste_upload_kind_feeds_the_waste_report(client):
    from app.engine import waste

    d = (today_ist() - timedelta(days=40)).isoformat()
    csv = f"date,item,kg,source\n{d},Dal makhani,2.5,plate\n{d},Tomato,1.0,kitchen\n".encode()
    r = client.post("/inbox/upload", data={"kind": "waste"}, files={"file": ("w.csv", csv)}, follow_redirects=False)
    assert "2%20rows%20saved" in r.headers["location"]
    rep = waste.report(SessionLocal(), date.fromisoformat(d))
    assert rep["plate_value"] > 0 and rep["bin_kg"]["plate"] == 2.5


def test_kitchen_type_restaurant_stays_open_on_holidays(client):
    from app.collectors.holidays import build_calendar
    from app.models import CalendarDay
    from app.util import set_setting

    db = SessionLocal()
    sunday = next(today_ist() + timedelta(days=i) for i in range(1, 8) if (today_ist() + timedelta(days=i)).weekday() == 6)
    try:
        set_setting(db, "kitchen_type", "restaurant")
        db.commit()
        build_calendar(db, [(sunday, "Some festival", True)], sunday, sunday, "builtin")
        row = db.get(CalendarDay, sunday)
        assert row.office_open and row.headcount_pct == 100 and row.is_holiday
    finally:
        set_setting(db, "kitchen_type", "office_cafe")
        db.commit()
        build_calendar(db, [], sunday, sunday, "builtin")
    assert not db.get(CalendarDay, sunday).office_open


def test_macro_parsers_and_basket(client):
    from app.collectors.macro import parse_mospi, series

    rows = parse_mospi({"data": [{"Year": "2026", "Month": "October", "State": "All India", "Sector": "Combined", "Inflation": "2.1"},
                                 {"Year": "2026", "Month": "October", "State": "Kerala", "Sector": "Combined", "Inflation": "9"}]})
    assert rows == [(date(2026, 10, 1), 2.1)]
    assert len(series(SessionLocal(), "kitchen_basket", 6)) >= 3
    r = client.post("/sources/macro", data={"name": "cpi_food_yoy", "month": "2026-11", "value": "1.8"}, follow_redirects=False)
    assert r.status_code == 303 and "1.8%" in client.get("/sources").text


def test_air_quality_parser():
    from app.collectors.weather import parse_air_quality

    out = parse_air_quality({"hourly": {"time": ["2026-12-07T00:00", "2026-12-07T13:00", "2026-12-08T01:00"],
                                        "us_aqi": [180, 320, None]}})
    assert out == {date(2026, 12, 7): 320.0}


def test_db_upgrade_adds_new_columns(tmp_path):
    from sqlalchemy import create_engine, inspect, text

    from app import db as dbmod

    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE weather (date DATE PRIMARY KEY, tmax FLOAT, tmin FLOAT, rain_mm FLOAT, source VARCHAR(40), "
                       "is_forecast BOOLEAN, fetched_at DATETIME)"))
    old = dbmod.engine
    dbmod.engine = eng
    try:
        dbmod.init_db()
    finally:
        dbmod.engine = old
    assert "aqi" in {c["name"] for c in inspect(eng).get_columns("weather")}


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
