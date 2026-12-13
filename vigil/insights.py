"""Business and agent metrics, computed from stored data only. Nothing here is
estimated or invented: every number traces to rows in the database."""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict

from sqlalchemy import select

from .db import (claims, documents, scores, outcomes, proposals, rule_packs, golden_labels, events,
                 traces, drift_alerts, audit_receipts, memory_files, kv)
from .rules import RulePack
from .scorer import score


def _q(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    return v[min(len(v) - 1, int(round(p * (len(v) - 1))))]


def _cm(tp, fp, fn, tn):
    prec = tp / (tp + fp) if tp + fp else None
    rec = tp / (tp + fn) if tp + fn else None
    f1 = 2 * prec * rec / (prec + rec) if prec and rec else None
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": round(prec, 4) if prec is not None else None,
            "recall": round(rec, 4) if rec is not None else None,
            "f1": round(f1, 4) if f1 is not None else None,
            "false_positive_rate": round(fp / (fp + tn), 4) if fp + tn else None,
            "specificity": round(tn / (fp + tn), 4) if fp + tn else None}


def business(conn) -> dict:
    cl = conn.execute(select(claims.c.claim_id, claims.c.day, claims.c.product)).all()
    docs = conn.execute(select(documents.c.doc_type, documents.c.claim_id)).all()
    latest = {}
    for r in conn.execute(select(scores.c.claim_id, scores.c.refer, scores.c.day, scores.c.features,
                                 scores.c.pack_version).order_by(scores.c.score_id)):
        latest[r.claim_id] = r
    oc = {r.claim_id: r for r in conn.execute(select(outcomes))}
    gl = {r.claim_id: r for r in conn.execute(select(golden_labels))}
    packs = conn.execute(select(rule_packs).order_by(rule_packs.c.version)).all()

    # ---- volumes
    by_type = Counter(d.doc_type for d in docs)
    claims_by_day = Counter(c.day for c in cl)
    docs_per_claim = Counter(d.claim_id for d in docs)
    volumes = {
        "claims": len(cl), "documents": len(docs),
        "documents_by_type": dict(by_type.most_common()),
        "documents_per_claim_avg": round(statistics.mean(docs_per_claim.values()), 2) if docs_per_claim else 0,
        "claims_by_product": dict(Counter(c.product for c in cl)),
        "referrals": sum(1 for r in latest.values() if r.refer),
        "referral_rate": round(sum(1 for r in latest.values() if r.refer) / len(latest), 4) if latest else None,
        "outcomes": len(oc),
        "outcomes_by_source": dict(Counter(o.source for o in oc.values())),
        "outcomes_by_result": dict(Counter(o.outcome for o in oc.values())),
    }

    # ---- confusion matrix on known outcomes (what investigators have closed)
    tp = fp = fn = tn = 0
    for cid, o in oc.items():
        s = latest.get(cid)
        if not s:
            continue
        y = o.outcome == "confirmed"
        if s.refer and y:
            tp += 1
        elif s.refer:
            fp += 1
        elif y:
            fn += 1
        else:
            tn += 1
    live_cm = _cm(tp, fp, fn, tn)
    live_cm["note"] = ("Known outcomes only: referrals are all investigated, unreferred claims only when "
                       "audited, tipped or reported, so this matrix under-counts true negatives.")

    # ---- confusion matrix per rule pack version on the sealed holdout
    sealed = [cid for cid, g in gl.items() if g.split == "sealed" and cid in latest]
    trend = []
    for p in packs:
        pack = RulePack(p.version, p.rules, p.parent_version, p.approved_by, p.note or "")
        a = b = c = d = 0
        dec = decf = 0
        for cid in sealed:
            r = score(latest[cid].features, {}, pack)["refer"]
            y = bool(gl[cid].is_fraud)
            if r and y:
                a += 1
            elif r:
                b += 1
            elif y:
                c += 1
            else:
                d += 1
            if gl[cid].is_decoy:
                dec += 1
                decf += int(r)
        m = _cm(a, b, c, d)
        m.update(version=p.version, published_day=p.published_day, approved_by=p.approved_by,
                 decoy_rate=round(decf / dec, 4) if dec else None, is_live=bool(p.is_live))
        trend.append(m)

    # ---- realised precision by week (closed referrals only)
    weekly = defaultdict(lambda: {"referrals": 0, "closed": 0, "confirmed": 0, "claims": 0})
    for cid, s in latest.items():
        if s.day is None:
            continue
        w = s.day // 7
        weekly[w]["claims"] += 1
        if s.refer:
            weekly[w]["referrals"] += 1
            if cid in oc:
                weekly[w]["closed"] += 1
                weekly[w]["confirmed"] += oc[cid].outcome == "confirmed"
    weeks = []
    for w in sorted(weekly):
        x = weekly[w]
        weeks.append({"week": w + 1, "days": f"{w * 7}-{w * 7 + 6}", **x,
                      "realised_precision": round(x["confirmed"] / x["closed"], 4) if x["closed"] else None})

    # ---- time to decision
    inv = defaultdict(list)
    for cid, o in oc.items():
        s = latest.get(cid)
        if s and s.day is not None and o.closed_day is not None:
            inv[o.source].append(o.closed_day - s.day)
    all_inv = [x for v in inv.values() for x in v]
    props = conn.execute(select(proposals)).all()
    dec_days = [p.decided_day - p.proposed_day for p in props if p.decided_day is not None and p.proposed_day is not None]
    dec_hours = [(p.decided_at - p.created_at).total_seconds() / 3600 for p in props
                 if p.decided_at is not None and p.created_at is not None and p.decided_by and not str(p.decided_by).startswith("simulated")]
    time_to_decision = {
        "score_to_referral": "same run (claims are scored as they arrive)",
        "investigation_days": {"median": _q(all_inv, 0.5), "p90": _q(all_inv, 0.9),
                               "by_source": {k: {"median": _q(v, 0.5), "p90": _q(v, 0.9), "n": len(v)} for k, v in inv.items()}},
        "proposal_to_decision_days": {"median": _q(dec_days, 0.5), "max": max(dec_days) if dec_days else None, "n": len(dec_days)},
        "human_decision_hours": {"median": round(_q(dec_hours, 0.5), 2) if dec_hours else None, "n": len(dec_hours)},
    }

    # ---- feedback loop
    per_day = defaultdict(Counter)
    for o in oc.values():
        if o.closed_day is not None:
            per_day[o.closed_day][o.source] += 1
    cum, feedback = 0, []
    for d in sorted(per_day):
        cum += sum(per_day[d].values())
        feedback.append({"day": d, **per_day[d], "cumulative": cum})
    loop = {
        "outcomes_per_day": feedback,
        "proposals": len(props),
        "proposals_by_status": dict(Counter(p.status for p in props)),
        "approval_rate": round(sum(p.status == "approved" for p in props) /
                               max(1, sum(p.status in ("approved", "rejected") for p in props)), 4),
        "rule_pack_versions": len(packs),
    }

    # ---- realised effect of each approved change: 14 days before vs after (closed referrals)
    effects = []
    for p in props:
        if p.status != "approved" or p.decided_day is None:
            continue
        def window(lo, hi):
            ids = [cid for cid, s in latest.items() if s.day is not None and lo <= s.day < hi and s.refer and cid in oc]
            return (round(sum(oc[c].outcome == "confirmed" for c in ids) / len(ids), 4) if ids else None, len(ids))
        before, nb = window(p.decided_day - 14, p.decided_day)
        after, na = window(p.decided_day, p.decided_day + 14)
        h = p.healing or {}
        effects.append({"proposal_id": p.proposal_id, "kind": p.kind, "rule_id": p.rule_id,
                        "decided_day": p.decided_day, "published_version": p.published_version,
                        "expected_precision_points": (h.get("expected") or {}).get("precision_points"),
                        "realised_precision_before_14d": before, "realised_precision_after_14d": after,
                        "closed_referrals_before": nb, "closed_referrals_after": na,
                        "realised_points": round(100 * (after - before), 1) if before is not None and after is not None else None})
    return {"volumes": volumes, "claims_by_day": [{"day": d, "claims": n} for d, n in sorted(claims_by_day.items())],
            "confusion_live": live_cm, "trend_by_version": trend, "weekly": weeks,
            "time_to_decision": time_to_decision, "feedback_loop": loop, "change_effects": effects}


