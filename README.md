# AnnaLedger

Demand prediction and food-waste ledger for cafe kitchens, built for the HungerBox cafe pilot.
Every night it tells the kitchen how many portions of each dish to cook tomorrow and what to buy,
then measures what was wasted and how close the forecast was.

This is the first working version: the whole loop runs end to end, with every module from the
scope doc present in a thin form. It ships with a realistic sample cafe (a synthetic Gurugram
office cafe, 16 dishes, 180 days) so you can use it before any real data arrives.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # optional: add keys
uvicorn app.main:app --reload
```

Open http://localhost:8000. On first start with an empty database it loads the sample cafe and
builds tomorrow's plan (about 15 seconds). To start again from scratch:

```bash
python -m app.seed --reset          # fresh sample cafe
AUTO_SEED=0 uvicorn app.main:app    # or start empty and upload your own data
```

Tests: `pytest -q`.

## Test it live

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/ritobandas2027-sudo/annaledger)

`render.yaml` sets up a free Render web service (Singapore region) that runs the sample cafe.
Sign in to Render with GitHub, give it access to this repository, click Apply, and in a few
minutes you get a public `https://annaledger-xxxx.onrender.com` link. The free plan sleeps after
15 minutes without visits (the first visit after that takes about a minute) and has no disk, so
the data resets to the sample cafe on every deploy. Keys are optional and can be added later
under Environment.

## Screens

The web app is built for a cafe manager on a phone at night, and works just as well on a laptop.
`DESIGN.md` has the design system (colours, type, components, states) and the reasons behind the layout.

| Screen | What it's for |
|---|---|
| **Ask** | Ask a question by typing or voice ("why is our paneer bill up?", "kal kitna banana hai?"). It shows the steps it checked, its read with a confidence, charts and numbers from your own data, and a next step (approve, draft a WhatsApp order or supplier message) |
| **Plan** (home) | Tomorrow's plan, with up to three things it noticed tonight ("While you were closing"): dish cards with − / + to change portions, the reason behind each number ("Rain + holiday, +18% vs usual"), one Approve button, and the WhatsApp message |
| **Buy list** | What to order, grouped by supplier, with price changes since yesterday. Share on WhatsApp, copy or print |
| **Stock** | Tonight's stock count (searchable), then what went missing over the last 14 days |
| **Insights** | Waste and savings, forecast accuracy, ideas to cut cost, mandi prices |
| **More** | Menu and recipes, Data (uploads, bills, bin labels) and Settings |

The daily loop is three taps: Approve plan → See buy list → Share on WhatsApp. Uploads go through a
check step: drop a CSV or Excel file, match its columns, see which rows would fail and why, then import.
Pages the manager has opened keep working offline (a service worker keeps the last copy), and the
app has a light and a dark theme, Hindi labels on the main navigation, and ₹ in Indian grouping.

## What it does

| Module | Where | State in this version |
|---|---|---|
| Kitchen setup | Menu and recipes | Dishes, slots, price, portion weight, batch size, contracted minimum; recipe grams per portion with prep loss; ingredient prices, pack sizes, shelf life, mandi mapping |
| Sales connector | Data | CSV or Excel upload (column names are matched loosely). HungerBox/POS API later |
| Context feeds | Sources and settings | Fetches mandi prices, weather and holidays on a schedule, with fallbacks and a status screen |
| Purchases and stock | Data, Stock | Bills by CSV, or bill photo/PDF read by Claude into lines the manager confirms. Nightly stock count screen |
| Kitchen ledger | Stock | opening + bought − used = expected; expected − counted = inventory waste, per ingredient per day, in ₹ |
| Demand engine | Plan | Portions per dish per meal slot for the next 7 days with a low–high range and the reasons; plan and buy list for tomorrow |
| Inventory waste | Stock, Insights | Daily, by ingredient, in kg and ₹ |
| Recommendations | Insights | Portion size, over-cooking, hero products, reprice, drop or make-to-order, cheaper swaps when mandi prices spike, stock up when they dip; each with its evidence |
| Owner outputs | Plan | Nightly WhatsApp message (English or Hindi) with plan, buy list and yesterday's waste; replies "OK" or "dal makhani 150" approve or edit |
| Bin connector | Insights, Data | `POST /api/bin/events`; waste by source (plate, kitchen, washing); label review queue |
| Accuracy tracking | Plan, Insights | Forecast error per dish per day vs the kitchen's own plan; bin dish-recognition accuracy |

### The nightly run

`python -m app.pipeline` (or the scheduler inside the app, or Refresh data on the Plan screen):

1. Refresh public data: mandi prices, weather, holidays.
2. Forecast portions per dish per slot for the next 7 days.
3. Build tomorrow's plan: forecast + buffer, rounded up to 5, never below the contracted minimum.
4. Build the buy list: plan × recipes − stock, in pack sizes, priced at today's mandi rate.
5. Flag dishes the forecast missed by more than 25% yesterday.
6. Send the WhatsApp message (at the send time, default 22:30 IST).

### How the forecast works

Two models, both tested on the cafe's own history every night (walk-forward over the last 4 weeks):

