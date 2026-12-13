"""Live days: ten new synthetic claims a day for a fixed period, reviewed by the owner.

Each batch is deterministic (it depends only on the batch number), so the owner's
days can be rebuilt exactly after the nightly demo reset. The owner's actions are
kept in an ordered log and replayed after the reset; anything done with the public
demo passcode is not logged, so the reset undoes it.

Every claim, person, clinic and employer here is synthetic.
"""
from __future__ import annotations

import os
import random
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, insert, delete

from .db import kv

TZ = ZoneInfo("America/Toronto")
FIRST_DAY = 90                      # the replay covers days 0 to 89
PER_DAY = 10
DAYS = int(os.environ.get("VIGIL_LIVE_DAYS", "14"))
START = os.environ.get("VIGIL_LIVE_START", "")          # ISO date of the first batch; empty = live days off
HOUR, MINUTE = 12, 0                                     # batches arrive at noon, Toronto time
FRAUD_PATTERNS = ["template_reuse", "provider_cluster", "suspicious_timing", "dx_evidence_mismatch",
                  "document_inconsistency", "activity_contradiction"]
DECOY_KINDS = ["busy_specialist_clinic", "vacation_payout"]


def active() -> bool:
    if not START:
        return False
    try:
        start = date.fromisoformat(START)
    except ValueError:
        return False
    return start <= datetime.now(TZ).date() <= start + timedelta(days=DAYS + 1)


def make_batch(k: int, world_seed: int = 7, hard: float = 0.0) -> dict:
    """Batch k (0-based): about 3 fraud, 1 decoy and 6 legitimate claims, in a shuffled order.
    hard: share of fraud drawn as the harder v2 variant (batch 1 was made on v1, hard = 0)."""
    from .generator import World
    w = World(world_seed, hard=hard)     # same clinics and employers as the replay
    w.r = random.Random(10_000 + k)
    r = w.r
    day = FIRST_DAY + k
    n_fraud = r.choice([2, 3, 3, 4])
    kinds = ([("fraud", r.choice(FRAUD_PATTERNS)) for _ in range(n_fraud)]
             + [("decoy", r.choice(DECOY_KINDS))]
             + [("legit", None)] * (PER_DAY - n_fraud - 1))
    r.shuffle(kinds)
    for j, (kind, sub) in enumerate(kinds):
        c = w.base_claim(3000 + k * PER_DAY + j + 1, day)
        if kind == "fraud":
            w.apply_fraud(c, sub)
        elif kind == "decoy":
            w.apply_decoy(c, sub)
        w.emit(c, kind, sub)
    docs = {}
    for d in w.docs:
        docs.setdefault(d["claim_id"], []).append(d)
    return {"k": k, "day": day, "claims": w.claims, "docs": docs, "truth": {t["claim_id"]: t for t in w.truth}}


def batch_hard_share(k: int) -> float:
    """Batch 1 (13 Dec) was created on v1 data; later batches use the v2 settings."""
    from .generator import DATA_VERSIONS
    return 0.0 if k == 0 else DATA_VERSIONS[2]["hard_share"]


def audit_pick(k: int, unflagged: list[str]) -> str | None:
    """One unflagged claim a day from the random audit sample: the only way misses come to light."""
    if not unflagged:
        return None
    return random.Random(20_000 + k).choice(sorted(unflagged))


# ------------------------------------------------------------------ state in kv

def get(conn, key: str, default):
    v = conn.execute(select(kv.c.value).where(kv.c.key == key)).scalar()
    return default if v is None else v


def put(conn, key: str, value):
    conn.execute(delete(kv).where(kv.c.key == key))
    conn.execute(insert(kv).values(key=key, value=value))


def log_owner(conn, entry: dict):
    log = get(conn, "owner_log", [])
    log.append({**entry, "at": datetime.now(timezone.utc).isoformat()})
    put(conn, "owner_log", log)


def batch_date(k: int) -> str | None:
    if not START:
        return None
    try:
        return (date.fromisoformat(START) + timedelta(days=k)).isoformat()
    except ValueError:
        return None


def next_batch_at(after: datetime | None = None) -> datetime:
    t = (after or datetime.now(TZ)).astimezone(TZ)
    nxt = t.replace(hour=HOUR, minute=MINUTE, second=0, microsecond=0)
    if nxt <= t:
        nxt += timedelta(days=1)
    return nxt.astimezone(timezone.utc)


def due_batches(now: datetime | None = None) -> int:
    """How many batches should exist by now: one per noon since START, at most DAYS."""
    if not START:
        return 0
    try:
        start = date.fromisoformat(START)
    except ValueError:
        return 0
    t = (now or datetime.now(TZ)).astimezone(TZ)
    n = (t.date() - start).days + (1 if (t.hour, t.minute) >= (HOUR, MINUTE) else 0)
    return max(0, min(DAYS, n))
