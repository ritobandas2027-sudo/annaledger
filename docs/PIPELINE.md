# How data becomes tomorrow's plan

This is the reference for the demand pipeline: every input, how it enters the app, what the
engine does with it, and the formulas behind each number a manager sees. If a number on a screen
can't be traced through this page, that's a bug.

```
 inputs                         engine (nightly, 22:00 IST)                  outputs
 ──────                         ───────────────────────────                  ───────
 smart bin  ──API──┐
 sales, cooked,    │   ledger ─► forecast (7 days, per dish & meal) ─► plan ─► buy list ─► WhatsApp 22:30
 stock, bills,  ───┼─►   │           ▲            ▲                     │        │
 recipes, menu     │     │      calendar,     event effects             │        └─► mandi price × markup
 public data  ─────┘     │      weather, AQI   (learned)                │
                         └──────────────── waste + accuracy ◄───────────┘  (next day: sold, cooked, thrown)
```

## 1. Inputs

The deck lists ten inputs. Each has a card on **More → Data health** (`/inputs`, JSON at `/api/inputs`)
showing whether it is fresh, stale or missing.

| # | Input | How it arrives | Table | What it feeds |
|---|---|---|---|---|
| 1 | What was thrown (camera) | Smart bin `POST /api/bin/events` (`dish_guess`, `confidence`), or pulled from the bin maker's cloud; labels reviewed on Data | `bin_events` | Waste report, portion-size advice, leftovers when nothing was logged |
| 2 | How much was thrown (scale) | Same event: `weight_after_g − weight_before_g`; `POST /api/bin/heartbeat` for battery and liveness | `bin_events`, `bin_devices` | Waste in kg and ₹ |
| 3 + 8 | How many ate / sales | Billing export (CSV/Excel) on Data. POS API next | `sales` | The forecast's target |
| 4 | What was cooked | Production upload; a note or WhatsApp voice note ("dal makhani 120, rajma 80 banaya") | `production` | Leftovers, sold-out detection, accuracy vs the kitchen's own plan |
| 5 | Stock | Nightly count on Stock; a note ("paneer 4 kg bacha"); upload | `stock_counts` | Buy list, inventory waste |
| 6 | Bills | Photo or PDF read by Claude, WhatsApp photo, or CSV; confirmed by a person | `purchases`, `bills` | Prices paid, ledger "bought", cost index |
| 7 | Recipes | Menu screen; upload; note ("recipe dal makhani: urad dal 60 g, butter 10 g"); photo/PDF | `recipe_lines` | Buy list, food cost, how much extra to cook |
| 9 | Festivals and calendar | Calendarific (key) or built-in table; client calendar upload; days typed in | `calendar_days` | Closed days, holiday, pre-festival and fasting features |
| 10 | Season and mandi prices | data.gov.in (key), Agmarknet, eNAM scrapers | `mandi_prices` | Buy-list prices, swaps, stock-up |

Fetched by the app itself, beyond the deck:

| Signal | Source | Table | Use |
|---|---|---|---|
| Weather | Open-Meteo forecast (no key) | `weather` | Features: max temperature, rain |
| Air quality | Open-Meteo air-quality API, hourly US AQI → daily max | `weather.aqi` | Feature: smog days (Delhi NCR winters, GRAP curbs) |
| Local events | `.ics` calendar feeds (cricket fixtures, city events, the client office), fixed dry days for restaurants/hotels, the team's own entries | `local_events` | Event multipliers (section 3) |
| Costs and inflation | The kitchen's own basket (bills + mandi); CPI food inflation from MOSPI eSankhyiki (login) or typed in; LPG typed in | `macro_indicators` | Reprice advice, cost trend on Settings |

Macro numbers are deliberately **not** daily demand features: one monthly value against a year or two of
one kitchen's sales would add noise, and the trend is already in recent sales. They act on the cost side.

### Smart bin API

```
POST /api/bin/events          one event per throw
POST /api/bin/events/batch    {"events": [...]} up to 500 (catch-up after an outage)
POST /api/bin/heartbeat       {"bin_id", "battery_pct", "firmware_version", "location"}
GET  /api/bin/status          each bin: last seen, online (heard from in 30 min), battery
```

* Auth: set `BIN_API_TOKEN`; then every call needs `Authorization: Bearer <token>` (or `X-Api-Key`).
* Idempotent: send `event_id`; an event seen before returns `duplicate` and is not counted again.
* Time: `timestamp` with an offset or `Z` is converted to India time before it is bucketed into a day.
* Checks: `source` is plate / kitchen / washing; a negative weight change (bin emptied) or more than
  50 kg in one throw is rejected; a time more than 2 hours ahead is rejected (bin clock wrong).
* Dish names are matched to the menu loosely ("dal makhni" → "Dal makhani").
* Pull instead of push: set `BIN_VENDOR_URL` (+ `BIN_VENDOR_TOKEN`); every 15 minutes the app calls
  `GET BIN_VENDOR_URL?since=<ISO time>` and accepts a list of events or `{"events": [...], "next_since": "..."}`.

### Notes, voice and WhatsApp

