"""Every public source is a list of adapters tried in order (API first, then scrapers).

Each adapter fetches, parses and validates, and returns records. The first
adapter that returns valid records wins; its records are saved. If all fail, the
source's fallback runs (last known value, seasonal average or built-in table)
and an alert is raised for the team, so a bad number never reaches the forecast
silently.
"""
import logging
import traceback
from dataclasses import dataclass, field

import httpx
from sqlalchemy.orm import Session

from .. import config
from ..models import Alert, SourceRun

log = logging.getLogger("annaledger.collectors")


class AdapterError(Exception):
    pass


class Adapter:
    name = "adapter"

    def available(self, db: Session) -> tuple[bool, str]:
        return True, ""

    def fetch(self, db: Session) -> list:
        raise NotImplementedError


@dataclass
class SourceResult:
    source: str
    status: str
    adapter: str = ""
    rows: int = 0
    message: str = ""
    attempts: list = field(default_factory=list)


def http_client() -> httpx.Client:
    return httpx.Client(
        timeout=config.HTTP_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": "AnnaLedger/0.1 (kitchen demand planning)"},
    )


def run_source(db: Session, source: str, adapters: list[Adapter], save, fallback=None) -> SourceResult:
    attempts = []
    for adapter in adapters:
        ok, why = adapter.available(db)
        if not ok:
            attempts.append(f"{adapter.name}: skipped ({why})")
            continue
        try:
            records = adapter.fetch(db)
            if not records:
                raise AdapterError("no valid records returned")
            n = save(db, records, adapter.name)
            msg = "; ".join(attempts + [f"{adapter.name}: {n} rows"])
            db.add(SourceRun(source=source, adapter=adapter.name, status="ok", rows=n, message=msg))
            db.commit()
            return SourceResult(source, "ok", adapter.name, n, msg, attempts)
        except Exception as exc:  # noqa: BLE001 - any adapter failure falls through to the next
            log.warning("%s/%s failed: %s", source, adapter.name, exc)
            log.debug(traceback.format_exc())
            attempts.append(f"{adapter.name}: failed ({str(exc)[:200]})")
            db.rollback()

    status, n, extra = "failed", 0, ""
    if fallback is not None:
        try:
            n, extra = fallback(db)
            status = "fallback"
        except Exception as exc:  # noqa: BLE001
            extra = f"fallback failed: {exc}"
    msg = "; ".join(attempts + ([extra] if extra else []))
    db.add(SourceRun(source=source, adapter="fallback" if status == "fallback" else "", status=status, rows=n, message=msg))
    db.add(Alert(level="warn", kind=f"source:{source}", message=f"{source}: live sources failed, {extra or 'no fallback'}"))
    db.commit()
    return SourceResult(source, status, "fallback", n, msg, attempts)
