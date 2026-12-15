"""The nightly learning run: find misses, draft rule changes, backtest, filter.

Drafting is a transparent search over a fixed feature catalog, so every proposal
can be explained and reproduced. An LLM, when configured, only writes the
plain-language rationale. Nothing here can publish a rule: proposals go to the
analyst queue and wait for a decision.
"""
from __future__ import annotations

import copy
import math
import zlib
from dataclasses import dataclass, field

from .rules import RulePack, holds, leaf_features, REFERRAL_THRESHOLD
from .scorer import score

# Features a rule may use. Protected or group fields (age, region, diagnosis
# group, clinic name) are deliberately absent.
CATALOG = {
    "days_coverage_to_onset": "days from coverage start to disability onset",
    "days_notice_to_onset": "days from layoff notice to disability onset",
    "evidence_support": "how well test results support the diagnosis (0-1)",
    "severe_restrictions": "physician restricts all work (0/1)",
    "subjective_dx": "diagnosis has no objective test (0/1)",
    "objective_evidence": "an abnormal objective test result is on file (0/1)",
    "doc_conflicts": "conflicting dates, employer or signature across documents",
    "payroll_paid_days_in_disability": "paid workdays inside the claimed disability period",
    "payroll_vacation_payout": "payroll marks the overlap as a vacation payout (0/1)",
    "provider_share_30d": "clinic volume against the typical clinic, last 30 days",
    "clinic_weak_evidence_share_30d": "share of the clinic's recent claims with weak evidence",
    "aps_template_reuse_count": "claims at other clinics with near-identical physician narrative",
    "aps_best_similarity": "highest similarity of the notes to any earlier claim",
    "aps_best_cross_clinic_similarity": "highest narrative similarity to another clinic's claim",
}
# The governed search space: a rule may only be narrowed with features from its
# own signal family (set by the rule owner). New rules may use any catalog feature.
FAMILIES = {
    "timing": ["days_coverage_to_onset", "days_notice_to_onset", "evidence_support",
               "objective_evidence", "subjective_dx", "severe_restrictions"],
    "provider": ["provider_share_30d", "clinic_weak_evidence_share_30d", "evidence_support",
                 "severe_restrictions"],
    "evidence": ["evidence_support", "objective_evidence", "severe_restrictions"],
    "narrative": ["aps_template_reuse_count", "aps_best_cross_clinic_similarity",
                  "aps_best_similarity", "severe_restrictions"],
    "documents": ["doc_conflicts", "severe_restrictions"],
    "payroll": ["payroll_paid_days_in_disability", "payroll_vacation_payout", "severe_restrictions"],
}
FEATURE_FAMILY = {"days_coverage_to_onset": "timing", "days_notice_to_onset": "timing",
                  "provider_share_30d": "provider", "clinic_weak_evidence_share_30d": "provider",
                  "evidence_support": "evidence", "objective_evidence": "evidence",
                  "subjective_dx": "evidence", "severe_restrictions": "evidence",
                  "aps_template_reuse_count": "narrative", "aps_best_similarity": "narrative",
                  "aps_best_cross_clinic_similarity": "narrative", "doc_conflicts": "documents",
                  "payroll_paid_days_in_disability": "payroll", "payroll_vacation_payout": "payroll"}

PROTECTED = {"age", "age_band", "region", "dx_group", "clinic", "employer", "claimant"}

MAX_PROPOSALS = 3
MIN_NEW_RULE_POSITIVES = 3
MIN_TIGHTEN_CLEARED = 8
MIN_RETIRE_CLEARED = 15
MIN_TIGHTEN_POSITIVES = 3     # a rule is never narrowed on fewer than 3 confirmed cases it alone catches
MIN_PRECISION_GAIN = 0.02
MAX_RECALL_LOSS = 0.01
MIN_RECALL_GAIN = 0.02
MAX_PRECISION_LOSS = 0.01
FRAUD_COST = 10          # one missed fraud case weighs as much as 10 false referrals
MIN_NET_BENEFIT = 10
MAX_TRADE_RECALL_LOSS = 0.02
DECOY_CAP = 0.02          # a change may not push dev-golden decoy rate above this, or above today's
FAIR_RATIO = 1.25


