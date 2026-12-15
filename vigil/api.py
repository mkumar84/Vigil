"""Vigil HTTP API (FastAPI). Run: uvicorn vigil.api:app"""
from __future__ import annotations

import os
import threading
from typing import Optional

from fastapi import FastAPI, HTTPException, Header, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import select, func, desc, delete, insert

from . import db
from .agent import Agent
from .db import (claims, documents, scores, outcomes, proposals, rule_packs, audit_receipts,
                 daily_metrics, drift_alerts, traces, memory_files, kv, events, golden_labels)
from .memory import read_only

API_KEY = os.environ.get("VIGIL_API_KEY", "")
DEMO_OPEN = os.environ.get("VIGIL_DEMO_OPEN", "1") == "1"   # public demo: decisions allowed for named visitors
DEMO_PASSCODE = os.environ.get("VIGIL_DEMO_PASSCODE", "")    # when set, demo decisions need it
OWNER_PASSCODE = os.environ.get("VIGIL_OWNER_PASSCODE", "")  # the owner's actions survive the nightly reset
DIGEST_CAP = int(os.environ.get("VIGIL_DIGEST_CAP", "25"))

app = FastAPI(title="Vigil", version="1.0",
              description="Always-on disability claims fraud agent with governed daily learning "
                          "(fictional Meridian Insurance Group, synthetic data).")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])  # includes X-Vigil-Passcode

eng = db.engine()
agent = Agent(eng)
_stop = threading.Event()
_replay_state = {"status": "idle", "day": None, "error": None}


def require_key(key: Optional[str], demo_ok: bool = False, passcode: Optional[str] = None) -> str:
    """Returns who is acting: "admin", "owner" (kept through the nightly reset) or "demo" (undone by it)."""
    if API_KEY and key == API_KEY:
        return "admin"
    if demo_ok and OWNER_PASSCODE and passcode == OWNER_PASSCODE:
        return "owner"
    if demo_ok and DEMO_OPEN:
        if DEMO_PASSCODE and passcode != DEMO_PASSCODE:
            raise HTTPException(403, "Changing the public demo needs the demo passcode. Everything else is open to "
                                     "explore, and the demo resets to its replayed state every night.")
        return "demo"
    if API_KEY and key != API_KEY:
        raise HTTPException(401, "missing or wrong X-Vigil-Key")
    return "admin"


def _who(role: str, name: str) -> str:
    return f"demo:{name}" if role == "demo" else name


def rows(q):
    with eng.begin() as conn:
        return [dict(r._mapping) for r in conn.execute(q)]


def one(q):
    r = rows(q)
    return r[0] if r else None


@app.on_event("startup")
def _startup():
    agent.seed()
    if os.environ.get("VIGIL_WORKER", "1") == "1":
        threading.Thread(target=agent.loop, args=(_stop,), daemon=True).start()
    # first explanation check runs as soon as a TypeSafe key is present, then weekly from the nightly run
    from .explain_eval import configured, EVAL_VERSION
    if configured():
        with eng.begin() as conn:
            done = conn.execute(select(kv.c.value).where(kv.c.key == "explanation_eval")).scalar()
            replayed = conn.execute(select(kv.c.value).where(kv.c.key == "replay_summary")).first()
        stale = not done or (done or {}).get("eval_version") != EVAL_VERSION
        if stale and replayed:
            threading.Thread(target=_run_explanation_job, args=(30, "startup"), daemon=True).start()
    # a new synthetic data version is loaded once: the replay is rebuilt and the owner's live days replayed on top
    from .agent import data_version, REPLAY_VERSION
    with eng.begin() as conn:
        summ = conn.execute(select(kv.c.value).where(kv.c.key == "replay_summary")).scalar()
    if summ and (summ.get("data_version", 1), summ.get("replay_version", 1)) != (data_version(), REPLAY_VERSION):
        agent.enqueue("demo.reset", {"why": f"data v{data_version()}, replay v{REPLAY_VERSION}"},
                      dedupe_key=f"rebuild-d{data_version()}-r{REPLAY_VERSION}")
    if os.environ.get("VIGIL_AUTO_REPLAY", "0") == "1":
        with eng.begin() as conn:
            done = conn.execute(select(kv.c.value).where(kv.c.key == "replay_summary")).first()
        if not done:
            _start_replay()