def agent_health(conn) -> dict:
    ev = conn.execute(select(events)).all()
    lat = [(e.processed_at - e.created_at).total_seconds() * 1000 for e in ev if e.processed_at and e.created_at]
    tr = conn.execute(select(traces)).all()
    by_kind = defaultdict(list)
    failures = Counter()
    for t in tr:
        if t.ended_at and t.started_at:
            by_kind[t.kind].append((t.ended_at - t.started_at).total_seconds() * 1000)
        if t.status not in ("ok", "running"):
            failures[t.kind] += 1
    ops = conn.execute(select(kv.c.value).where(kv.c.key == "replay_ops")).scalar() or {}
    sm = ops.get("scoring_ms", [])
    nights = ops.get("nightly", [])
    dropped = Counter()
    for n in nights:
        dropped.update(n.get("dropped", {}))
    llm = conn.execute(select(kv.c.value).where(kv.c.key == "llm_stats")).scalar() or {}
    receipts = Counter(r.action for r in conn.execute(select(audit_receipts.c.action)))
    mem = conn.execute(select(memory_files.c.path, memory_files.c.version)).all()
    return {
        "inbox": {"events": len(ev), "by_status": dict(Counter(e.status for e in ev)),
                  "by_type": dict(Counter(e.type for e in ev)),
                  "processing_latency_ms": {"p50": _q(lat, 0.5), "p95": _q(lat, 0.95)},
                  "failed": sum(e.status == "failed" for e in ev)},
        "live_runs": {k: {"runs": len(v), "p50_ms": round(_q(v, 0.5), 1), "p95_ms": round(_q(v, 0.95), 1),
                          "failures": failures.get(k, 0)} for k, v in by_kind.items()},
        "replay_runs": {
            "scoring": {"claims_scored": len(sm), "p50_ms": _q(sm, 0.5), "p95_ms": _q(sm, 0.95)},
            "nightly": {"runs": len(nights), "p50_ms": _q([n["ms"] for n in nights], 0.5),
                        "p95_ms": _q([n["ms"] for n in nights], 0.95),
                        "candidates_drafted": sum(n.get("drafted", 0) for n in nights),
                        "proposals": sum(n.get("proposals", 0) for n in nights),
                        "dropped_by_reason": dict(dropped.most_common()),
                        "per_night": nights},
        },
        "drift_alerts": conn.execute(select(drift_alerts)).all().__len__(),
        "security_flags": receipts.get("security_flag", 0),
        "audit_receipts_by_action": dict(receipts),
        "memory": [{"path": m.path, "version": m.version} for m in mem],
        "llm": llm or {"calls": 0, "note": "Explanations use templates until ANTHROPIC_API_KEY is set."},
    }