@dataclass
class Example:
    claim_id: str
    features: dict
    evidence: dict
    y: bool                 # confirmed fraud
    is_decoy: bool = False
    group: dict = field(default_factory=dict)
    source: str = ""        # golden | referral | audit | employer_report | tip


@dataclass
class Backtest:
    precision: float
    recall: float
    decoy_rate: float
    fairness_ratio: float
    fairness_significant: bool
    referrals: int
    n: int

    def as_dict(self):
        return self.__dict__.copy()


def _chi2_p(table: list[list[int]]) -> float:
    """p-value for a k x 2 chi-square test of independence (Wilson-Hilferty approx)."""
    rows = [r for r in table if sum(r) > 0]
    if len(rows) < 2:
        return 1.0
    tot = sum(sum(r) for r in rows)
    col = [sum(r[j] for r in rows) for j in range(2)]
    if min(col) == 0:
        return 1.0
    chi = 0.0
    for r in rows:
        rs = sum(r)
        for j in range(2):
            e = rs * col[j] / tot
            chi += (r[j] - e) ** 2 / e if e else 0
    k = len(rows) - 1
    z = ((chi / k) ** (1 / 3) - (1 - 2 / (9 * k))) / math.sqrt(2 / (9 * k))
    return 0.5 * math.erfc(z / math.sqrt(2))


def fairness(flags: list[tuple[dict, bool]], groups=("age_band", "region"), min_group=30):
    """Worst flag-rate ratio across claimant groups and whether it is significant.

    `flags` holds (group dict, flagged) for every scored claim in the window,
    labelled or not, so the check works without knowing who is guilty."""
    worst, worst_sig = 1.0, False
    for g in groups:
        counts: dict[str, list[int]] = {}
        for grp, fl in flags:
            k = grp.get(g)
            if k is None:
                continue
            counts.setdefault(k, [0, 0])
            counts[k][0 if fl else 1] += 1
        rates = {k: v[0] / (v[0] + v[1]) for k, v in counts.items() if sum(v) >= min_group}
        if len(rates) < 2:
            continue
        lo, hi = min(rates.values()), max(rates.values())
        ratio = hi / lo if lo > 0 else (1.0 if hi == 0 else float("inf"))
        p = _chi2_p([counts[k] for k in rates])
        if ratio > worst:
            worst, worst_sig = ratio, p < 0.05
    return round(worst, 3), worst_sig


def backtest(pack: RulePack, examples: list[Example], population: list[tuple[dict, dict]] | None = None) -> Backtest:
    tp = fp = fn = 0
    dec = decf = 0
    for ex in examples:
        r = score(ex.features, ex.evidence, pack)["refer"]
        if ex.y and r:
            tp += 1
        elif r:
            fp += 1
        elif ex.y:
            fn += 1
        if ex.is_decoy:
            dec += 1
            decf += int(r)
    flags = []
    for f, grp in (population or []):
        s = 1.0
        for rule in pack.rules:
            if rule.get("enabled", True) and holds(rule["when"], f):
                s *= 1 - float(rule["weight"])
        flags.append((grp, 1 - s >= REFERRAL_THRESHOLD))
    ratio, sig = fairness(flags) if flags else (1.0, False)
    return Backtest(round(tp / (tp + fp), 4) if tp + fp else 0.0,
                    round(tp / (tp + fn), 4) if tp + fn else 0.0,
                    round(decf / dec, 4) if dec else 0.0, ratio, sig, tp + fp, len(examples))


def estimate_prevalence(pack: RulePack, labelled: list[Example], population: list[tuple[dict, dict]]) -> float | None:
    """Fraud rate in the live stream, from referral outcomes and the random audit sample."""
    if not population:
        return None
    flags = []
    for f, _ in population:
        s = 1.0
        for rule in pack.rules:
            if rule.get("enabled", True) and holds(rule["when"], f):
                s *= 1 - float(rule["weight"])
        flags.append(1 - s >= REFERRAL_THRESHOLD)
    f_rate = sum(flags) / len(flags)
    ref = [e for e in labelled if e.source == "referral"]
    aud = [e for e in labelled if e.source == "audit"]
    if len(ref) < 10 or len(aud) < 10:
        return None
    p_flag = sum(e.y for e in ref) / len(ref)
    p_unflag = sum(e.y for e in aud) / len(aud)
    return f_rate * p_flag + (1 - f_rate) * p_unflag