@app.on_event("shutdown")
def _shutdown():
    _stop.set()


# ------------------------------------------------------------------ overview
@app.get("/health")
def health():
    with eng.begin() as conn:
        live = conn.execute(select(rule_packs.c.version).where(rule_packs.c.is_live == True)).scalar()  # noqa: E712
        pend = conn.execute(select(func.count()).select_from(events).where(events.c.status == "pending")).scalar()
    return {"ok": True, "live_pack": live, "pending_events": pend, "replay": _replay_state,
            "demo": {"passcode_required": bool(DEMO_PASSCODE),
                     "resets_daily": os.environ.get("VIGIL_DEMO_RESET", "0") == "1",
                     "reset_time": "03:30 America/Toronto",
                     "note": "Decisions, outcomes, rollbacks and on-demand nightly runs need the demo passcode. "
                             "Every night the demo returns to its replayed state and the owner's live days are "
                             "rebuilt on top; changes made with the demo passcode are undone."}}


@app.get("/summary")
def summary():
    s = one(select(kv.c.value).where(kv.c.key == "replay_summary"))
    g = one(select(kv.c.value).where(kv.c.key == "gates"))
    live = one(select(rule_packs.c.version, rule_packs.c.hash, rule_packs.c.approved_by)
               .where(rule_packs.c.is_live == True))  # noqa: E712
    pending = one(select(func.count().label("n")).select_from(proposals).where(proposals.c.status == "pending"))
    return {"replay": s["value"] if s else None, "gates": g["value"] if g else None,
            "live_pack": live, "pending_proposals": pending["n"] if pending else 0,
            "disclaimer": "Meridian Insurance Group is fictional; all data is synthetic."}


@app.get("/gates")
def gates():
    g = one(select(kv.c.value).where(kv.c.key == "gates"))
    if not g:
        raise HTTPException(404, "run the replay first")
    out = g["value"]
    from .explain_eval import GATE_MEAN, GATE_PASS_RATE, configured
    e = one(select(kv.c.value).where(kv.c.key == "explanation_eval"))
    ev = e["value"] if e else None
    out["gate1"]["explanation_quality"] = {
        "tool": "DeepEval JevEval",
        "bar": {"mean_score": GATE_MEAN, "pass_rate": GATE_PASS_RATE},
        "status": (ev or {}).get("status") or ("not_run" if configured() else "not_configured"),
        "overall": (ev or {}).get("overall"), "gate_pass": (ev or {}).get("gate_pass"),
        "ran_at": (ev or {}).get("ran_at")}
    return out


@app.get("/metrics/daily")
def metrics_daily():
    data = rows(select(daily_metrics).order_by(daily_metrics.c.day))
    with eng.begin() as conn:
        refs = conn.execute(select(scores.c.day, scores.c.claim_id).where(scores.c.refer == True)).all()  # noqa: E712
        conf = {r.claim_id: r.outcome for r in conn.execute(select(outcomes.c.claim_id, outcomes.c.outcome))}
    by = {}
    for d, cid in refs:
        b = by.setdefault(d, [0, 0])
        if cid in conf:
            b[1] += 1
            b[0] += conf[cid] == "confirmed"
    for r in data:
        c, n = by.get(r["day"], [0, 0])
        r["referrals_closed"] = n
        r["referrals_confirmed"] = c
    return data