`app/notes.py` turns a short note into upload rows, by rules (no keys, never invents a number):
kind from words (cooked/banaya, stock/bacha, bought/kharida, waste/phenka, recipe), day ("kal" =
yesterday), meal (nashta, lunch, shaam), items as name + number + unit, Hindi number words, loose name
matching. Unmatched names are listed back, never guessed.

* In the app: Data → Tell AnnaLedger (type, or dictate with the browser's speech recognition), then
  the same check-the-rows screen as a CSV upload.
* Voice files and WhatsApp voice notes: Sarvam speech-to-text (`SARVAM_API_KEY`, romanised output).
* WhatsApp text: OK / a dish and a number still approve or edit the plan; anything with a kind word or
  several items is kitchen data. Saved at once when every name matched (a resend replaces the same day
  and dish), held for review when something didn't. Photos and PDFs are bills.
* Photos and PDFs of menus, recipe sheets and registers on the Upload card are read by Claude into rows
  of the chosen kind, then checked like a CSV.

## 2. The ledger and waste (`engine/ledger.py`, `engine/waste.py`)

Per ingredient per day: `opening + bought − used = expected closing`; `expected − counted = inventory gap`.
"Used" is cooked portions × recipe grams × (1 + prep loss), or sold portions where nothing was logged.

Waste is three losses, each counted once:

* **Leftovers**: `max(cooked − sold, kitchen-bin kg labelled with the dish ÷ portion weight)` per dish per day,
  valued at food cost. The bin fills the gap when the kitchen didn't log what it cooked.
* **Inventory**: the ledger gap at last paid price. Unlabelled kitchen-bin waste (trimmings, spoiled stock)
  is the same loss seen from the bin and is not added again.
* **Plate**: plate-bin kg ÷ portion weight × food cost. Only the bin sees this.

## 3. Forecast (`engine/forecast.py`, `engine/events.py`)

Unit: portions per dish per meal slot per day, 7 days ahead.

* **Baseline**: mean of the same weekday over the last 4 weeks.
* **Model**: gradient boosting, Poisson loss, on: same-weekday mean, lag 7, 7- and 28-day means, weekday,
  month, headcount %, holiday, **week before a major festival**, fasting period, max temperature, rain,
  **AQI**. Sold-out days (sold ≥ cooked) are nudged up 5%, since demand was at least what was cooked.
* **Choice and range**: both are walk-forward backtested over the last 4 weeks (retrained weekly); the
  lower error wins. The 10th–90th percentile of `actual ÷ forecast` per dish sets the low–high range,
  widened 4% per day ahead.
* **Events**: for each kind (cricket, concert, exam, election, dry day, wedding, bandh, pollution, promo):

  ```
  observed = mean log(day's portions ÷ same-weekday mean) on past days of that kind
           − the same on ordinary days                                  (removes drift)
  effect   = (n·observed + 3·prior) ÷ (n + 3)         prior = log(1 + team's guess or default %)
  ```

  The forecast (and its range) is multiplied by `exp(Σ effects)` for the day's events, limited to
  ±60%/−38%, and only in the event's meal slot if it has one. Each adjusted line says
  "India vs West Indies (T20): −11% (learned from 6 past days)".
* **Kitchen type** (Settings): an office cafe closes on office holidays and Sundays, light Saturdays;
  a restaurant, hotel or cloud kitchen stays open (optionally closed one weekday) and the model learns
  what festivals do to its sales.

## 4. How much to cook (`engine/plan.py`)

Smart mode (default), per dish, the newsvendor rule:

```
Cu (one portion short)     = (price − food cost) × (1 − substitution%)     margin lost on a guest turned away
Co (one portion left over) = food cost × (1 − salvage%)                    food thrown or given away
target cover               = Cu ÷ (Cu + Co), kept within 50%–97%
demand                     = forecast × R,  log R ~ Normal(μ, σ) fitted to the dish's low–high range
quantity                   = forecast × exp(μ + σ·z(target)), rounded to 5 on whichever side costs less
                             never below the contracted minimum
```

Each plan line keeps the chance it covers demand and the expected ₹ of leftovers and of lost margin at
the final number (recomputed when the manager edits it). The Plan screen totals them and compares with a
flat buffer on the same forecast. Dishes with no recipe cost use the flat buffer and say so.

Flat mode: `forecast × (1 + buffer%)`, rounded up to 5.

## 5. Buy list

`need = Σ plan portions × recipe units (incl. prep loss)`. Perishables (shelf life ≤ 7 days): buy
`need − stock` for tomorrow. Dry goods: top up to the week's forecast (at the plan's own cover ratio)
when stock falls under 3 days of use. Rounded up to pack sizes. Priced at the latest mandi modal ×
markup (flagged when older than the stale limit), else the last price paid.

## 6. Learning loop

Next day: sales and production close the loop. Accuracy per dish vs the forecast and vs the kitchen's
own plan; misses over 25% raise an alert; event effects, error ranges and the cost basket all update
on the next nightly run.

## Not yet covered

* POS/billing API pull (Petpooja, HungerBox): sales come by file for now.
* Several kitchens in one account: one kitchen per database today.
* Workforce: staff scheduling from the forecast.
* Login and roles.
* Substitution between dishes is a single setting, not learned from sold-out days.
