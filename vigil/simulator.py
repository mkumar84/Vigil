"""90-day replay: claims arrive daily, outcomes come back late, the nightly loop
proposes, an analyst decides, and the rule pack evolves.

In replay mode a *simulated* analyst decides, using a written policy, and every
decision is labelled `simulated-analyst`. In live mode the API waits for a
person instead.

Usage: python -m vigil.simulator --data data --out runs/replay.json
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import time
from collections import Counter
from collections import defaultdict
from pathlib import Path

from .features import build_all
from .learning import Example, nightly_run, apply_change, backtest, leaf_features
from .rules import RulePack
from .scorer import score
from .metrics import evaluate

AUDIT_RATE = 0.05          # random audit of unflagged claims, fights feedback-loop bias
EMPLOYER_REPORT_RATE = 0.55
TIP_RATE = 0.10
LOOP_START_DAY = 7
DAILY_ALERT_CAP = 25
WINDOW = 90


def analyst_policy(p: dict) -> tuple[bool, str]:
    """The simulated analyst's written decision policy (replay mode only)."""
    b, a = p["backtest_before"], p["backtest_after"]
    db, da = p["dev_before"], p["dev_after"]
    sup = p.get("support", {})
    n = sup.get("cleared_before", 0) + sup.get("positives_before", 0) + sup.get("misses_caught", 0)
    if p["kind"] == "retire" and p["support"].get("cleared_before", 0) < 15:
        return False, "Not enough history to retire a rule."
    if p["kind"] != "threshold" and n < 5:
        return False, "Too few examples to trust this change."
    if da["recall"] < db["recall"] - 0.02:
        return False, "Loses fraud on the golden set."
    if p.get("net_benefit", 0) <= 0 and not (a["precision"] > b["precision"] or a["recall"] > b["recall"]):
        return False, "No clear gain."
    if p["kind"] == "threshold" and abs(a["referrals"] - b["referrals"]) > 0.5 * max(b["referrals"], 1):
        return False, "Threshold move changes referral volume too sharply; wants a narrower change."
    return True, "Backtest gain holds on the golden set and guardrails pass."


def load(data: Path):
    L = lambda p: [json.loads(l) for l in open(p)]
    claims = L(data / "claims.jsonl")
    docs = L(data / "documents.jsonl")
    truth = {t["claim_id"]: t for t in L(data / "truth.jsonl")}
    gold = L(data / "golden_labels.jsonl")
    return claims, docs, truth, gold


def _key(p):
    return p["rule_id"] if p["kind"] != "new_rule" else "new:" + "+".join(sorted(leaf_features(p["when"])))


