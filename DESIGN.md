# AnnaLedger design

The plan for the UI. Read this before changing a screen. The code that implements it is
`app/static/style.css` (tokens and components), `app/static/app.js` (behaviour) and
`app/templates/` (screens).

## 1. Who uses it and the job of each screen

The main user is the **cafe manager** of a HungerBox kitchen: busy, on their feet, on a phone
between services, not technical, often more at home reading Hindi than English. A second user is
the **ops or AnnaLedger team member** who sets the kitchen up on a laptop (menu, recipes, data
uploads, keys). The design serves the manager first; setup screens can be denser.

The app exists for one nightly loop: **see tomorrow's plan, adjust, approve, get the buy list.**
Everything else supports that loop or measures how well it went.

| Screen (before) | Who | One job | After |
|---|---|---|---|
| Today | Manager | Know what tomorrow needs | Merged into **Plan** (home). Yesterday's recap becomes one line on it; the accuracy chart moves to Insights |
| Production plan | Manager | Set portions per dish and approve | **Plan** (home, `/`). `/plan` redirects |
| Buy list | Manager | Order the right amount at the right price | **Buy list**, grouped by supplier, shareable and printable |
| Inventory | Manager | Count stock tonight; see what went missing | **Stock**: the count comes first, losses second |
| Waste | Manager, owner | See money lost | Merged into **Insights → Waste** (`/waste` redirects) |
| Insights | Owner, ops | Is the forecast good, what should we change | **Insights**: Savings, Accuracy, Ideas, Prices |
| Menu and recipes | Ops | Keep dishes, recipes and costs right | **Menu** (under More) |
| Data inbox | Ops, manager | Get data in, confirm bills, review bin labels | **Data** (under More): drop a file → map columns → preview → import |
| Sources and settings | Ops | Check feeds and change settings | **Settings** (under More) |

### Navigation

* Phone: a bottom tab bar with five items: **Plan · प्लान**, **Buy · खरीद**, **Ask** (centre, filled),
  **Insights · रिपोर्ट**, **More · और**. More opens Stock, Data, Menu and Settings.
* Tablet and desktop (≥ 960 px): a quiet left sidebar: the kitchen, **Ask AnnaLedger**, recent
  questions, then Tonight (Plan, Buy list, Stock, Insights) and Setup (Menu, Data, Settings), and a
  small card with tonight's WhatsApp time.
* The daily loop in taps, starting from opening the app: **1** Approve plan → **2** See buy list →
  **3** Share on WhatsApp. Changing a dish is one tap on − or + (or typing a number) on its card.

## 2. Design system

### Direction

"A quiet ledger on good paper" (v3, Dec 2026). Warm paper, deep moss ink, one cool accent for
anything AnnaLedger worked out by itself, and a terracotta for money lost. Big, light display type
for headings and numbers; a plain sans for everything you read or tap. Calm enough to trust with
money, warm enough for 10 pm on a phone. The app talks: you can ask it a question, and it tells
you what it noticed before you ask. Numbers stay the hero, in Indian grouping (₹1,23,456).
No gradients, no glassmorphism, no stock illustrations.

### Colour roles

All colours are CSS custom properties on `:root`, swapped for dark mode under
`[data-theme="dark"]` (set from the system setting, with a toggle that is remembered). Dark mode is
deep moss, not grey, with paper-coloured buttons.

| Role | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#F7F5EE` paper | `#0A1A14` | Page |
| `--surface` | `#FFFFFF` | `#10231B` | Cards, sheets |
| `--surface-2` / `--side` | `#F1EEE6` | `#163026` / `#0D1F18` | Insets, sidebar |
| `--line` | `#E5E0D5` | `#21392F` | Borders, dividers |
| `--ink` | `#0A1A14` moss ink | `#F7F5EE` | Body text |
| `--ink-2` | `#5A625C` | `#A7B2AA` | Secondary text (≥ 4.5:1) |
| `--primary` | `#1F3B32` moss | `#F7F5EE` | Primary buttons, selected tab |
| `--good` | `#2A7350` | `#79D3A0` | Money saved, on target, approved |
| `--danger` | `#B0472A` terracotta | `#F28F6B` | Money lost, price up, errors |
| `--band` | `#FBE7DC` | `#3A2219` | Shaded "problem" span on charts, bad chart notes |
| `--ai`, `--ai-soft`, `--ai-ink` | `#2BCFD8`, `#EBF7F6`, `#0B6A70` | `#38E6EF`, `#0E2F31`, `#7FEAF0` | Anything AnnaLedger worked out: the "read" card, choices, confidence bar, focus ring |
| `--accent` | `#B7791F` turmeric | `#E9B45A` | Edited values, "needs a look" |

Charts: `--chart-1` moss (paper in dark) for the main measure, `--chart-2` sand for context or the
kitchen's own plan (dashed), `--chart-3` terracotta for loss. A target is a dashed terracotta line
with a filled label at the right edge.

### Type

* **Display: Tenor Sans** (bundled, OFL), weight 400 only, tight tracking (−0.02 to −0.035 em).
  Used for h1, h2, card headlines, hero numbers (stats, KPI tiles, the stepper) and primary buttons.
* **Text: Manrope** (bundled, 400–800) for body, labels, tables and controls; **Noto Sans
  Devanagari** for Hindi and the ₹ sign. Tabular figures wherever numbers line up.
* Scale (rem): `--t-xs .75` · `--t-sm .875` · `--t-md 1` · `--t-lg 1.125` · `--t-xl 1.375` ·
  `--t-2xl 1.875` · `--t-3xl 2.5` (page titles on desktop). Small caps labels are 11 px, +0.1 em.
* Hindi labels sit next to or under English, never replacing it.

### Motion