# ------------------------------------------------------------------ claims
@app.get("/claims")
def list_claims(refer: Optional[bool] = None, day: Optional[int] = None, limit: int = Query(50, le=500),
                offset: int = 0):
    q = (select(scores.c.claim_id, scores.c.score, scores.c.refer, scores.c.pack_version, scores.c.day,
                scores.c.fired, scores.c.security_flags, claims.c.product, claims.c.employer, claims.c.region)
         .join(claims, claims.c.claim_id == scores.c.claim_id))
    if refer is not None:
        q = q.where(scores.c.refer == refer)
    if day is not None:
        q = q.where(scores.c.day == day)
    q = q.order_by(desc(scores.c.day), desc(scores.c.score)).limit(limit).offset(offset)
    out = rows(q)
    oc = {r["claim_id"]: r for r in rows(select(outcomes))}
    for r in out:
        r["reasons"] = [f["name"] for f in (r.pop("fired") or [])]
        r["outcome"] = oc.get(r["claim_id"], {}).get("outcome")
        r["security_flag"] = bool(r.pop("security_flags"))
    return out


@app.get("/outbox/digest")
def digest(day: Optional[int] = None):
    if day is None:
        day = one(select(func.max(scores.c.day).label("d")))["d"]
    refs = list_claims(refer=True, day=day, limit=500)
    return {"day": day, "cap": DIGEST_CAP, "total_referrals": len(refs), "shown": refs[:DIGEST_CAP],
            "held_back": max(0, len(refs) - DIGEST_CAP)}


@app.get("/claims/{claim_id}")
def get_claim(claim_id: str):
    c = one(select(claims).where(claims.c.claim_id == claim_id))
    if not c:
        raise HTTPException(404)
    c["documents"] = rows(select(documents).where(documents.c.claim_id == claim_id).order_by(documents.c.doc_id))
    c["score"] = one(select(scores).where(scores.c.claim_id == claim_id).order_by(desc(scores.c.score_id)))
    c["outcome"] = one(select(outcomes).where(outcomes.c.claim_id == claim_id))
    c.pop("claimant", None)
    return c


def _llm_stat(source: str):
    with eng.begin() as conn:
        cur = conn.execute(select(kv.c.value).where(kv.c.key == "llm_stats")).scalar() or {"calls": 0, "by_source": {}}
        cur["calls"] = cur.get("calls", 0) + 1
        k = source.split(" (")[0]
        cur.setdefault("by_source", {})[k] = cur["by_source"].get(k, 0) + 1
        if "failed" in source or "unavailable" in source:
            cur["fallbacks"] = cur.get("fallbacks", 0) + 1
        conn.execute(delete(kv).where(kv.c.key == "llm_stats"))
        conn.execute(insert(kv).values(key="llm_stats", value=cur))


@app.get("/claims/{claim_id}/explain")
def explain_claim(claim_id: str):
    from .llm import explain
    s = one(select(scores).where(scores.c.claim_id == claim_id).order_by(desc(scores.c.score_id)))
    if not s:
        raise HTTPException(404)
    out = explain({"score": s["score"], "refer": s["refer"], "fired": s["fired"] or []})
    _llm_stat(out["source"])
    return out


@app.get("/claims/{claim_id}/score")
def get_score(claim_id: str):
    s = one(select(scores).where(scores.c.claim_id == claim_id).order_by(desc(scores.c.score_id)))
    if not s:
        raise HTTPException(404)
    s.pop("features", None)
    return s


# ------------------------------------------------------------------ inbox
class EventIn(BaseModel):
    type: str
    payload: dict
    dedupe_key: Optional[str] = None


@app.post("/events")
def post_event(e: EventIn, x_vigil_key: Optional[str] = Header(None)):
    require_key(x_vigil_key)
    if e.type not in ("claim.received", "outcome.recorded", "nightly.run", "followup.due"):
        raise HTTPException(400, "unknown event type")
    return agent.enqueue(e.type, e.payload, e.dedupe_key)


# ------------------------------------------------------------------ proposals
@app.get("/proposals")
def list_proposals(status: Optional[str] = None):
    q = select(proposals).order_by(desc(proposals.c.created_at), desc(proposals.c.proposal_id))
    if status:
        q = q.where(proposals.c.status == status)
    return rows(q)


