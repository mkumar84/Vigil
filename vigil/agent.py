"""The always-on agent: an event inbox, timers, read-only memory for scoring, a
nightly learning run, an outbox, and a publish step that is the only writer of
rules. It sleeps most of the time and wakes for short runs.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from sqlalchemy import select, insert, update, delete, func, and_, text
from sqlalchemy.exc import IntegrityError

from . import db, live
from .db import (claims, documents, events, timers, rule_packs, scores, outcomes, proposals,
                 backtests, audit_receipts, golden_labels, memory_files, daily_metrics, drift_alerts, kv)
from .features import Context, compute_features
from .learning import Example, nightly_run, apply_change, MAX_PROPOSALS
from .memory import read_only, writable, INDEX, MemoryWriteDenied
from .rules import RulePack
from .scorer import score
from .tracing import Trace

TZ = ZoneInfo("America/Toronto")
DATA = Path(os.environ.get("VIGIL_DATA", Path(__file__).resolve().parent.parent / "data"))
V1 = Path(__file__).resolve().parent.parent / "rulepacks" / "v1.yaml"
HUMAN_FROM_DAY = int(os.environ.get("VIGIL_HUMAN_FROM_DAY", "62"))


# Bumped when a code change alters replay results, so the server rebuilds once on deploy.
REPLAY_VERSION = 2   # 2: learning loop made independent of Python's hash order


def data_version(data: Path = DATA) -> int:
    m = data / "meta.json"
    return int(json.loads(m.read_text()).get("version", 1)) if m.exists() else 1


def _pack_from_row(row) -> RulePack:
    return RulePack(row.version, row.rules, row.parent_version, row.approved_by, row.note or "")


def store_explanation_eval(conn, res: dict, actor: str):
    conn.execute(delete(kv).where(kv.c.key == "explanation_eval"))
    conn.execute(insert(kv).values(key="explanation_eval", value=json.loads(json.dumps(res, default=str))))
    conn.execute(insert(audit_receipts).values(action="explanation_check", actor=actor,
                                               after={"status": res.get("status"), "overall": res.get("overall"),
                                                      "gate_pass": res.get("gate_pass")}))


class Agent:
    def __init__(self, eng):
        self.eng = eng
        db.init(eng)
        self._ctx: Context | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------ rule packs
    def live_pack(self, conn) -> RulePack:
        row = conn.execute(select(rule_packs).where(rule_packs.c.is_live == True)).first()  # noqa: E712
        if row is None:
            raise RuntimeError("no live rule pack; seed first")
        return _pack_from_row(row)

    def _insert_pack(self, conn, pack: RulePack, day=None, live=True):
        if live:
            conn.execute(update(rule_packs).values(is_live=False))
        conn.execute(insert(rule_packs).values(
            version=pack.version, parent_version=pack.parent_version, approved_by=pack.approved_by,
            note=pack.note, yaml=pack.to_yaml(), rules=pack.rules, hash=pack.hash, is_live=live,
            published_day=day))
        mem = writable(conn, actor=pack.approved_by or "seed")
        mem.write("rules/live.yaml", pack.to_yaml())

    # ------------------------------------------------------------ inbox
    def enqueue(self, type_: str, payload: dict, dedupe_key: str | None = None) -> dict:
        """Fast acknowledgement: write the event and return. Duplicates are ignored."""
        with self.eng.begin() as conn:
            try:
                r = conn.execute(insert(events).values(type=type_, payload=payload, dedupe_key=dedupe_key,
                                                       status="pending", attempts=0))
                return {"accepted": True, "event_id": r.inserted_primary_key[0], "duplicate": False}
            except IntegrityError:
                pass
        with self.eng.begin() as conn:
            row = conn.execute(select(events.c.event_id).where(events.c.dedupe_key == dedupe_key)).first()
        return {"accepted": True, "event_id": row[0] if row else None, "duplicate": True}

    def process_pending(self, limit: int = 200) -> int:
        """One active worker; pending events handled in order, in batches."""
        if not self._lock.acquire(blocking=False):
            return 0
        try:
            with self.eng.begin() as conn:
                if conn.dialect.name == "postgresql":
                    got = conn.execute(text("select pg_try_advisory_xact_lock(7701)")).scalar()
                    if not got:
                        return 0
                rows = conn.execute(select(events).where(events.c.status == "pending")
                                    .order_by(events.c.event_id).limit(limit)).all()
            n = 0
            for ev in rows:
                if ev.type == "demo.reset":
                    # restore the replayed demo (P-008 pending again), then rebuild the owner's
                    # live days from the owner log; explanation checks are kept
                    self.import_replay()
                    self.replay_owner_log()
                    n += 1
                    continue
                try:
                    with self.eng.begin() as conn:
                        self._handle(conn, ev.type, ev.payload or {})
                        conn.execute(update(events).where(events.c.event_id == ev.event_id)
                                     .values(status="done", processed_at=db.now(), attempts=ev.attempts + 1))
                except Exception as e:  # keep going; record the failure
                    with self.eng.begin() as conn:
                        conn.execute(update(events).where(events.c.event_id == ev.event_id)
                                     .values(status="failed" if ev.attempts >= 2 else "pending",
                                             attempts=ev.attempts + 1, error=repr(e)[:2000]))
                n += 1
            return n
        finally:
            self._lock.release()

    def _handle(self, conn, type_: str, p: dict):
        if type_ == "claim.received":
            self.handle_claim(conn, p)
        elif type_ == "outcome.recorded":
            conn.execute(delete(outcomes).where(outcomes.c.claim_id == p["claim_id"]))
            conn.execute(insert(outcomes).values(claim_id=p["claim_id"], outcome=p["outcome"],
                                                 source=p.get("source", "referral"), closed_day=p.get("day")))
            mem = writable(conn, actor="ledger")
            mem.append("ledger/outcomes.md", f"- day {p.get('day')}: {p['claim_id']} {p['outcome']} ({p.get('source', 'referral')})")
        elif type_ == "nightly.run":
            self.run_nightly(conn, p.get("day"), log=live.active())
        elif type_ == "live.batch":
            self.live_batch(conn)
        elif type_ == "demo.reset":
            pass    # handled outside the event transaction, see process_pending
        elif type_ == "followup.due":
            conn.execute(insert(audit_receipts).values(action="follow_up_due", actor="agent",
                                                       after=p, day=p.get("day")))
        else:
            raise ValueError(f"unknown event type {type_}")

    # ------------------------------------------------------------ scoring
    def _context(self, conn) -> Context:
        if self._ctx is None:
            ctx = Context()
            docs_by = defaultdict(list)
            for d in conn.execute(select(documents)).all():
                docs_by[d.claim_id].append(dict(d._mapping))
            for c in conn.execute(select(claims).order_by(claims.c.day, claims.c.claim_id)).all():
                compute_features(dict(c._mapping), docs_by[c.claim_id], ctx, update=True)
            self._ctx = ctx
        return self._ctx

    def handle_claim(self, conn, p: dict):
        claim, docs = p["claim"], p["documents"]
        tr = Trace(conn, "scoring")
        with tr.span("store", claim_id=claim["claim_id"]):
            if conn.execute(select(claims.c.claim_id).where(claims.c.claim_id == claim["claim_id"])).first() is None:
                conn.execute(insert(claims).values(**{k: claim.get(k) for k in
                             ("claim_id", "day", "received_date", "product", "claimant", "age_band",
                              "region", "employer", "dx_group")}))
                for d in docs:
                    conn.execute(insert(documents).values(**{k: d.get(k) for k in
                                 ("doc_id", "claim_id", "doc_type", "received_date", "ocr_text")}))
        mem = read_only(conn)                 # scoring runs cannot write memory
        with tr.span("load_memory"):
            _ = mem.index()
        pack = self.live_pack(conn)
        with tr.span("features"):
            f, ev = compute_features(claim, docs, self._context(conn), update=True)
        with tr.span("score", pack=pack.version) as s:
            res = score(f, ev, pack)
            s["score"] = res["score"]
            s["refer"] = res["refer"]
        conn.execute(insert(scores).values(claim_id=claim["claim_id"], pack_version=pack.version,
                                           score=res["score"], refer=res["refer"], fired=res["fired"],
                                           security_flags=res["security_flags"], features=f,
                                           day=claim.get("day"), trace_id=tr.id))
        if res["security_flags"]:
            conn.execute(insert(audit_receipts).values(action="security_flag", actor="agent",
                                                       after={"claim_id": claim["claim_id"],
                                                              "flags": res["security_flags"]},
                                                       trace_id=tr.id, day=claim.get("day")))
        tr.end()
        return res

    # ------------------------------------------------------------ nightly learning on stored data
    def _examples(self, conn, day: int | None):
        sealed = {r[0] for r in conn.execute(select(golden_labels.c.claim_id).where(golden_labels.c.split == "sealed"))}
        latest = {}
        for r in conn.execute(select(scores.c.claim_id, scores.c.features, scores.c.day, scores.c.score_id)
                              .order_by(scores.c.score_id)):
            latest[r.claim_id] = (r.features, r.day)
        cl = {r.claim_id: r for r in conn.execute(select(claims))}
        grp = lambda cid: {"age_band": cl[cid].age_band, "region": cl[cid].region} if cid in cl else {}
        gl = {r.claim_id: r for r in conn.execute(select(golden_labels))}
        maxday = day if day is not None else max((d for _, d in latest.values() if d is not None), default=0)
        labelled = []
        for r in conn.execute(select(outcomes)):
            if r.claim_id in sealed or r.claim_id not in latest:
                continue
            if r.closed_day is not None and r.closed_day < maxday - 90:
                continue
            g = gl.get(r.claim_id)
            labelled.append(Example(r.claim_id, latest[r.claim_id][0], {}, r.outcome == "confirmed",
                                    bool(g.is_decoy) if g else False, grp(r.claim_id), r.source))
        dev = [Example(cid, latest[cid][0], {}, bool(g.is_fraud), bool(g.is_decoy), grp(cid), "golden")
               for cid, g in gl.items() if g.split == "dev" and cid in latest and (latest[cid][1] or 0) <= maxday]
        pop = [(f, grp(cid)) for cid, (f, d) in latest.items() if d is not None and d > maxday - 30]
        return labelled, dev, pop, maxday

    def run_nightly(self, conn, day: int | None = None, log: bool = False) -> list[dict]:
        if log:
            live.log_owner(conn, {"t": "nightly", "day": day})
        tr = Trace(conn, "nightly")
        pack = self.live_pack(conn)
        with tr.span("gather") as s:
            labelled, dev, pop, maxday = self._examples(conn, day)
            s.update(labelled=len(labelled), dev=len(dev), population=len(pop))
        rejected = {r[0] for r in conn.execute(select(proposals.c.signature).where(proposals.c.status == "rejected"))}
        pending = conn.execute(select(func.count()).select_from(proposals).where(proposals.c.status == "pending")).scalar()
        with tr.span("draft_backtest_filter") as s:
            out = nightly_run(pack, labelled, dev, pop, rejected)
            s.update(proposals=len(out["proposals"]), dropped=len(out["dropped"]))
        created = []
        n0 = conn.execute(select(func.count()).select_from(proposals)).scalar()
        for i, p in enumerate(out["proposals"][: max(0, MAX_PROPOSALS - pending)]):
            pid = f"P-{n0 + i + 1:03d}"
            row = self._proposal_row(p, pid, pack.version, maxday, "pending")
            conn.execute(insert(proposals).values(**row))
            conn.execute(insert(backtests).values(proposal_id=pid, dataset="dev golden + 90-day outcomes",
                                                  precision=p["backtest_after"]["precision"],
                                                  recall=p["backtest_after"]["recall"],
                                                  decoy_rate=p["dev_after"]["decoy_rate"],
                                                  fairness_ratio=p["backtest_after"]["fairness_ratio"]))
            conn.execute(insert(audit_receipts).values(action="proposal_created", actor="nightly-run",
                                                       after={"proposal_id": pid, "kind": p["kind"],
                                                              "rule_id": p.get("rule_id")},
                                                       trace_id=tr.id, day=maxday))
            created.append(row)
        self._weekly_explanation_check(conn, tr)
        conn.execute(insert(audit_receipts).values(action="nightly_run", actor="agent",
                                                   after={"proposals": len(created), "dropped": len(out["dropped"]),
                                                          "dropped_reasons": [d["dropped_because"] for d in out["dropped"]][:20]},
                                                   trace_id=tr.id, day=maxday))
        tr.end()
        return created

    def _weekly_explanation_check(self, conn, tr):
        """Grade explanations with JevEval once a week, if a TypeSafe key is set."""
        from . import explain_eval
        if not explain_eval.configured():
            return
        last = conn.execute(select(kv.c.value).where(kv.c.key == "explanation_eval")).scalar()
        if last and last.get("ran_at"):
            age = datetime.now(timezone.utc) - datetime.fromisoformat(last["ran_at"])
            if age < timedelta(days=7):
                return
        with tr.span("explanation_check") as s:
            res = explain_eval.run_from_db(conn)
            s.update(status=res.get("status"), mean=(res.get("overall") or {}).get("mean_score"))
        store_explanation_eval(conn, res, actor="nightly-run")

    @staticmethod
    def _proposal_row(p, pid, pack_version, day, status, **extra):
        draft = {k: p[k] for k in ("when", "added", "changed", "support", "trade") if k in p}
        return dict(proposal_id=pid, kind=p["kind"], rule_id=p.get("rule_id"), draft=json.loads(json.dumps(draft, default=str)),
                    rationale=p.get("rationale"), backtest_before=p["backtest_before"],
                    backtest_after=p["backtest_after"], dev_before=p["dev_before"], dev_after=p["dev_after"],
                    expected_live_before=p.get("expected_live_precision_before"),
                    expected_live_after=p.get("expected_live_precision_after"),
                    net_benefit=p.get("net_benefit"), signature=p.get("signature"),
                    healing=json.loads(json.dumps(p.get("healing"), default=str)) if p.get("healing") else None,
                    pack_version=pack_version, status=status, proposed_day=day, **extra)

    # ------------------------------------------------------------ publish: the only writer of rules
    def decide(self, proposal_id: str, approve: bool, approver: str, reason: str, log: bool = False) -> dict:
        if not approver or not reason:
            raise ValueError("a named approver and a reason are required")
        with self.eng.begin() as conn:
            row = conn.execute(select(proposals).where(proposals.c.proposal_id == proposal_id)).first()
            if row is None:
                raise KeyError(proposal_id)
            if row.status != "pending":
                raise ValueError(f"proposal is {row.status}")
            tr = Trace(conn, "publish")
            pack = self.live_pack(conn)
            result = {"proposal_id": proposal_id, "status": "rejected"}
            if approve:
                if row.kind != "new_rule" and pack.rule(row.rule_id) is None:
                    raise ValueError("the rule this proposal changes no longer exists")
                change = {"kind": row.kind, "rule_id": row.rule_id, **row.draft}
                new = apply_change(pack, change)
                new.version = pack.version + 1
                new.parent_version = pack.version
                new.approved_by = approver
                new.note = f"{proposal_id}: {reason}"
                with tr.span("publish", version=new.version):
                    self._insert_pack(conn, new, day=row.proposed_day)
                    mem = writable(conn, actor=approver)
                    mem.append("notes/patterns.md", f"- v{new.version} ({proposal_id}, {approver}): {row.rationale[:240]}")
                conn.execute(insert(audit_receipts).values(action="publish_rule_pack", actor=approver,
                                                           before={"version": pack.version, "hash": pack.hash},
                                                           after={"version": new.version, "hash": new.hash,
                                                                  "proposal_id": proposal_id},
                                                           trace_id=tr.id))
                result = {"proposal_id": proposal_id, "status": "approved", "published_version": new.version}
            conn.execute(update(proposals).where(proposals.c.proposal_id == proposal_id).values(
                status=result["status"], decided_by=approver, reason=reason, decided_at=db.now(),
                published_version=result.get("published_version")))
            conn.execute(insert(audit_receipts).values(action=f"proposal_{result['status']}", actor=approver,
                                                       after={"proposal_id": proposal_id, "reason": reason},
                                                       trace_id=tr.id))
            if log:
                live.log_owner(conn, {"t": "decide", "signature": row.signature, "approve": approve,
                                      "approver": approver, "reason": reason})
            tr.end()
        return result

    def rollback(self, version: int, actor: str, reason: str, log: bool = False) -> dict:
        if not actor or not reason:
            raise ValueError("a named actor and a reason are required")
        with self.eng.begin() as conn:
            target = conn.execute(select(rule_packs).where(rule_packs.c.version == version)).first()
            if target is None:
                raise KeyError(version)
            live = self.live_pack(conn)
            new = _pack_from_row(target).clone()
            new.version = live.version + 1
            new.parent_version = live.version
            new.approved_by = actor
            new.note = f"Rollback to v{version}: {reason}"
            self._insert_pack(conn, new)
            conn.execute(insert(audit_receipts).values(action="rollback", actor=actor,
                                                       before={"version": live.version},
                                                       after={"version": new.version, "copied_from": version,
                                                              "reason": reason}))
            if log:
                live.log_owner(conn, {"t": "rollback", "hash": target.hash, "actor": actor, "reason": reason})
        return {"live_version": new.version, "copied_from": version}

    # ------------------------------------------------------------ timers
    SCHEDULES = {"nightly": (2, 0), "demo_reset": (3, 30)}

    def ensure_nightly_schedule(self):
        names = ["nightly"] + (["demo_reset"] if os.environ.get("VIGIL_DEMO_RESET", "0") == "1" else [])
        with self.eng.begin() as conn:
            for name in names:
                exists = conn.execute(select(timers.c.timer_id).where(and_(timers.c.name == name,
                                                                           timers.c.status == "scheduled"))).first()
                if not exists:
                    conn.execute(insert(timers).values(kind="schedule", name=name, due_at=self._next_at(*self.SCHEDULES[name]),
                                                       payload={}, status="scheduled"))

    @staticmethod
    def _next_at(hour: int, minute: int, after: datetime | None = None) -> datetime:
        t = (after or datetime.now(TZ)).astimezone(TZ)
        nxt = t.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if nxt <= t:
            nxt += timedelta(days=1)
        return nxt.astimezone(timezone.utc)

    @staticmethod
    def _next_2am(after: datetime | None = None) -> datetime:
        return Agent._next_at(2, 0, after)

    def tick(self) -> int:
        """Move due timers into the inbox; reschedule recurring ones."""
        moved = 0
        with self.eng.begin() as conn:
            due = conn.execute(select(timers).where(and_(timers.c.status == "scheduled",
                                                         timers.c.due_at <= db.now()))).all()
            for t in due:
                conn.execute(update(timers).where(timers.c.timer_id == t.timer_id).values(status="fired"))
                if t.kind == "schedule":
                    h, m = self.SCHEDULES.get(t.name, (2, 0))
                    conn.execute(insert(timers).values(kind="schedule", name=t.name, due_at=self._next_at(h, m),
                                                       payload=t.payload, status="scheduled"))
                moved += 1
        for t in due:
            kind = {"nightly": "nightly.run", "demo_reset": "demo.reset"}.get(t.name, "followup.due")
            self.enqueue(kind, t.payload or {}, dedupe_key=f"timer-{t.timer_id}")
        # live days: one batch per noon since the start date; a missed noon is caught up
        if live.due_batches():
            with self.eng.begin() as conn:
                done = len(live.get(conn, "live_batches", []))
            if done < live.due_batches():
                self.enqueue("live.batch", {}, dedupe_key=f"live-batch-{done}-{live.START}")
        return moved

    def loop(self, stop: threading.Event, every: float = 2.0):
        self.ensure_nightly_schedule()
        last_tick = 0.0
        while not stop.is_set():
            try:
                if time.time() - last_tick > 30:
                    self.tick()
                    last_tick = time.time()
                self.process_pending()
            except Exception as e:  # never let the worker die
                print("worker error", repr(e))
            stop.wait(every)

    # ------------------------------------------------------------ live days
    def live_batch(self, conn, k: int | None = None, replay: bool = False) -> dict | None:
        """Score the next batch of ten synthetic claims, as if they arrived today."""
        batches = live.get(conn, "live_batches", [])
        if k is None:
            k = len(batches)
            if k >= live.due_batches():
                return None                       # already done (e.g. rebuilt by a reset)
        if any(b["k"] == k for b in batches):
            return None
        key = f"live_batch_data_{k}"
        b = live.get(conn, key, None)          # stored when first made, so new data versions can't change it
        if b is None:
            hard = live.batch_hard_share(k)
            b = live.make_batch(k, hard=hard)
            b["data_version"] = 1 if hard == 0 else 2
            live.put(conn, key, b)
        flagged, unflagged = [], []
        for c in b["claims"]:
            res = self.handle_claim(conn, {"claim": c, "documents": b["docs"][c["claim_id"]]})
            (flagged if res["refer"] else unflagged).append(c["claim_id"])
        entry = {"k": k, "day": b["day"], "date": live.batch_date(k), "data_version": b.get("data_version", 1),
                 "claim_ids": [c["claim_id"] for c in b["claims"]],
                 "flagged": flagged, "audit": live.audit_pick(k, unflagged)}
        batches.append(entry)
        live.put(conn, "live_batches", batches)
        truth = live.get(conn, "live_truth", {})
        truth.update({cid: {kk: t[kk] for kk in ("is_fraud", "pattern", "is_decoy", "decoy_kind", "rationale")}
                      for cid, t in b["truth"].items()})
        live.put(conn, "live_truth", truth)
        conn.execute(insert(audit_receipts).values(action="live_batch", actor="agent",
                                                   after={"batch": k, "claims": len(b["claims"]), "flagged": len(flagged)},
                                                   day=b["day"]))
        if not replay:
            live.log_owner(conn, {"t": "batch", "k": k})
        return entry

    def record_outcome(self, claim_id: str, outcome: str, actor: str, reason: str, log: bool = False) -> dict:
        """An investigation outcome for a live claim: what the nightly loop learns from."""
        if outcome not in ("confirmed", "cleared"):
            raise ValueError("outcome must be confirmed or cleared")
        if not actor or not reason:
            raise ValueError("a named investigator and a reason are required")
        with self.eng.begin() as conn:
            batches = live.get(conn, "live_batches", [])
            b = next((b for b in batches if claim_id in b["claim_ids"]), None)
            if b is None:
                raise KeyError(claim_id)
            day = max(x["day"] for x in batches)
            source = "audit" if claim_id == b.get("audit") else "referral"
            self._handle(conn, "outcome.recorded", {"claim_id": claim_id, "outcome": outcome, "day": day, "source": source})
            conn.execute(insert(audit_receipts).values(action="outcome_recorded", actor=actor,
                                                       after={"claim_id": claim_id, "outcome": outcome, "reason": reason,
                                                              "source": source}, day=day))
            if log:
                live.log_owner(conn, {"t": "outcome", "claim_id": claim_id, "outcome": outcome,
                                      "actor": actor, "reason": reason})
        return {"claim_id": claim_id, "outcome": outcome, "source": source, "day": day}

    def replay_owner_log(self) -> dict:
        """After a reset, rebuild the owner's live days in the order they happened."""
        with self.eng.begin() as conn:
            entries = live.get(conn, "owner_log", [])
            live.put(conn, "live_batches", [])
            live.put(conn, "live_truth", {})
        done, skipped = 0, []
        for e in entries:
            try:
                t = e.get("t")
                if t == "batch":
                    with self.eng.begin() as conn:
                        self.live_batch(conn, k=e["k"], replay=True)
                elif t == "outcome":
                    self.record_outcome(e["claim_id"], e["outcome"], e["actor"], e["reason"])
                elif t == "nightly":
                    with self.eng.begin() as conn:
                        self.run_nightly(conn, e.get("day"))
                elif t == "decide":
                    with self.eng.begin() as conn:
                        pid = conn.execute(select(proposals.c.proposal_id).where(and_(
                            proposals.c.signature == e["signature"], proposals.c.status == "pending"))).scalar()
                    if pid is None:
                        skipped.append({**e, "why": "no pending proposal with that signature"})
                        continue
                    self.decide(pid, e["approve"], e["approver"], e["reason"])
                elif t == "rollback":
                    with self.eng.begin() as conn:
                        v = conn.execute(select(rule_packs.c.version).where(rule_packs.c.hash == e["hash"])
                                         .order_by(rule_packs.c.version)).scalar()
                    if v is None:
                        skipped.append({**e, "why": "no rule pack with that hash"})
                        continue
                    self.rollback(v, e["actor"], e["reason"])
                done += 1
            except Exception as ex:   # keep rebuilding; record what could not be replayed
                skipped.append({**e, "why": repr(ex)[:300]})
        with self.eng.begin() as conn:
            live.put(conn, "owner_log_replay", {"at": db.now().isoformat(), "replayed": done, "skipped": skipped})
        return {"replayed": done, "skipped": len(skipped)}

    # ------------------------------------------------------------ seed + replay
    def seed(self, data: Path = DATA, force: bool = False) -> dict:
        with self.eng.begin() as conn:
            have = conn.execute(select(func.count()).select_from(rule_packs)).scalar()
            if have and not force:
                return {"seeded": False, "reason": "already seeded"}
        if force:
            with self.eng.begin() as conn:
                for t in reversed(db.md.sorted_tables):
                    conn.execute(delete(t))
        L = lambda p: [json.loads(l) for l in open(data / p)]
        with self.eng.begin() as conn:
            conn.execute(insert(golden_labels), [{k: g[k] for k in ("claim_id", "split", "is_fraud", "pattern",
                                                                       "is_decoy", "rationale", "version")}
                                                 for g in L("golden_labels.jsonl")])
            mem = writable(conn, actor="seed")
            mem.write("index.md", INDEX)
            mem.write("notes/patterns.md", "# Learned patterns\n")
            mem.write("ledger/outcomes.md", "# Outcome ledger\n")
            self._insert_pack(conn, RulePack.load(V1), day=0)
        self._ctx = None
        return {"seeded": True}

    def import_replay(self, data: Path = DATA, progress=None) -> dict:
        """Run the 90-day replay and store everything it produced, so the console
        shows a real history. Decisions in it are by the simulated analyst."""
        from .simulator import run
        full = run(data, V1)                                    # simulated analyst decides everything: gates
        res = run(data, V1, live_log=progress, human_from_day=HUMAN_FROM_DAY)   # stored history
        L = lambda p: [json.loads(l) for l in open(data / p)]
        cl = L("claims.jsonl")
        docs = L("documents.jsonl")
        from .features import build_all
        F = build_all(cl, docs)
        packs = res["packs"]
        with self.eng.begin() as conn:
            for t in (scores, outcomes, proposals, backtests, audit_receipts, daily_metrics, drift_alerts,
                      claims, documents, rule_packs, events, timers):
                conn.execute(delete(t))
            conn.execute(insert(claims), [{k: c[k] for k in ("claim_id", "day", "received_date", "product",
                                                             "claimant", "age_band", "region", "employer",
                                                             "dx_group")} for c in cl])
            for i in range(0, len(docs), 2000):
                conn.execute(insert(documents), docs[i:i + 2000])
            for pk in packs:
                rp = RulePack.from_dict({k: pk[k] for k in ("version", "rules", "parent_version", "approved_by", "note")})
                conn.execute(insert(rule_packs).values(version=rp.version, parent_version=rp.parent_version,
                                                       approved_by=rp.approved_by, note=rp.note, yaml=rp.to_yaml(),
                                                       rules=rp.rules, hash=rp.hash, is_live=False,
                                                       published_day=pk["published_day"]))
            conn.execute(update(rule_packs).where(rule_packs.c.version == packs[-1]["version"]).values(is_live=True))
            mem = writable(conn, actor="replay")
            mem.write("rules/live.yaml", yaml.safe_dump({k: packs[-1][k] for k in ("version", "rules")}, sort_keys=False))
            by_version = {pk["version"]: RulePack.from_dict({k: pk[k] for k in ("version", "rules", "parent_version", "approved_by", "note")}) for pk in packs}
            rows = []
            pack_at_day = {}
            v = 1
            for d in range(90):
                for pk in packs:
                    if pk["published_day"] <= d:
                        v = pk["version"]
                pack_at_day[d] = v
            for c in cl:
                f, ev = F[c["claim_id"]]
                r = score(f, ev, by_version[pack_at_day[c["day"]]])
                rows.append(dict(claim_id=c["claim_id"], pack_version=r["pack_version"], score=r["score"],
                                 refer=r["refer"], fired=r["fired"], security_flags=r["security_flags"],
                                 features=f, day=c["day"], trace_id="replay"))
            for i in range(0, len(rows), 1000):
                conn.execute(insert(scores), rows[i:i + 1000])
            for o in res.get("outcomes", []):
                conn.execute(insert(outcomes).values(**o))
            for p in res["proposals"]:
                row = self._proposal_row(p, p["id"], p["pack_version"], p["proposed_day"], p["status"],
                                         decided_day=p.get("decided_day"), decided_by=p.get("decided_by"),
                                         reason=p.get("decision_reason"))
                conn.execute(insert(proposals).values(**row))
            for r in res["receipts"]:
                conn.execute(insert(audit_receipts).values(action=r["action"], actor=r["actor"],
                                                           after={k: v for k, v in r.items() if k not in ("action", "actor", "day")},
                                                           day=r["day"], trace_id="replay"))
            conn.execute(insert(daily_metrics), res["daily"])
            if res["drift_alerts"]:
                conn.execute(insert(drift_alerts), res["drift_alerts"])
            conn.execute(delete(kv).where(kv.c.key.in_(["replay_summary", "sealed_eval", "replay_ops"])))
            conn.execute(insert(kv).values(key="replay_ops", value=res["ops"]))
            conn.execute(insert(kv).values(key="replay_summary", value=json.loads(json.dumps(
                {**full["summary"], "stored_history_live_pack": res["summary"]["final_pack_version"],
                 "human_from_day": HUMAN_FROM_DAY, "data_version": data_version(data),
                 "replay_version": REPLAY_VERSION}, default=str))))
        from .evals import compute_gates
        gates = json.loads(json.dumps(compute_gates(data, full), default=str))
        gates["note"] = ("Gates use the full 90-day replay in which a simulated analyst decides every proposal. "
                         f"The stored history leaves proposals from day {HUMAN_FROM_DAY} on pending for a person.")
        with self.eng.begin() as conn:
            conn.execute(delete(kv).where(kv.c.key == "gates"))
            conn.execute(insert(kv).values(key="gates", value=gates))
        self._ctx = None
        self.ensure_nightly_schedule()
        return res["summary"]