def run(data: Path, pack_path: Path, seed: int = 11, live_log=None, human_from_day: int | None = None) -> dict:
    """human_from_day: proposals made on or after this day are left pending for a person."""
    rnd = random.Random(seed)
    claims, docs, truth, gold = load(data)
    meta = json.loads((data / "meta.json").read_text()) if (data / "meta.json").exists() else {}
    noise = float(meta.get("outcome_noise", 0.0))
    nrnd = random.Random(seed + 99)          # separate stream: outcome noise does not shift anything else

    def recorded(y: bool) -> bool:
        """An investigator records the wrong outcome with probability `noise` (v2: 5%)."""
        return (not y) if noise and nrnd.random() < noise else y
    F = build_all(claims, docs)
    C = {c["claim_id"]: c for c in claims}
    sealed = {g["claim_id"] for g in gold if g["split"] == "sealed"}
    dev_ids = [g["claim_id"] for g in gold if g["split"] == "dev"]
    by_day = defaultdict(list)
    for c in claims:
        by_day[c["day"]].append(c["claim_id"])

    def ex(cid, y, source):
        f, ev = F[cid]
        t = truth[cid]
        return Example(cid, f, ev, y, t["is_decoy"], {"age_band": C[cid]["age_band"], "region": C[cid]["region"]}, source)

    pack = RulePack.load(pack_path)
    packs = [pack.to_dict() | {"published_day": 0, "hash": pack.hash}]
    pending_outcomes = []                    # (due_day, cid, confirmed, source)
    labelled: dict[str, tuple[int, Example]] = {}
    scored_log: dict[str, dict] = {}
    proposals_log, receipts, drift_alerts, daily = [], [], [], []
    awaiting: list[dict] = []
    rejected: set[str] = set()
    rule_hits = defaultdict(lambda: defaultdict(int))
    pid = 0
    nightly_notes = []
    delivered = []
    held: list[dict] = []
    scoring_ms: list[float] = []
    nightly_ops: list[dict] = []

    for day in range(90):
        # ---- morning: analyst decides last night's proposals
        for p in list(awaiting):
            if human_from_day is not None and p["proposed_day"] >= human_from_day:
                held.append(p)
                continue
            ok, why = analyst_policy(p)
            p.update(status="approved" if ok else "rejected", decided_by="simulated-analyst",
                     decided_day=day, decision_reason=why)
            if ok:
                if p["rule_id"] and p["kind"] != "new_rule" and pack.rule(p["rule_id"]) is None:
                    p.update(status="superseded")
                    continue
                newp = apply_change(pack, dict(p))
                newp.version = pack.version + 1
                newp.parent_version = pack.version
                newp.approved_by = "simulated-analyst"
                newp.note = f"{p['id']}: {p['rationale'][:140]}"
                if p["kind"] == "new_rule":
                    p["rule_id"] = newp.rules[-1]["id"]
                receipts.append({"day": day, "action": "publish_rule_pack", "actor": "simulated-analyst",
                                 "proposal": p["id"], "before": pack.version, "after": newp.version})
                pack = newp
                packs.append(pack.to_dict() | {"published_day": day, "hash": pack.hash})
            else:
                rejected.add(p["signature"])
            receipts.append({"day": day, "action": f"proposal_{p['status']}", "actor": "simulated-analyst",
                             "proposal": p["id"], "reason": why})
        awaiting = []

        # ---- outcomes that arrive today
        still = []
        for due, cid, y, src in pending_outcomes:
            if due <= day:
                delivered.append({"claim_id": cid, "outcome": "confirmed" if y else "cleared",
                                  "source": src, "closed_day": day})
                if cid not in sealed:
                    labelled[cid] = (day, ex(cid, y, src))
            else:
                still.append((due, cid, y, src))
        pending_outcomes = still

        # ---- score today's claims
        refs = 0
        for cid in by_day[day]:
            f, ev = F[cid]
            t0 = time.perf_counter()
            res = score(f, ev, pack)
            scoring_ms.append(round((time.perf_counter() - t0) * 1000, 3))
            scored_log[cid] = {"day": day, "score": res["score"], "refer": res["refer"],
                               "pack": pack.version, "rules": [x["rule_id"] for x in res["fired"]]}
            for x in res["fired"]:
                rule_hits[x["rule_id"]][day] += 1
            t = truth[cid]
            if res["refer"]:
                refs += 1
                pending_outcomes.append((day + rnd.randint(5, 20), cid, recorded(t["is_fraud"]), "referral"))
            elif rnd.random() < AUDIT_RATE:
                pending_outcomes.append((day + rnd.randint(7, 15), cid, recorded(t["is_fraud"]), "audit"))
            elif t["is_fraud"] and t["pattern"] == "activity_contradiction" and rnd.random() < EMPLOYER_REPORT_RATE:
                pending_outcomes.append((day + rnd.randint(1, 5), cid, True, "employer_report"))
            elif t["is_fraud"] and rnd.random() < TIP_RATE:
                pending_outcomes.append((day + rnd.randint(10, 25), cid, True, "tip"))

        # ---- drift: a rule's hit rate far from its 30-day norm
        if day >= 21:
            for rid, hits in rule_hits.items():
                hist = [hits.get(d, 0) for d in range(day - 30, day)]
                hist = [h for h in hist]
                mu, sd = statistics.mean(hist), statistics.pstdev(hist) or 1.0
                if abs(hits.get(day, 0) - mu) > 2 * sd + 1:
                    drift_alerts.append({"day": day, "rule_id": rid, "hits": hits.get(day, 0),
                                         "mean_30d": round(mu, 2)})

        # ---- night: learning run
        props_tonight = []
        if day >= LOOP_START_DAY:
            window = [e for d, e in labelled.values() if d > day - WINDOW]
            dev = [ex(cid, truth[cid]["is_fraud"], "golden") for cid in dev_ids if C[cid]["day"] <= day]
            pop_ids = [cid for cid, s in scored_log.items() if s["day"] > day - 30]
            population = [(F[cid][0], {"age_band": C[cid]["age_band"], "region": C[cid]["region"]}) for cid in pop_ids]
            t0 = time.perf_counter()
            out = nightly_run(pack, window, dev, population, rejected)
            nightly_ops.append({"day": day, "ms": round((time.perf_counter() - t0) * 1000, 1),
                                "labelled": len(window), "drafted": out.get("drafted", 0),
                                "proposals": len(out["proposals"]),
                                "dropped": dict(Counter(d["dropped_because"].split(" (")[0].split(" to ")[0]
                                                        for d in out["dropped"]))})
            held_keys = {_key(h) for h in held}
            out["proposals"] = [p for p in out["proposals"] if _key(p) not in held_keys][: max(0, 3 - len(held))]
            nightly_notes.append({"day": day, "labelled": len(window), "dev": len(dev),
                                  "dropped": [(d.get("kind"), d.get("rule_id"), d["dropped_because"]) for d in out["dropped"]][:8],
                                  "baseline": out["baseline"]})
            for p in out["proposals"]:
                pid += 1
                p.update(id=f"P-{pid:03d}", proposed_day=day, status="pending", pack_version=pack.version)
                proposals_log.append(p)
                props_tonight.append(p)
            awaiting = props_tonight
        realised = [s for s in scored_log.values() if s["day"] == day]
        daily.append({"day": day, "claims": len(by_day[day]), "referrals": refs,
                      "digest": min(refs, DAILY_ALERT_CAP), "pack": pack.version,
                      "labelled": len(labelled), "proposals": len(props_tonight)})
        if live_log:
            live_log(daily[-1])

    # ---- results
    sealed_ids = [g["claim_id"] for g in gold if g["split"] == "sealed"]
    v1 = RulePack.load(pack_path)
    ev_v1 = evaluate(v1, sealed_ids, F, truth, C)
    ev_final = evaluate(pack, sealed_ids, F, truth, C)
    pay_rule_day = None
    for p in proposals_log:
        if p["status"] == "approved" and "payroll_paid_days_in_disability" in leaf_features(p["when"]):
            pay_rule_day = p["decided_day"]
            break
    decided = [p for p in proposals_log if p["status"] in ("approved", "rejected", "superseded")]
    approved = [p for p in proposals_log if p["status"] == "approved"]
    # realised referral precision over the replay, by period
    def period_precision(lo, hi):
        rs = [cid for cid, s in scored_log.items() if lo <= s["day"] < hi and s["refer"]]
        return round(sum(truth[c]["is_fraud"] for c in rs) / len(rs), 4) if rs else None
    all_ids = list(C)
    pop_flags = [({"age_band": C[c]["age_band"], "region": C[c]["region"]}, score(*F[c], pack)["refer"]) for c in all_ids]
    from .learning import fairness
    fr, sig = fairness(pop_flags)
    return {
        "summary": {
            "final_pack_version": pack.version,
            "sealed_v1": {k: ev_v1[k] for k in ("precision", "recall", "decoy_rate", "referrals")},
            "sealed_final": {k: ev_final[k] for k in ("precision", "recall", "decoy_rate", "referrals")},
            "population_fairness_ratio_final": fr, "population_fairness_significant": sig,
            "time_to_rule_days": (pay_rule_day - 60) if pay_rule_day is not None else None,
            "proposals": len(proposals_log), "approved": len(approved),
            "approval_rate": round(len(approved) / len(decided), 3) if decided else None,
            "unapproved_changes": sum(1 for r in receipts if r["action"] == "publish_rule_pack" and not r["actor"]),
            "drift_alerts": len(drift_alerts),
            "realised_precision": {"days 0-29": period_precision(0, 30), "days 30-59": period_precision(30, 60),
                                   "days 60-89": period_precision(60, 90)},
            "recall_by_pattern_final": ev_final["recall_by_pattern"],
        },
        "packs": packs, "proposals": proposals_log, "receipts": receipts,
        "drift_alerts": drift_alerts, "daily": daily, "nightly_notes": nightly_notes,
        "outcomes": list({o["claim_id"]: o for o in delivered}.values()),
        "ops": {"scoring_ms": scoring_ms, "nightly": nightly_ops},
        "sealed_eval_final": ev_final, "sealed_eval_v1": ev_v1,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--pack", default="rulepacks/v1.yaml")
    ap.add_argument("--out", default="runs/replay.json")
    ap.add_argument("--seed", type=int, default=11)
    a = ap.parse_args()
    res = run(Path(a.data), Path(a.pack), a.seed)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps(res["summary"], indent=1))
    for p in res["proposals"]:
        print(p["id"], "day", p["proposed_day"], p["status"], p["kind"], p["rule_id"], "|", p["rationale"][:200])


if __name__ == "__main__":
    main()