* **Baseline**: average of the same weekday over the last 4 weeks.
* **Model**: gradient boosting (Poisson loss) on recent levels (same weekday, last 7 and 28 days),
  weekday, office headcount, holidays, fasting periods (Navratri, Ramzan), temperature and rain.

The engine uses whichever had the lower error, and sets the low–high range from the errors it
actually made in that backtest (10th–90th percentile, wider further out). When a dish sold out,
demand was at least what was cooked, so training nudges those days up by 5%.

On the sample cafe the backtest error is about 11% of portions for the model, 12% for the
same-weekday baseline, and 24% for the kitchen's own plan. Those numbers come from synthetic
data; the real test is the cafe's history.

### Public data

| Data | Primary | Backup | If both fail |
|---|---|---|---|
| Mandi prices | data.gov.in "current daily price" API (needs a free key) | Agmarknet and eNAM page scrapers | Last known price; buy list shows "price not updated" after 3 days |
| Weather | Open-Meteo (no key) | – | Monthly normals for Gurugram |
| Holidays | Calendarific (needs a free key) | Built-in table, approximate festival dates | Team adds days on the Sources screen |
| Season | Computed from the date | – | – |
| Office calendar | Client upload (Data) or manual days | Weekday profile: closed Sunday, 35% Saturday, 85% Friday | – |

Every mandi row is validated (modal between min and max, sane range); a jump of more than 60% from
the last value is held back as an alert instead of feeding the forecast. The scrapers are
best-effort: government sites change pages without notice, so test them in the first week and set
`AGMARKNET_URL` / `ENAM_URL` if they move.

### Uploading real data

More → Data → pick the type → drop a CSV or Excel file → match the columns → import. Download a template for each type from the same
screen (`sample_data/templates/`). Types: sales, production (what the kitchen cooked), menu,
ingredients, recipes, purchases, stock, calendar. Bad rows are listed with the reason; good rows
are saved. Re-uploading the same day and dish replaces the old value.

Suggested order for a new cafe: menu → ingredients → recipes → sales history → production history →
purchases and stock counts. Then turn off the sample banner by starting from an empty database.

### Smart bin

The bin posts one event per throw:

```bash
curl -X POST localhost:8000/api/bin/events -H 'content-type: application/json' -d '{
  "bin_id": "BIN-01", "timestamp": "2026-12-07T13:05:00+05:30",
  "weight_before_g": 4000, "weight_after_g": 4420, "media": ["https://.../clip.mp4"],
  "firmware_version": "0.9.2", "source": "plate", "dish_guess": "Rajma chawal", "confidence": 0.91}'
```

`source` is plate, kitchen or washing. `dish_guess` and `confidence` are optional (for when
recognition runs on the device). Low-confidence labels show up on the Data screen for review, and
the reviewed share that was right is the recognition accuracy.

### WhatsApp

With `WHATSAPP_PROVIDER=log` (default) messages are kept in the app and shown on the Plan screen (WhatsApp message). To send them,
set up a WhatsApp Business number with Gupshup, set the keys in `.env` and the manager's number in
Settings. Point the provider's inbound webhook at `POST /api/whatsapp/inbound` with
`{"sender": "...", "text": "..."}` (adapt to the provider's payload). Note that business-initiated
messages outside a 24-hour window need an approved template.

## Product decisions still open (defaults in use)

| Decision | Default now | Where to change |
|---|---|---|
| Forecast unit | Portions per dish, with cooked kg and number of batches shown alongside | Dish portion weight and batch size on Menu |
| Who approves the plan | The cafe manager, in the web app or by replying on WhatsApp | Settings: "Who approves the plan" |
| Buffer (short vs waste) | 10% on top of the forecast, for every dish | Settings: "Safety buffer" |
| Minimum guarantee | Per-dish contracted minimum, 0 unless set | Menu: "Contracted minimum" |

## Not done yet

* Hindi voice notes for bills (planned: speech-to-text, then the same parser).
* Store-room photo for stock counts; scale integration.
* HungerBox / POS API for sales (CSV/Excel only for now).
* Per-dish buffers and a buffer tuned from the cost of running out vs over-cooking.
* Login and roles. Anyone who can reach the app can use every screen: run it on a private network
  or behind a login before putting real data in it.
* Multi-kitchen. One kitchen per database.

## Layout

```
app/
  main.py            web screens and JSON API
  pipeline.py        the nightly run
  scheduler.py       in-process jobs (collectors, nightly run, WhatsApp)
  collectors/        mandi, weather, holidays: adapters with fallbacks
  engine/            ledger, forecast, plan and buy list, waste, accuracy, recommendations
  ingest.py          CSV/Excel uploads
  bills.py           bill photos read by Claude, confirm queue
  whatsapp.py        message rendering, sending, replies
  seed.py            sample cafe
  templates/, static/
sample_data/templates/   upload templates
tests/
```

Stack: Python, FastAPI, SQLAlchemy (SQLite by default; set `DATABASE_URL` for Postgres/Supabase),
scikit-learn, server-rendered pages with Chart.js. Hosting: any Python host (Render, Railway);
for production set `SCHEDULER_ENABLED=0` and run `python -m app.pipeline` from cron at 22:00 IST.
