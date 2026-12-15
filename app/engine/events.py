"""What local events do to demand, learned from the kitchen's own history.

Events are rare (a kitchen sees a few cricket matches or bandhs a year), too rare for the
gradient-boosting model to learn from as a feature. So each kind of event gets one multiplier:

    observed(kind) = mean over past days with that kind of
                     log(portions sold that day / same-weekday average of the 4 weeks before)
                   - the same mean over ordinary open days (removes the baseline's own drift)

    effect(kind)   = (n x observed + m x prior) / (n + m)        n = past days seen, m = 3

where the prior is log(1 + the team's guess or the default in models.EVENT_KINDS). With no history
the effect is the prior; after a dozen matches it is almost all the kitchen's own data. The
forecast for an event day is multiplied by exp(sum of the effects of its events), restricted to the
event's meal slots when it has them.
"""
import math
from collections import defaultdict
from datetime import date, timedelta

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import EVENT_KINDS, LocalEvent

PRIOR_WEIGHT = 3.0
MAX_EFFECT = math.log(1.6)  # never move a forecast by more than +60% / -38% on events alone


def events_by_date(db: Session, start: date, end: date) -> dict[date, list[LocalEvent]]:
    out = defaultdict(list)
    for ev in db.scalars(select(LocalEvent).where(LocalEvent.date >= start, LocalEvent.date <= end)):
        out[ev.date].append(ev)
    return out


def _prior(ev: LocalEvent) -> float:
    pct = ev.impact_pct if ev.impact_pct is not None else EVENT_KINDS.get(ev.kind, EVENT_KINDS["other"])[1]
    return math.log(max(0.05, 1 + pct / 100.0))


def learn(db: Session, panel, until: date) -> dict:
    """{kind: dict(effect=log multiplier, n=days seen, observed=log or None, prior=log)}"""
    if panel is None:
        return {}
    evs = events_by_date(db, panel.start, until)
    totals = np.nansum(panel.y, axis=0)  # portions per day, all dishes
    has = (~np.isnan(panel.y)).any(axis=0)
    logs_by_kind = defaultdict(list)
    ordinary = []
    priors = defaultdict(list)
    for t in range(28, min(panel.pos(until), panel.y.shape[1] - 1) + 1):
        if not has[t] or totals[t] <= 0:
            continue
        d = panel.start + timedelta(days=t)
        same = [totals[t - 7 * i] for i in range(1, 5) if has[t - 7 * i] and totals[t - 7 * i] > 0]
        if len(same) < 2:
            continue
        lr = math.log(totals[t] / float(np.mean(same)))
        day_events = [e for e in evs.get(d, []) if not e.slots]  # slot-only events don't explain the day total
        if day_events:
            for kind in {e.kind for e in day_events}:
                logs_by_kind[kind].append(lr)
        elif not evs.get(d):
            ordinary.append(lr)
    drift = float(np.mean(ordinary)) if ordinary else 0.0
    for ev_list in events_by_date(db, panel.start, until + timedelta(days=60)).values():
        for e in ev_list:
            priors[e.kind].append(_prior(e))
    out = {}
    for kind in set(priors) | set(logs_by_kind):
        prior = float(np.mean(priors[kind])) if priors.get(kind) else math.log(1 + EVENT_KINDS.get(kind, EVENT_KINDS["other"])[1] / 100)
        obs = logs_by_kind.get(kind, [])
        n = len(obs)
        observed = float(np.mean(obs)) - drift if n else None
        eff = (n * observed + PRIOR_WEIGHT * prior) / (n + PRIOR_WEIGHT) if n else prior
        out[kind] = dict(effect=max(-MAX_EFFECT, min(MAX_EFFECT, eff)), n=n, observed=observed, prior=prior)
    return out


def adjustment(day_events: list[LocalEvent], slot: str, effects: dict) -> tuple[float, list[str]]:
    """Multiplier for one dish-slot on one day, and the reason lines."""
    total, reasons = 0.0, []
    for kind in sorted({e.kind for e in day_events}):
        evs = [e for e in day_events if e.kind == kind and (not e.slots or slot in e.slots.split(","))]
        if not evs:
            continue
        info = effects.get(kind) or dict(effect=_prior(evs[0]), n=0)
        # a team's own guess for this specific event beats the kind's average when there is no history
        eff = info["effect"] if info["n"] else _prior(evs[0])
        total += eff
        pct = (math.exp(eff) - 1) * 100
        basis = f"learned from {info['n']} past day{'s' if info['n'] != 1 else ''}" if info["n"] else "first time: starting guess"
        if abs(pct) >= 1:
            reasons.append(f"{evs[0].name}: {pct:+.0f}% ({basis})")
    total = max(-MAX_EFFECT, min(MAX_EFFECT, total))
    return math.exp(total), reasons