@app.get("/proposals/{pid}")
def get_proposal(pid: str):
    p = one(select(proposals).where(proposals.c.proposal_id == pid))
    if not p:
        raise HTTPException(404)
    return p


@app.get("/proposals/{pid}/explain")
def explain_proposal(pid: str):
    """The self-healing record (why, what changed, expected effect, guardrails, examples)
    plus a plain-language account."""
    from .llm import explain_proposal as ex
    p = one(select(proposals).where(proposals.c.proposal_id == pid))
    if not p:
        raise HTTPException(404)
    out = ex(p)
    _llm_stat(out["source"])
    return {"proposal_id": pid, "status": p["status"], "healing": p.get("healing"), "explanation": out}


class Decision(BaseModel):
    approve: bool
    approver: str = Field(min_length=2, max_length=80)
    reason: str = Field(min_length=3, max_length=500)


@app.post("/proposals/{pid}/decision")
def decide(pid: str, d: Decision, x_vigil_key: Optional[str] = Header(None),
           x_vigil_passcode: Optional[str] = Header(None)):
    role = require_key(x_vigil_key, demo_ok=True, passcode=x_vigil_passcode)
    try:
        return agent.decide(pid, d.approve, _who(role, d.approver), d.reason, log=role == "owner")
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/runs/nightly")
def run_nightly(x_vigil_key: Optional[str] = Header(None), x_vigil_passcode: Optional[str] = Header(None)):
    role = require_key(x_vigil_key, demo_ok=True, passcode=x_vigil_passcode)
    with eng.begin() as conn:
        created = agent.run_nightly(conn, log=role == "owner")
    return {"created": [p["proposal_id"] for p in created]}


# ------------------------------------------------------------------ live days
class OutcomeIn(BaseModel):
    outcome: str = Field(pattern="^(confirmed|cleared)$")
    investigator: str = Field(min_length=2, max_length=80)
    reason: str = Field(min_length=3, max_length=500)


