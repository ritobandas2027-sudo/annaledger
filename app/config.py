"""Settings, read from environment variables (see .env.example).

Kitchen-level settings that the manager can change in the app (buffer, location,
mandi markets) live in the `settings` table instead; the values here are only
their first defaults.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if v.strip():
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(BASE_DIR / ".env")
DATA_DIR = Path(os.getenv("ANNALEDGER_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DATA_DIR / 'annaledger.db'}")

# Public data sources. Keys are optional: without them the app falls back to
# scrapers, the last known value, or built-in seasonal/holiday tables.
DATA_GOV_IN_API_KEY = os.getenv("DATA_GOV_IN_API_KEY", "")
CALENDARIFIC_API_KEY = os.getenv("CALENDARIFIC_API_KEY", "")
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "20"))

# LLM parsing of bill photos (optional). Uses the Anthropic SDK credentials:
# ANTHROPIC_API_KEY, or a profile from `ant auth login`.
LLM_BILL_PARSING = os.getenv("LLM_BILL_PARSING", "auto")  # auto | off
LLM_MODEL = os.getenv("ANNALEDGER_LLM_MODEL", "claude-opus-5-5")

# WhatsApp delivery. "log" writes messages to the outbox table only.
WHATSAPP_PROVIDER = os.getenv("WHATSAPP_PROVIDER", "log")  # log | gupshup
GUPSHUP_API_KEY = os.getenv("GUPSHUP_API_KEY", "")
GUPSHUP_SOURCE_NUMBER = os.getenv("GUPSHUP_SOURCE_NUMBER", "")
GUPSHUP_APP_NAME = os.getenv("GUPSHUP_APP_NAME", "")

# Background scheduler (collectors + nightly run). Off by default in tests.
SCHEDULER_ENABLED = os.getenv("SCHEDULER_ENABLED", "1") == "1"

# Defaults for kitchen settings (editable on the Sources/Settings screen).
DEFAULT_SETTINGS = {
    "kitchen_name": "HungerBox Cafe, Cyber City (sample)",
    "latitude": "28.4950",
    "longitude": "77.0895",
    "state": "Haryana",
    "calendarific_location": "in-hr",
    "mandi_states": "Haryana,NCT of Delhi",
    "mandi_markets": "Gurgaon,Azadpur",
    "buffer_pct": "10",               # open decision: safety buffer on top of forecast
    "approver_role": "Cafe manager",  # open decision: who approves the plan
    "forecast_unit": "portions",      # open decision: portions, with batch kg shown alongside
    "nightly_run_time": "22:00",
    "whatsapp_send_time": "22:30",
    "whatsapp_language": "en",        # en | hi
    "manager_phone": "",
    "price_stale_days": "3",
}