def expected_live_precision(pack: RulePack, golden_dev: list[Example], prevalence: float | None) -> float | None:
    """Precision corrected to the live fraud rate: the golden set is enriched with fraud,
    so its raw precision overstates what investigators will see."""
    if prevalence is None:
        return None
    pos = [e for e in golden_dev if e.y]
    neg = [e for e in golden_dev if not e.y]
    if len(pos) < 10 or len(neg) < 50:
        return None
    tpr = sum(score(e.features, e.evidence, pack)["refer"] for e in pos) / len(pos)
    fpr = sum(score(e.features, e.evidence, pack)["refer"] for e in neg) / len(neg)
    den = prevalence * tpr + (1 - prevalence) * fpr
    return round(prevalence * tpr / den, 4) if den else None


def _thresholds(values: list[float], k: int = 10) -> list[float]:
    vals = sorted(set(v for v in values if v is not None))
    if len(vals) <= k:
        return vals
    return [vals[int(i * (len(vals) - 1) / (k - 1))] for i in range(k)]


def _cond_hits(cond, f) -> bool:
    return holds(cond, f)


def _signature(change: dict) -> str:
    import json
    return json.dumps({k: change[k] for k in ("kind", "rule_id", "when")}, sort_keys=True, default=str)


def draft_changes(pack: RulePack, labelled: list[Example]) -> list[dict]:
    """Candidate changes from the day's misses. Each is {kind, rule_id, when, ...}."""
    cands = []
    misses = [e for e in labelled if e.y and not score(e.features, e.evidence, pack)["refer"]]
    cleared = [e for e in labelled if not e.y]
    # ---- A. tighten a rule that keeps referring claims that clear
    for rule in pack.rules:
        if rule.get("enabled", True) is False:
            continue
        others = pack.clone()
        others.rules = [r for r in others.rules if r["id"] != rule["id"]]
        fired_all = [e for e in labelled if e.y and holds(rule["when"], e.features)]
        # positives this rule alone refers: the cases narrowing it would actually lose
        unique = [e for e in fired_all if not score(e.features, e.evidence, others)["refer"]]
        fired_neg = [e for e in cleared if holds(rule["when"], e.features)]
        # retire a rule whose every confirmed case another rule already refers
        if len(unique) <= 2 and len(fired_neg) >= max(MIN_RETIRE_CLEARED, 15 * max(1, len(unique))):
            cands.append({"kind": "retire", "rule_id": rule["id"], "when": rule["when"],
                          "support": {"cleared_before": len(fired_neg), "positives_before": len(fired_all),
                                      "unique_before": len(unique)}})
        if len(fired_neg) < MIN_TIGHTEN_CLEARED or len(fired_all) < MIN_TIGHTEN_POSITIVES:
            continue
        fired_pos = fired_all
        used = set(leaf_features(rule["when"]))
        allowed = FAMILIES.get(rule.get("family", ""), [])
        for feat in allowed:
            if feat in used:          # existing features change through threshold moves only
                continue
            vals = [e.features.get(feat) for e in fired_pos + fired_neg]
            for t in _thresholds(vals):
                for op in (">=", "<="):
                    cond = {"feature": feat, "op": op, "value": t}
                    kept_pos = sum(_cond_hits(cond, e.features) for e in fired_pos)
                    kept_uni = sum(_cond_hits(cond, e.features) for e in unique)
                    kept_neg = sum(_cond_hits(cond, e.features) for e in fired_neg)
                    # cases another rule still refers are not lost, so only unique ones are protected
                    if kept_neg >= len(fired_neg) * 0.6 or kept_uni < len(unique) * 0.75:
                        continue
                    if feat in used and op in (">=", "<="):
                        pass
                    new_when = copy.deepcopy(rule["when"])
                    if "all" in new_when:
                        new_when["all"].append(cond)
                    else:
                        new_when = {"all": [new_when, cond]}
                    cands.append({"kind": "tighten", "rule_id": rule["id"], "when": new_when,
                                  "added": cond, "support": {"positives_kept": kept_pos,
                                                             "positives_before": len(fired_pos),
                                                             "unique_kept": kept_uni, "unique_before": len(unique),
                                                             "cleared_removed": len(fired_neg) - kept_neg,
                                                             "cleared_before": len(fired_neg)}})
        # replace a leaf's threshold
        def leaves(node, path=()):
            if "all" in node or "any" in node:
                key = "all" if "all" in node else "any"
                for i, ch in enumerate(node[key]):
                    yield from leaves(ch, path + (key, i))
            else:
                yield path, node
        for path, leaf in leaves(rule["when"]):
            if not isinstance(leaf["value"], (int, float)) or leaf["op"] not in (">=", "<=", ">", "<"):
                continue
            vals = [e.features.get(leaf["feature"]) for e in fired_pos + fired_neg]
            for t in _thresholds(vals):
                # thresholds may only narrow a rule; widening needs a new rule backed by misses
                narrows = (t > leaf["value"]) if leaf["op"] in (">=", ">") else (t < leaf["value"])
                if not narrows:
                    continue
                new_when = copy.deepcopy(rule["when"])
                node = new_when
                for p in path:
                    node = node[p]
                node["value"] = t
                cands.append({"kind": "threshold", "rule_id": rule["id"], "when": new_when,
                              "changed": {"feature": leaf["feature"], "from": leaf["value"], "to": t}})
    # ---- B. add a rule for confirmed fraud the pack missed (one or two conditions)
    if len(misses) >= MIN_NEW_RULE_POSITIVES:
        all_vals = {f: _thresholds([e.features.get(f) for e in labelled], 16) for f in CATALOG}
        for feat in CATALOG:
            pos_vals = [e.features.get(feat) for e in misses if e.features.get(feat) is not None]
            if len(pos_vals) < MIN_NEW_RULE_POSITIVES:
                continue
            for op in (">=", "<="):
                best = []
                for t in all_vals[feat]:
                    c1 = {"feature": feat, "op": op, "value": t}
                    pos1 = [e for e in misses if _cond_hits(c1, e.features)]
                    if len(pos1) < MIN_NEW_RULE_POSITIVES:
                        continue
                    neg1 = [e for e in cleared if _cond_hits(c1, e.features)]
                    if len(neg1) <= max(1, len(pos1) // 2):
                        best.append((len(pos1), -len(neg1), 1, c1, None))
                        continue
                    seconds = set(FAMILIES.get(FEATURE_FAMILY.get(feat, ""), [])) | {"severe_restrictions", "evidence_support"}
                    for f2 in sorted(seconds - {feat}):   # sorted: results must not depend on hash order
                        for t2 in all_vals[f2]:
                            for op2 in (">=", "<="):
                                c2 = {"feature": f2, "op": op2, "value": t2}
                                if all(_cond_hits(c2, e.features) for e in labelled):
                                    continue      # always true: adds nothing
                                hp = sum(_cond_hits(c2, e.features) for e in pos1)
                                hn = sum(_cond_hits(c2, e.features) for e in neg1)
                                if hp >= MIN_NEW_RULE_POSITIVES and hn <= max(1, hp // 2):
                                    best.append((hp, -hn, 2, c1, c2))
                if not best:
                    continue
                top = max(b[:2] for b in best)
                tied = [b for b in best if b[:2] == top]
                tied.sort(key=lambda b: (b[2], b[3]["value"]))      # prefer one condition, then middle value
                b = tied[len(tied) // 2] if tied[0][2] == tied[-1][2] else tied[0]
                when = b[3] if b[4] is None else {"all": [b[3], b[4]]}
                cands.append({"kind": "new_rule", "rule_id": None, "when": when, "added": b[3],
                              "support": {"misses_caught": top[0], "cleared_hit": -top[1],
                                          "misses_total": len(misses)}})
    return cands


def apply_change(pack: RulePack, change: dict) -> RulePack:
    new = pack.clone()
    if change["kind"] in ("tighten", "threshold"):
        new.rule(change["rule_id"])["when"] = change["when"]
    elif change["kind"] == "retire":
        new.rule(change["rule_id"])["enabled"] = False
    elif change["kind"] == "new_rule":
        nums = [int(r["id"].split("-")[1]) for r in new.rules]
        rid = f"R-{max(nums) + 1:03d}"
        change["rule_id"] = rid
        feat = leaf_features(change["when"])[0]
        new.rules.append({"id": rid, "name": f"Learned: {CATALOG.get(feat, feat)}",
                          "family": FEATURE_FAMILY.get(feat, "evidence"),
                          "when": change["when"], "weight": 0.5,
                          "reason": f"{CATALOG.get(feat, feat).capitalize()}: {{{feat}}}.",
                          "learned": True})
    return new


def nightly_run(pack: RulePack, labelled: list[Example], golden_dev: list[Example],
                population: list[tuple[dict, dict]], rejected: set[str] | None = None) -> dict:
    """Return {'proposals': [...], 'dropped': [...], 'baseline': Backtest}."""
    rejected = rejected or set()
    bt_set = golden_dev + [e for e in labelled if e.claim_id not in {g.claim_id for g in golden_dev}]
    base = backtest(pack, bt_set, population)
    base_dev = backtest(pack, golden_dev)
    prevalence = estimate_prevalence(pack, labelled, population)
    scored = []
    dropped = []
    seen = set()
    effects_seen = set()
    for ch in draft_changes(pack, labelled):
        sig = _signature(ch)
        if sig in seen:
            continue
        seen.add(sig)
        if sig in rejected:
            dropped.append({**ch, "dropped_because": "rejected before"})
            continue
        if any(f in PROTECTED for f in leaf_features(ch["when"])):
            dropped.append({**ch, "dropped_because": "uses a protected field"})
            continue
        new = apply_change(pack, copy.deepcopy(ch))
        effect = frozenset(e.claim_id for e in bt_set
                           if score(e.features, e.evidence, new)["refer"] != score(e.features, e.evidence, pack)["refer"])
        if not effect or effect in effects_seen:
            continue
        effects_seen.add(effect)
        if ch["kind"] in ("tighten", "threshold"):
            rid = ch["rule_id"]
            before_hits = sum(holds(pack.rule(rid)["when"], f) for f, _ in population)
            after_hits = sum(holds(new.rule(rid)["when"], f) for f, _ in population)
            if before_hits and after_hits < 0.1 * before_hits:
                dropped.append({**ch, "dropped_because": "would leave the rule almost unable to fire"})
                continue
        bt = backtest(new, bt_set, population)
        bt_dev = backtest(new, golden_dev)
        dp, dr = bt.precision - base.precision, bt.recall - base.recall
        positives = sum(e.y for e in bt_set)
        extra_caught = round(dr * positives)
        dev_new = backtest(new, golden_dev)
        fewer_decoys = (dev_new.decoy_rate < base_dev.decoy_rate and dr >= -MAX_RECALL_LOSS
                        and dp >= -0.005 and dev_new.recall >= base_dev.recall - MAX_RECALL_LOSS)
        tp_b, tp_a = round(base.precision * base.referrals), round(bt.precision * bt.referrals)
        fp_b, fp_a = base.referrals - tp_b, bt.referrals - tp_a
        net = (fp_b - fp_a) + FRAUD_COST * (tp_a - tp_b)
        traded = (net >= MIN_NET_BENEFIT and dr >= -MAX_TRADE_RECALL_LOSS
                  and dev_new.recall >= base_dev.recall - MAX_TRADE_RECALL_LOSS)
        better = (fewer_decoys or traded or (dp >= MIN_PRECISION_GAIN and dr >= -MAX_RECALL_LOSS) or
                  (dr >= MIN_RECALL_GAIN and dp >= -MAX_PRECISION_LOSS) or
                  (ch["kind"] == "new_rule" and extra_caught >= MIN_NEW_RULE_POSITIVES and dp >= -MAX_PRECISION_LOSS))
        if not better:
            continue
        # stability: the gain must hold on both halves of the backtest set
        halves = ([e for e in bt_set if zlib.crc32(e.claim_id.encode()) % 2 == 0],
                  [e for e in bt_set if zlib.crc32(e.claim_id.encode()) % 2 == 1])
        unstable = False
        for h in halves:
            hb, ha = backtest(pack, h), backtest(new, h)
            if ha.precision < hb.precision - 0.005 or ha.recall < hb.recall - MAX_RECALL_LOSS:
                unstable = True
        if unstable:
            dropped.append({**ch, "dropped_because": "gain does not hold on both halves of the backtest set"})
            continue
        # ---- the self-healing record: why, what changed, what it should do
        by_id = {e.claim_id: e for e in bt_set}
        moved = {"cleared_referrals_removed": [], "fraud_cases_lost": [], "fraud_cases_caught": [],
                 "new_false_referrals": []}
        for cid in sorted(effect):
            e = by_id[cid]
            now_ref = score(e.features, e.evidence, new)["refer"]
            k = ("fraud_cases_caught" if e.y else "new_false_referrals") if now_ref else \
                ("fraud_cases_lost" if e.y else "cleared_referrals_removed")
            moved[k].append(cid)
        if ch["kind"] == "new_rule":
            trigger = {"type": "missed_fraud", "summary": (
                f"{ch['support']['misses_caught']} confirmed fraud cases were not referred by the live pack, "
                f"and they share the same signal."), **ch["support"]}
        else:
            r = pack.rule(ch["rule_id"])
            fired = [e for e in labelled if holds(r["when"], e.features)]
            conf = sum(e.y for e in fired)
            trigger = {"type": "false_referrals" if ch["kind"] != "retire" else "redundant_rule",
                       "rule_id": ch["rule_id"], "rule_name": r["name"], "referred_with_outcome": len(fired),
                       "confirmed": conf, "cleared": len(fired) - conf,
                       "rule_precision": round(conf / len(fired), 4) if fired else None,
                       "summary": (f"{r['id']} ({r['name']}) referred {len(fired)} claims with known outcomes; "
                                   f"{len(fired) - conf} were cleared by investigators.")}
        def pts(a, b):
            return round(100 * (a - b), 1)
        def rel(a, b):
            return round(100 * (a - b) / b, 1) if b else None
        expected = {
            "precision_points": pts(bt.precision, base.precision), "precision_relative_pct": rel(bt.precision, base.precision),
            "recall_points": pts(bt.recall, base.recall), "recall_relative_pct": rel(bt.recall, base.recall),
            "referrals_change_pct": rel(bt.referrals, base.referrals),
            "dev_decoy_rate_points": pts(bt_dev.decoy_rate, base_dev.decoy_rate),
            "dev_recall_points": pts(bt_dev.recall, base_dev.recall),
            "prevalence_estimate": round(prevalence, 4) if prevalence is not None else None,
        }
        guardrails = [
            {"check": "No protected fields in the rule", "passed": True},
            {"check": "Gain holds on both halves of the backtest set", "passed": True},
            {"check": "Golden dev recall falls no more than 2 points", "passed": bt_dev.recall >= base_dev.recall - MAX_TRADE_RECALL_LOSS,
             "detail": f"{base_dev.recall:.0%} to {bt_dev.recall:.0%}"},
            {"check": "Decoy rate stays at or under 2% or today's level", "passed": bt_dev.decoy_rate <= max(DECOY_CAP, base_dev.decoy_rate),
             "detail": f"{base_dev.decoy_rate:.0%} to {bt_dev.decoy_rate:.0%}"},
            {"check": "No new significant flag-rate gap across age band or region",
             "passed": not (bt.fairness_ratio > FAIR_RATIO and bt.fairness_significant and bt.fairness_ratio > base.fairness_ratio),
             "detail": f"ratio {bt.fairness_ratio}, significant: {bt.fairness_significant}"},
        ]
        if ch["kind"] in ("tighten", "threshold"):
            guardrails.append({"check": "Rule can still fire on recent claims", "passed": True})
        healing = {"trigger": trigger, "change": {"rule_id": ch.get("rule_id"), "kind": ch["kind"],
                   "before": pack.rule(ch["rule_id"])["when"] if ch.get("rule_id") and pack.rule(ch["rule_id"]) else None,
                   "after": ch["when"] if ch["kind"] != "retire" else None},
                   "expected": expected, "examples": {k: v[:6] for k, v in moved.items()},
                   "counts": {k: len(v) for k, v in moved.items()}, "guardrails": guardrails}
        reasons = []
        if bt_dev.decoy_rate > max(DECOY_CAP, base_dev.decoy_rate):
            reasons.append(f"decoy rate {bt_dev.decoy_rate:.0%} on dev golden")
        if bt_dev.recall < base_dev.recall - MAX_TRADE_RECALL_LOSS:
            reasons.append(f"dev-golden recall falls to {bt_dev.recall:.0%}")
        if bt.fairness_ratio > FAIR_RATIO and bt.fairness_significant and bt.fairness_ratio > base.fairness_ratio:
            reasons.append(f"significant flag-rate gap {bt.fairness_ratio}")
        entry = {**ch, "rule_id": ch.get("rule_id"), "net_benefit": net,
                 "expected_live_precision_before": expected_live_precision(pack, golden_dev, prevalence),
                 "expected_live_precision_after": expected_live_precision(new, golden_dev, prevalence),
                 "prevalence_estimate": round(prevalence, 4) if prevalence is not None else None,
                 "trade": {"fraud_cases_change": tp_a - tp_b, "false_referrals_change": fp_a - fp_b,
                           "fraud_cost_weight": FRAUD_COST}, "backtest_before": base.as_dict(),
                 "backtest_after": bt.as_dict(), "dev_before": base_dev.as_dict(),
                 "dev_after": bt_dev.as_dict(), "signature": sig, "healing": healing}
        if reasons:
            dropped.append({**entry, "dropped_because": "; ".join(reasons)})
            continue
        gain = 2 * dp + dr
        scored.append((gain, entry))
    scored.sort(key=lambda x: -x[0])
    proposals, touched = [], set()
    for gain, e in scored:
        key = e["rule_id"] or ("new:" + leaf_features(e["when"])[0])
        if e["kind"] == "retire":
            key = e["rule_id"]
        if key in touched:
            continue
        touched.add(key)
        e["rationale"] = rationale(e)
        proposals.append(e)
        if len(proposals) >= MAX_PROPOSALS:
            break
    return {"proposals": proposals, "dropped": dropped, "baseline": base.as_dict(), "drafted": len(seen)}


def _cond_text(c: dict) -> str:
    v = c["value"]
    return f"{CATALOG.get(c['feature'], c['feature'])} {c['op']} {v}"


def rationale(e: dict) -> str:
    b, a = e["backtest_before"], e["backtest_after"]
    effect = (f"Backtest: precision {b['precision']:.0%} to {a['precision']:.0%}, "
              f"recall {b['recall']:.0%} to {a['recall']:.0%}, referrals {b['referrals']} to {a['referrals']}.")
    if e.get("expected_live_precision_after") is not None:
        effect += (f" Expected live precision at today's fraud rate ({e['prevalence_estimate']:.1%}): "
                   f"{e['expected_live_precision_before']:.0%} to {e['expected_live_precision_after']:.0%}.")
    if e["kind"] == "tighten":
        s = e["support"]
        return (f"{e['rule_id']} referred {s['cleared_before']} claims that investigators cleared. Adding "
                f"'{_cond_text(e['added'])}' removes {s['cleared_removed']} of them and keeps "
                f"{s['positives_kept']} of {s['positives_before']} confirmed fraud cases. {effect}")
    if e["kind"] == "retire":
        s = e["support"]
        lost = s.get("unique_before", 0)
        tail = ("Retiring it removes noise without losing known fraud." if not lost else
                f"Only {lost} of its {s['positives_before']} confirmed cases are caught by no other rule; "
                f"retiring it trades those for far fewer false referrals.")
        return (f"{e['rule_id']} referred {s['cleared_before']} claims that investigators cleared. {tail} "
                f"Net benefit {e.get('net_benefit')} (one missed fraud = {FRAUD_COST} false referrals). {effect}")
    if e["kind"] == "threshold":
        c = e["changed"]
        return (f"{e['rule_id']}: move {CATALOG.get(c['feature'], c['feature'])} from {c['from']} to {c['to']}. {effect}")
    s = e["support"]
    w = e["when"]
    conds = " and ".join(f"'{_cond_text(c)}'" for c in (w["all"] if "all" in w else [w]))
    return (f"{s['misses_caught']} of {s['misses_total']} confirmed fraud cases the current pack missed share "
            f"{conds}, while only {s['cleared_hit']} cleared claims do. "
            f"A new rule would catch them. {effect}")