@app.post("/claims/{claim_id}/outcome")
def record_outcome(claim_id: str, o: OutcomeIn, x_vigil_key: Optional[str] = Header(None),
                   x_vigil_passcode: Optional[str] = Header(None)):
    """Confirm or clear a live claim after review. Outcomes are what the nightly loop learns from."""
    role = require_key(x_vigil_key, demo_ok=True, passcode=x_vigil_passcode)
    try:
        return agent.record_outcome(claim_id, o.outcome, _who(role, o.investigator), o.reason, log=role == "owner")
    except KeyError:
        raise HTTPException(404, "Outcomes can be recorded only for live-day claims.")
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.get("/live")
def live_days():
    """The live days: ten new synthetic claims each day at noon (Toronto), for the owner to review.
    The answer key for a claim appears only once an outcome is recorded."""
    from . import live
    with eng.begin() as conn:
        batches = live.get(conn, "live_batches", [])
        truth = live.get(conn, "live_truth", {})
        rep = live.get(conn, "owner_log_replay", None)
    ids = [cid for b in batches for cid in b["claim_ids"]]
    sc = {}
    if ids:
        for r in rows(select(scores).where(scores.c.claim_id.in_(ids)).order_by(scores.c.score_id)):
            sc[r["claim_id"]] = r
    oc = {r["claim_id"]: r for r in rows(select(outcomes).where(outcomes.c.claim_id.in_(ids)))} if ids else {}
    who = {}
    if ids:
        for r in rows(select(audit_receipts).where(audit_receipts.c.action == "outcome_recorded")
                      .order_by(audit_receipts.c.receipt_id)):
            a = r.get("after") or {}
            if a.get("claim_id") in oc:
                who[a["claim_id"]] = {"by": r["actor"], "reason": a.get("reason"), "at": r.get("at")}
    days = []
    for b in sorted(batches, key=lambda x: x["k"], reverse=True):
        items = []
        for cid in b["claim_ids"]:
            s = sc.get(cid, {})
            o = oc.get(cid)
            to_review = bool(s.get("refer")) or cid == b.get("audit")
            item = {"claim_id": cid, "score": s.get("score"), "refer": s.get("refer"),
                    "pack_version": s.get("pack_version"), "reasons": [f["name"] for f in (s.get("fired") or [])],
                    "security_flag": bool(s.get("security_flags")), "audit_sample": cid == b.get("audit"),
                    "to_review": to_review, "outcome": o["outcome"] if o else None,
                    "decision": who.get(cid) if o else None}
            if o and cid in truth:
                t = truth[cid]
                item["answer_key"] = {"is_fraud": t["is_fraud"], "pattern": t["pattern"],
                                      "is_decoy": t["is_decoy"], "decoy_kind": t["decoy_kind"],
                                      "rationale": t["rationale"],
                                      "outcome_matches": (o["outcome"] == "confirmed") == t["is_fraud"]}
            items.append(item)
        reviewable = [i for i in items if i["to_review"]]
        days.append({"batch": b["k"] + 1, "day": b["day"], "date": b.get("date"), "claims": items,
                     "flagged": len(b["flagged"]), "to_review": len(reviewable),
                     "reviewed": sum(1 for i in reviewable if i["outcome"])})
    decided = [i for d in days for i in d["claims"] if i.get("answer_key")]
    return {"active": live.active(), "start": live.START or None, "days_total": live.DAYS, "per_day": live.PER_DAY,
            "batches_done": len(batches), "batches_due": live.due_batches(),
            "next_batch_at": live.next_batch_at().isoformat() if live.active() and len(batches) < live.DAYS else None,
            "arrives": "Daily at 12:00 Toronto time",
            "awaiting_review": sum(d["to_review"] - d["reviewed"] for d in days),
            "decided": len(decided), "decided_matching_answer_key": sum(1 for i in decided if i["answer_key"]["outcome_matches"]),
            "note": ("Ten new synthetic claims arrive each day. Flagged claims, plus one unflagged claim from the random "
                     "audit sample, wait for an investigation outcome. Outcomes feed the 2 a.m. nightly run. The answer "
                     "key for a claim appears only after its outcome is recorded."),
            "last_reset_rebuild": (rep or {}).get("at"), "last_reset_detail": rep, "days": days}


# ------------------------------------------------------------------ rule packs
@app.get("/rule-packs")
def list_packs():
    return rows(select(rule_packs.c.version, rule_packs.c.parent_version, rule_packs.c.approved_by,
                       rule_packs.c.note, rule_packs.c.hash, rule_packs.c.is_live, rule_packs.c.published_day,
                       rule_packs.c.created_at).order_by(rule_packs.c.version))


@app.get("/rule-packs/live")
def live_pack():
    return one(select(rule_packs).where(rule_packs.c.is_live == True))  # noqa: E712


@app.get("/rule-packs/{version}")
def get_pack(version: int):
    p = one(select(rule_packs).where(rule_packs.c.version == version))
    if not p:
        raise HTTPException(404)
    return p


class Rollback(BaseModel):
    actor: str = Field(min_length=2, max_length=80)
    reason: str = Field(min_length=3, max_length=500)


@app.post("/rule-packs/{version}/rollback")
def rollback(version: int, r: Rollback, x_vigil_key: Optional[str] = Header(None),
             x_vigil_passcode: Optional[str] = Header(None)):
    role = require_key(x_vigil_key, demo_ok=True, passcode=x_vigil_passcode)
    try:
        return agent.rollback(version, _who(role, r.actor), r.reason, log=role == "owner")
    except KeyError:
        raise HTTPException(404)


# ------------------------------------------------------------------ explanation checks (JevEval)
_expl_state = {"status": "idle", "error": None}


@app.get("/evals/explanations")
def explanation_checks():
    """Latest JevEval grading of explanations, with the questions, bars and the why."""
    from .explain_eval import config
    last = one(select(kv.c.value).where(kv.c.key == "explanation_eval"))
    return {"config": config(), "latest": last["value"] if last else None, "job": _expl_state}


