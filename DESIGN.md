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

* Phone: a bottom tab bar with five items, each with an icon and an English + Hindi label:
  **Plan · प्लान**, **Buy · खरीद**, **Stock · स्टॉक**, **Insights · रिपोर्ट**, **More · और**.
  More opens a page with Menu, Data and Settings.
* Tablet and desktop (≥ 960 px): a left sidebar with the same five, then a Setup group with Menu,
  Data and Settings.
* The daily loop in taps, starting from opening the app: **1** Approve plan → **2** See buy list →
  **3** Share on WhatsApp. Changing a dish is one tap on − or + (or typing a number) on its card.

## 2. Design system

### Direction

"A good kitchen ledger": warm paper, dark ink, a curry-leaf green for the action you should take
and turmeric for things that need a look. Calm and dense enough to trust with money, friendly
enough for 10 pm on a phone. Numbers are the hero: big, tabular, in Indian grouping (₹1,23,456).
No gradients, no glassmorphism, no stock illustrations.

### Colour roles

All colours are CSS custom properties on `:root`, swapped for dark mode under
`[data-theme="dark"]` (set from the system setting, with a toggle in More that is remembered).

| Role | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#F7F4EE` | `#121412` | Page |
| `--surface` | `#FFFFFF` | `#1B1E1B` | Cards, sheets |
| `--surface-2` | `#F1EDE5` | `#242824` | Insets, table heads, stepper |
| `--line` | `#E4DED2` | `#323731` | Borders, dividers |
| `--ink` | `#1B1F1C` | `#ECEFEA` | Body text |
| `--ink-2` | `#5C645E` | `#A3ACA5` | Secondary text (≥ 4.5:1 on bg and surface) |
| `--primary` | `#1F6B4A` | `#5CC48F` | Primary buttons, links, selected nav |
| `--on-primary` | `#FFFFFF` | `#08200F` | Text on primary |
| `--primary-soft` | `#E3F1E8` | `#173325` | Success fills, approved state |
| `--accent` | `#C77A12` (turmeric) | `#F0B254` | Edited values, highlights |
| `--accent-ink` | `#8A520A` | `#F0B254` | Turmeric as text (the base accent is 3:1, so borders and icons only) |
| `--accent-soft` | `#FBEFD9` | `#3A2C14` | "Needs a look" fills |
| `--danger` | `#B42318` | `#FF8A7A` | Errors, price spikes |
| `--danger-soft` | `#FDEBE8` | `#3B1D19` | Error fills |
| `--up` / `--down` | danger / primary | same | Price up (bad) / price down (good) |

Charts use two series colours only: `--chart-1` = primary (AnnaLedger), `--chart-2` = a neutral
warm grey (the kitchen's own plan, or "other"). A third, `--chart-3` = accent, only when a third
series is unavoidable (bin sources).

### Type

* Family: **Manrope** (bundled, variable 400–800) for Latin, **Noto Sans Devanagari** for Hindi
  and the ₹ sign. System fallbacks after. Tabular figures everywhere numbers line up.
* Scale (rem, 16 px base): `--t-xs 0.75` · `--t-sm 0.875` · `--t-md 1` · `--t-lg 1.125` ·
  `--t-xl 1.375` · `--t-2xl 1.75` · `--t-3xl 2.25` (hero numbers).
* Weights: 400 body, 600 labels and table heads, 700 headings, 800 hero numbers.
* Hindi labels sit next to or under English at `--t-xs`, never replacing it.

### Space, radius, shadow

* Spacing on a 4 px grid: `--s1 4` · `--s2 8` · `--s3 12` · `--s4 16` · `--s5 24` · `--s6 32` · `--s7 48`.
* Radius: `--r-sm 8` (inputs, chips) · `--r-md 12` (buttons) · `--r-lg 16` (cards) · `--r-full`.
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
visible focus ring (`--focus`, 3 px) on every control; skip link; landmarks; every input has a
label; status is never colour alone; `aria-live` for toasts and live totals; `lang="hi"` on Hindi
text; motion is limited to 150–250 ms fades and slides and is switched off under
`prefers-reduced-motion`.

## 3. Information architecture

```
Plan (home, /)            Tomorrow's plan: summary, approve, dish cards by meal, yesterday recap
 └─ Buy list (/buy)       By supplier, totals, change since yesterday, share, print
Stock (/inventory)        Tonight's count (searchable), then losses by ingredient
Insights (/insights)      Waste & savings · Accuracy · Ideas · Prices  (/waste → Waste tab)
More (/more)              Menu (/menu) · Data (/inbox) · Settings (/sources) · theme
```

The backend routes and JSON API stay as they were; the redesign only adds a JSON response to the
plan edit endpoint (for the live stepper), a preview + mapping step for uploads, the `/more`
page, the service worker, and redirects from `/plan` and `/waste`.
