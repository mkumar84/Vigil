"""Precision, recall, decoy rate and fairness for a rule pack on labelled claims."""
from __future__ import annotations

from collections import defaultdict

from .scorer import score
from .rules import RulePack

FAIR_GROUPS = ("age_band", "region")      # claimant characteristics the guardrail covers
MONITOR_GROUPS = ("dx_group",)            # reported, not a pass/fail guardrail (see PRD)
MIN_GROUP = 30


def _ratio(rates: dict[str, float]) -> float | None:
    vals = [v for v in rates.values()]
    if len(vals) < 2:
        return None
    lo, hi = min(vals), max(vals)
    if hi == 0:
        return 1.0
    if lo == 0:
        return float("inf")
    return round(hi / lo, 3)


def evaluate(pack: RulePack, ids: list[str], features: dict, labels: dict, claims: dict) -> dict:
    tp = fp = fn = tn = 0
    decoy_flag = decoys = 0
    by_pat = defaultdict(lambda: [0, 0])
    grp_flag = {g: defaultdict(lambda: [0, 0]) for g in FAIR_GROUPS + MONITOR_GROUPS}
    grp_fp = {g: defaultdict(lambda: [0, 0]) for g in FAIR_GROUPS + MONITOR_GROUPS}
    rule_hits = defaultdict(lambda: {"tp": 0, "fp": 0, "decoy": 0})
    for cid in ids:
        f, ev = features[cid]
        res = score(f, ev, pack)
        lab = labels[cid]
        y, yhat = lab["is_fraud"], res["refer"]
        if y and yhat:
            tp += 1
        elif yhat:
            fp += 1
        elif y:
            fn += 1
        else:
            tn += 1
        if lab.get("is_decoy"):
            decoys += 1
            decoy_flag += int(yhat)
        if y:
            by_pat[lab["pattern"]][1] += 1
            by_pat[lab["pattern"]][0] += int(yhat)
        for fr in res["fired"]:
            k = "tp" if y else "fp"
            rule_hits[fr["rule_id"]][k] += 1
            if lab.get("is_decoy"):
                rule_hits[fr["rule_id"]]["decoy"] += 1
        c = claims[cid]
        for g in grp_flag:
            grp_flag[g][c[g]][1] += 1
            grp_flag[g][c[g]][0] += int(yhat)
            if not y:
                grp_fp[g][c[g]][1] += 1
                grp_fp[g][c[g]][0] += int(yhat)
    fair = {}
    for g in grp_flag:
        fr = {k: v[0] / v[1] for k, v in grp_flag[g].items() if v[1] >= MIN_GROUP}
        fpr = {k: v[0] / v[1] for k, v in grp_fp[g].items() if v[1] >= MIN_GROUP}
        fair[g] = {"flag_rate_ratio": _ratio(fr), "fpr_ratio": _ratio(fpr),
                   "flag_rate": {k: round(v, 3) for k, v in fr.items()},
                   "false_positive_rate": {k: round(v, 3) for k, v in fpr.items()}}
    worst = max((fair[g]["fpr_ratio"] or 0) for g in FAIR_GROUPS)
    return {
        "n": len(ids), "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "referrals": tp + fp,
        "precision": round(tp / (tp + fp), 4) if tp + fp else 0.0,
        "recall": round(tp / (tp + fn), 4) if tp + fn else 0.0,
        "decoy_rate": round(decoy_flag / decoys, 4) if decoys else 0.0,
        "decoys_flagged": decoy_flag, "decoys": decoys,
        "fairness_ratio": worst,
        "fairness": fair,
        "recall_by_pattern": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_pat.items())},
        "rule_hits": dict(rule_hits),
    }