@app.post("/evals/explanations")
def run_explanation_checks(n_claims: int = Query(30, ge=5, le=200), x_vigil_key: Optional[str] = Header(None)):
    require_key(x_vigil_key)          # admin only: each run uses TypeSafe credits
    from .explain_eval import configured
    if not configured():
        raise HTTPException(409, "TYPESAFE_API_KEY is not set on the service")
    if _expl_state["status"] == "running":
        raise HTTPException(409, "a check is already running")

    threading.Thread(target=_run_explanation_job, args=(n_claims, "admin"), daemon=True).start()
    return {"started": True}


def _run_explanation_job(n_claims: int, actor: str):
    from .explain_eval import run_from_db
    from .agent import store_explanation_eval
    try:
        _expl_state.update(status="running", error=None)
        with eng.begin() as conn:
            res = run_from_db(conn, n_claims)
            store_explanation_eval(conn, res, actor=actor)
        _expl_state.update(status="done")
    except Exception as e:
        _expl_state.update(status="failed", error=repr(e)[:500])
        print("explanation check failed", repr(e))


# ------------------------------------------------------------------ metrics
@app.get("/metrics/business")
def metrics_business():
    from .insights import business
    with eng.begin() as conn:
        return business(conn)


@app.get("/metrics/agent")
def metrics_agent():
    from .insights import agent_health
    with eng.begin() as conn:
        return agent_health(conn)


# ------------------------------------------------------------------ oversight
@app.get("/audit")
def audit(limit: int = Query(100, le=1000), action: Optional[str] = None):
    q = select(audit_receipts).order_by(desc(audit_receipts.c.receipt_id)).limit(limit)
    if action:
        q = q.where(audit_receipts.c.action == action)
    return rows(q)


@app.get("/drift")
def drift():
    return rows(select(drift_alerts).order_by(drift_alerts.c.day))


@app.get("/traces")
def list_traces(kind: Optional[str] = None, limit: int = Query(50, le=500)):
    q = select(traces.c.trace_id, traces.c.kind, traces.c.status, traces.c.started_at, traces.c.ended_at)
    if kind:
        q = q.where(traces.c.kind == kind)
    return rows(q.order_by(desc(traces.c.started_at)).limit(limit))


@app.get("/traces/{trace_id}")
def get_trace(trace_id: str):
    t = one(select(traces).where(traces.c.trace_id == trace_id))
    if not t:
        raise HTTPException(404)
    return t


@app.get("/memory")
def memory_index():
    with eng.begin() as conn:
        m = read_only(conn)
        return {"index": m.index(), "files": m.list()}


@app.get("/memory/{path:path}")
def memory_file(path: str):
    with eng.begin() as conn:
        c = read_only(conn).read(path)
    if c is None:
        raise HTTPException(404)
    return {"path": path, "content": c}


@app.get("/golden")
def golden():
    with eng.begin() as conn:
        rs = conn.execute(select(golden_labels.c.split, golden_labels.c.is_fraud, golden_labels.c.is_decoy,
                                 func.count()).group_by(golden_labels.c.split, golden_labels.c.is_fraud,
                                                        golden_labels.c.is_decoy)).all()
    return [{"split": r[0], "is_fraud": r[1], "is_decoy": r[2], "claims": r[3]} for r in rs]


# ------------------------------------------------------------------ replay
def _start_replay():
    def job():
        try:
            _replay_state.update(status="running", error=None)
            agent.import_replay(progress=lambda d: _replay_state.update(day=d["day"]))
            _replay_state.update(status="done")
        except Exception as e:
            _replay_state.update(status="failed", error=repr(e))
    threading.Thread(target=job, daemon=True).start()


@app.post("/replay")
def replay(x_vigil_key: Optional[str] = Header(None)):
    require_key(x_vigil_key)
    if _replay_state["status"] == "running":
        raise HTTPException(409, "replay already running")
    _start_replay()
    return {"started": True}


@app.get("/replay/status")
def replay_status():
    return _replay_state