* Page titles and the first block **rise**: 10 px up, from a 12 px blur, over 1 s on
  `cubic-bezier(.22,1,.36,1)`, staggered by about 0.1 s.
* Cards and answer blocks **pop** (8 px up, 97% scale, 0.5 s), staggered 60 ms in a group.
* Chart lines draw in, bars grow from the axis, the confidence bar fills.
* "Checking your data" ticks its steps one by one (about 0.4 s each) before the answer appears.
* Everything is switched off under `prefers-reduced-motion`.

### Space, radius, shadow

* Spacing on a 4 px grid: `--s1 4` · `--s2 8` · `--s3 12` · `--s4 16` · `--s5 24` · `--s6 32` · `--s7 48`.
* Radius: `--r-sm 6` (buttons, chips, inputs) · `--r-md 8` (insets) · `--r-lg 12` (cards) · `--r-full`.
* Shadows are quiet: `--shadow-1` for cards on hover and the sticky approve bar, `--shadow-2`
  for sheets and toasts. Cards rely on a 1 px line, not shadow.

### Components

* **Button**: primary, secondary (outline), ghost, danger; sizes md (44 px tall) and lg (52 px,
  the approve button). Loading state: spinner + disabled + `aria-busy`. Icon buttons are 44 × 44.
* **Card**: surface, 1 px line, radius lg, padding s4 (s5 on desktop).
* **Stat**: label, hero number, one line of context. Used in rows of 2 (phone) to 4 (desktop).
* **Dish card**: name, slot, the number to cook with − / + stepper, "vs usual" delta, the main
  reason as a chip, and a disclosure for range, kg, batches and every reason. Edited cards get a
  turmeric edge and an "Edited" tag.
* **Chip / badge**: neutral, success, warning, danger. Always text, never colour alone.
* **Table**: for setup and analysis screens on desktop; on phones they become stacked rows
  (`.table-stack`), never sideways scrolling for the main data.
* **Form field**: visible label above, hint below, error text in danger with an icon; 44 px tall.
* **Segmented control / tabs**: for Insights sections and Data types.
* **Dropzone**: dashed area, drag-over state, keyboard reachable (it is a real file input).
* **Toast**: bottom-centre on phone, bottom-right on desktop, `role="status"`, auto-hides after
  5 s, stays while focused.
* **Banner**: sample data, offline, and alerts. One line, dismissible where it makes sense.
* **Empty state**: an icon, one sentence on what will appear here, and the one action that fills it.
* **Sheet**: `<dialog>` for confirmations and the WhatsApp preview.

### Ask AnnaLedger and the brief

* **Ask** (`/ask`, the centre tab on phones, `/` from anywhere on a laptop): a question box with a
  mic (browser speech recognition, `en-IN`), suggestions, and recent questions in the sidebar.
  An answer is built from blocks, always in this order: a greeting on the first answer,
  **Checked your data · N steps** (collapsible), **AnnaLedger's read** (cool card: what it compared,
  a confidence %, source chips, finding chips), then text, number tiles, charts with a note
  underneath, lists, and a **choice** with numbered options (keys 1–4). A choice can open a
  **draft** (editable message, Reject / Copy / Open in WhatsApp). Nothing is sent or approved
  without a tap.
* Answers come from `app/engine/ask.py`: keyword topics in English, Hindi and Hinglish (plan, buy,
  cost of an ingredient, waste, stock, accuracy, ideas, sales), each running the real engine. An
  unknown question gets the list of what it can answer; nothing is made up.
* **While you were closing** on the Plan screen: up to three cards found without being asked
  (cost jumps, waste trend, forecast accuracy), each with a label chip, a display headline, one
  line, a sparkline, **Ask why** and one action.
* Feed problems (a source fell back) are one-line notices with Dismiss, not banners.

### States every screen has

* **Loading**: buttons that start server work show a spinner; the nightly rebuild shows a
  full-screen "Building tomorrow's plan…" overlay because it takes about 15 s.
* **Empty**: a real sentence and the next step (for example "No plan yet. Build it now").
* **Error**: friendly 404 and 500 pages with a way home; upload errors listed by row in plain words.
* **Offline**: a service worker keeps the last plan, buy list and stock pages readable; a banner
  says "You're offline. Showing the last saved copy." and actions are paused with a toast.

### Copy

Short, plain, second person, verbs on buttons ("Approve plan", "Share on WhatsApp"). Reasons in
everyday words ("Rain + holiday, +18%"). Dates as "Wed 16 Dec". Rupees with ₹ and Indian grouping,
no paise unless it is a unit price.

### Accessibility (WCAG 2.2 AA)

Text contrast ≥ 4.5:1 (checked for both themes), large text and UI ≥ 3:1; tap targets ≥ 44 px;
visible focus ring (`--focus`, 3 px, the cool accent) on every control; skip link; landmarks; every input has a
label; status is never colour alone; `aria-live` for toasts and live totals; `lang="hi"` on Hindi
text; every answer chart has a hidden data table for screen readers; motion is switched off under
`prefers-reduced-motion`.

## 3. Information architecture

```
Plan (home, /)            Tomorrow's plan: summary, the brief, approve, dish cards by meal
Ask (/ask)                Questions in, worked answers out (POST /api/ask)
 └─ Buy list (/buy)       By supplier, totals, change since yesterday, share, print
Stock (/inventory)        Tonight's count (searchable), then losses by ingredient
Insights (/insights)      Waste & savings · Accuracy · Ideas · Prices  (/waste → Waste tab)
More (/more)              Menu (/menu) · Data (/inbox) · Settings (/sources) · theme
```

The backend routes and JSON API stay as they were; the redesign only adds a JSON response to the
plan edit endpoint (for the live stepper), a preview + mapping step for uploads, the `/more`
page, the service worker, and redirects from `/plan` and `/waste`.
