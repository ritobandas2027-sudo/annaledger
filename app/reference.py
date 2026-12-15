"""Built-in reference tables used as fallbacks when public sources are unreachable.

Festival and Islamic-calendar dates move every year and the ones below are
approximate. The Calendarific adapter replaces them with exact dates when a key
is configured, and the team can add or fix days on the Sources screen.
"""
from datetime import date, timedelta

# (date, name, closes_office)
HOLIDAYS = [
    # 2025 (second half)
    ("2025-08-09", "Raksha Bandhan", False),
    ("2025-08-15", "Independence Day", True),
    ("2025-08-16", "Janmashtami", True),
    ("2025-10-02", "Gandhi Jayanti / Dussehra", True),
    ("2025-10-20", "Diwali", True),
    ("2025-10-22", "Govardhan Puja", False),
    ("2025-10-23", "Bhai Dooj", False),
    ("2025-11-05", "Guru Nanak Jayanti", True),
    ("2025-12-25", "Christmas", True),
    # 2026
    ("2026-01-01", "New Year's Day", False),
    ("2026-01-26", "Republic Day", True),
    ("2026-03-04", "Holi", True),
    ("2026-03-21", "Eid ul-Fitr", True),
    ("2026-03-26", "Ram Navami", False),
    ("2026-03-31", "Mahavir Jayanti", False),
    ("2026-04-03", "Good Friday", True),
    ("2026-04-14", "Ambedkar Jayanti", False),
    ("2026-05-01", "Buddha Purnima", False),
    ("2026-05-27", "Eid al-Adha", True),
    ("2026-06-26", "Muharram", False),
    ("2026-08-15", "Independence Day", True),
    ("2026-08-28", "Raksha Bandhan", False),
    ("2026-09-04", "Janmashtami", True),
    ("2026-10-02", "Gandhi Jayanti", True),
    ("2026-10-20", "Dussehra", True),
    ("2026-11-08", "Diwali", True),
    ("2026-11-09", "Govardhan Puja", True),
    ("2026-11-11", "Bhai Dooj", False),
    ("2026-11-24", "Guru Nanak Jayanti", True),
    ("2026-12-25", "Christmas", True),
    # 2027
    ("2027-01-01", "New Year's Day", False),
    ("2027-01-26", "Republic Day", True),
    ("2027-03-10", "Eid ul-Fitr", True),
    ("2027-03-22", "Holi", True),
    ("2027-03-26", "Good Friday", True),
    ("2027-04-14", "Ambedkar Jayanti", False),
    ("2027-04-15", "Ram Navami", False),
    ("2027-05-17", "Eid al-Adha", True),
    ("2027-08-15", "Independence Day", True),
    ("2027-08-17", "Raksha Bandhan", False),
    ("2027-08-25", "Janmashtami", True),
    ("2027-10-02", "Gandhi Jayanti", True),
    ("2027-10-09", "Dussehra", True),
    ("2027-10-29", "Diwali", True),
    ("2027-11-14", "Guru Nanak Jayanti", True),
    ("2027-12-25", "Christmas", True),
]

# (start, end, name): fasting periods that change what people order
FASTING = [
    ("2025-09-22", "2025-10-01", "Sharad Navratri"),
    ("2026-02-18", "2026-03-19", "Ramzan"),
    ("2026-03-19", "2026-03-27", "Chaitra Navratri"),
    ("2026-10-11", "2026-10-19", "Sharad Navratri"),
    ("2027-02-08", "2027-03-09", "Ramzan"),
    ("2027-04-07", "2027-04-15", "Chaitra Navratri"),
    ("2027-09-30", "2027-10-08", "Sharad Navratri"),
]

# Gurugram monthly normals: (avg max °C, avg min °C, rainy-day probability, mm on a rainy day)
SEASONAL_WEATHER = {
    1: (20, 7, 0.08, 8), 2: (24, 10, 0.08, 8), 3: (30, 15, 0.06, 6),
    4: (36, 21, 0.04, 5), 5: (40, 26, 0.08, 8), 6: (39, 28, 0.25, 15),
    7: (35, 27, 0.5, 20), 8: (34, 26, 0.45, 18), 9: (34, 24, 0.25, 15),
    10: (33, 19, 0.04, 6), 11: (28, 13, 0.02, 4), 12: (22, 8, 0.05, 6),
}

# Gurugram monthly air quality normals (US AQI, typical daily max). Approximate, used only when the
# Open-Meteo air-quality feed cannot be reached; winter smog (Nov-Jan) is the part that moves demand.
SEASONAL_AQI = {1: 230, 2: 180, 3: 150, 4: 160, 5: 165, 6: 135, 7: 85, 8: 75, 9: 95, 10: 185, 11: 290, 12: 250}

# Festivals big enough that the days before them change how people eat out and order in
# (shopping, family meals at home, office parties). Matched against holiday names.
MAJOR_FESTIVALS = ("diwali", "holi", "eid", "christmas", "new year", "dussehra", "raksha bandhan", "durga puja", "lohri")
PRE_FESTIVAL_DAYS = 7

# Dry days that apply across Delhi NCR every year (no liquor served): restaurants and hotels with a bar
# feel these. State-specific and election dry days come from a calendar feed or are typed in.
FIXED_DRY_DAYS = [(1, 26, "Republic Day (dry day)"), (8, 15, "Independence Day (dry day)"), (10, 2, "Gandhi Jayanti (dry day)")]

# Words in a calendar feed's event title -> event kind (see models.EVENT_KINDS)
EVENT_KEYWORDS = [
    ("cricket", ("cricket", " vs ", " v ", "ipl", "t20", "odi", "test match", "world cup")),
    ("election", ("election", "polling", "voting", "matdan")),
    ("dry_day", ("dry day",)),
    ("exam", ("exam", "board", "jee", "neet", "cuet")),
    ("concert", ("concert", "live", "festival", "expo", "marathon", "match day")),
    ("bandh", ("bandh", "strike", "chakka jam", "protest", "road closure")),
    ("pollution", ("grap", "pollution", "odd-even", "odd even")),
    ("wedding", ("wedding", "shaadi", "saya", "muhurat")),
    ("promo", ("offer", "promo", "discount", "happy hour")),
]


def event_kind_for(title: str) -> str:
    t = f" {title.lower()} "
    for kind, words in EVENT_KEYWORDS:
        if any(w in t for w in words):
            return kind
    return "other"


# Indian crop seasons by month, used as a "season" feature and label
def season_for(d: date) -> str:
    m = d.month
    if m in (12, 1, 2):
        return "winter (rabi growing)"
    if m in (3, 4, 5):
        return "summer (rabi harvest)"
    if m in (6, 7, 8, 9):
        return "monsoon (kharif growing)"
    return "post-monsoon (kharif harvest)"


# Mandi commodity name variants -> our commodity key (lower case)
COMMODITY_ALIASES = {
    "onion": ["onion", "onion red", "onion (red)", "big onion"],
    "tomato": ["tomato", "tomato (hybrid)", "tomato local"],
    "potato": ["potato", "potato (red)", "potato desi"],
    "green peas": ["green peas", "peas wet", "peas(dry)", "peas cod"],
    "capsicum": ["capsicum"],
    "cauliflower": ["cauliflower"],
    "ginger": ["ginger(green)", "ginger (green)", "ginger"],
    "garlic": ["garlic"],
    "green chilli": ["green chilli", "green chilly", "chilly capsicum"],
    "coriander": ["coriander(leaves)", "coriander (leaves)", "coriander leaves"],
    "lemon": ["lemon", "lime"],
    "rice": ["rice", "paddy(dhan)(basmati)", "basmati rice"],
    "wheat atta": ["wheat atta", "atta"],
    "arhar dal": ["arhar dal(tur dal)", "arhar (tur/red gram)(whole)", "tur dal"],
    "urad dal": ["black gram dal (urd dal)", "black gram (urd beans)(whole)", "urad dal"],
    "kabuli chana": ["kabuli chana(chickpeas-white)", "bengal gram(gram)(whole)", "chana"],
    "sugar": ["sugar"],
    "maida": ["maida atta", "maida"],
}


def normalise_commodity(raw: str) -> str | None:
    r = (raw or "").strip().lower()
    for key, names in COMMODITY_ALIASES.items():
        if r == key or r in names:
            return key
    for key, names in COMMODITY_ALIASES.items():
        if any(r.startswith(n) for n in names):
            return key
    return None


# Cheaper swaps suggested when a commodity's price spikes
SWAPS = {
    "tomato": "use tomato puree for gravies (about 1 kg puree per 4 kg tomato) and keep fresh tomato for salads",
    "onion": "buy for one day at a time and use onion paste batches across gravies",
    "green peas": "switch to frozen peas until prices ease",
    "capsicum": "swap capsicum in mix veg for beans or carrot",
    "cauliflower": "swap aloo gobi for aloo matar or jeera aloo",
    "coriander": "cut garnish to half and use dried kasuri methi in gravies",
    "lemon": "serve lemon wedges on request only",
    "green chilli": "use red chilli powder in cooked dishes",
    "ginger": "use ginger paste",
    "garlic": "use garlic paste",
    "potato": "push rice and dal dishes over potato dishes on the menu board",
}


def holiday_table():
    return [(date.fromisoformat(d), n, c) for d, n, c in HOLIDAYS]


def fasting_for(d: date):
    for s, e, name in FASTING:
        if date.fromisoformat(s) <= d <= date.fromisoformat(e):
            return name
    return ""


def daterange(a: date, b: date):
    while a <= b:
        yield a
        a += timedelta(days=1)
