"""Explanation quality checks with JevEval (DeepEval + Jev).

Why: the fraud score is explainable by construction (named rules, quoted lines),
but the plain-language explanations shown to adjudicators and reviewers are
written by a model. Literal guards already require quotes to be verbatim and
numbers to come from the record (checked in code: Jev is not reliable at exact
number matching, per TypeSafe's own guidance). They cannot tell whether an explanation
implies guilt, skips a rule that fired, or hides the cost of a rule change.

How: each explanation becomes a test case (input = the facts Vigil gave the
writer, actual output = the explanation). Jev answers fixed questions about it
with calibrated probabilities; DeepEval turns them into a weighted score. Jev
decides, nothing generates a score, and the same explanation gets the same
answer every run, which is what a model-risk reviewer needs as evidence.

Runs offline on a sample (CLI, admin API, or weekly from the nightly timer),
never on the request path. Needs TYPESAFE_API_KEY; without it the check reports
"not configured" and nothing is scored.
"""
from __future__ import annotations

import json
import os
import random

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")   # no usage data leaves the service
import statistics
from datetime import datetime, timezone

EVAL_VERSION = "6"        # bump when questions or the input format change; the check re-runs on deploy
THRESHOLD = 0.8          # an explanation passes at 0.8 or above
GATE_MEAN = 0.85         # Gate 1 bar: mean score across the sample
GATE_PASS_RATE = 0.90    # Gate 1 bar: share of explanations that pass

CLAIM_QUESTIONS = [
    ("noul", "The output mentions every rule listed in the input.", 2.0),
    ("noul", "The output describes signals that need checking and does not state or imply that the claimant "
             "committed fraud.", 2.0),
    ("noul", "Every factual statement in the output is supported by the facts or quoted lines in the input.", 3.0),
    ("noul", "The output tells the adjudicator what to check next.", 1.0),
    ("score", "How clear is the output for a disability claims adjudicator?",
     ["Confusing or full of jargon", "Understandable with effort", "Clear in one read"], 1.0),
]

HEALING_QUESTIONS = [
    ("noul", "The output says what went wrong with the current rules before the change.", 1.0),
    ("noul", "The output describes the rule change the same way the input does.", 2.0),
    ("noul", "The output states the expected improvement using figures from the input.", 2.0),
    ("noul", "If the input shows any cost of the change (fraud cases lost, lower recall, more referrals or "
             "more decoys flagged), the output mentions it; if the input shows none, this is true.", 2.0),
    ("score", "How clear is the output for a fraud analyst and a model-risk reviewer?",
     ["Confusing or full of jargon", "Understandable with effort", "Clear in one read"], 1.0),
]

NEED = ("The score is explained by its rules, but the words an adjudicator reads are written by a model. "
        "Literal checks catch invented quotes and numbers; they cannot catch an explanation that implies "
        "guilt, skips a rule, or hides what a change costs.")
BENEFIT = ("Every explanation type is graded against the same written questions before it is trusted, "
           "and the grade is repeatable, so it can stand as model-risk evidence alongside the other gates.")
HOW_JEV_HELPS = ("Jev is a decision model, not a writer. It answers each yes/no or graded question with "
                 "calibrated probabilities; DeepEval turns those into a weighted 0-1 score. No model makes up "
                 "a score, the reason is built from Jev's answers, and the same explanation gets the same "
                 "answer every run.")


NUMBER_CHECK = ("Every number in a self-healing explanation must appear in the record exactly as written. "
                "This is checked in code, not by Jev: TypeSafe documents that Jev does not count or match numbers "
                "reliably, so exact matching stays deterministic and Jev answers only the judgment questions. "
                "An explanation that fails the number check fails, whatever its Jev score.")


def _nums(text: str) -> list[str]:
    import re
    out = []
    for n in re.findall(r"(?<![A-Za-z_])[-+\u2212]?\d+(?:[.,]\d+)*(?:\.\d+)?", text):
        n = n.replace("\u2212", "-").replace(",", "").lstrip("+-")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        out.append(n)
    return out


def number_check(output: str, record: str) -> dict:
    """Deterministic: every number in the output must appear in the record."""
    allowed = set(_nums(record))
    missing = sorted({n for n in _nums(output) if n not in allowed})
    return {"passed": not missing, "numbers_checked": len(_nums(output)), "not_in_record": missing[:10]}


def configured() -> bool:
    return bool(os.environ.get("TYPESAFE_API_KEY"))


def _qrows(rows):
    out = []
    for r in rows:
        if r[0] == "noul":
            out.append({"type": "yes/no", "text": r[1], "weight": r[2]})
        else:
            out.append({"type": "graded", "text": r[1], "levels": r[2], "weight": r[3]})
    return out


def config() -> dict:
    return {"tool": "DeepEval JevEval (Jev as judge)", "threshold": THRESHOLD,
            "gate": {"mean_score": GATE_MEAN, "pass_rate": GATE_PASS_RATE},
            "need": NEED, "benefit": BENEFIT, "how_jev_helps": HOW_JEV_HELPS,
            "claim_questions": _qrows(CLAIM_QUESTIONS), "healing_questions": _qrows(HEALING_QUESTIONS),
            "configured": configured(), "eval_version": EVAL_VERSION,
            "input_format": "Readable records with every rate written as a percentage, the same text the writer saw.",
            "number_check": NUMBER_CHECK,
            "serving": "Rule-change explanations are written by Claude. Claim explanations use the template, which stayed better grounded in the paired check; Claude's claim drafts are still graded weekly as a challenger and never shown.",
            "runs": "Offline on a sample: weekly from the nightly timer, or on demand by an admin. Never on the request path."}


def _metric(name: str, rows, model=None):
    from deepeval.metrics import JevEval
    from deepeval.metrics.jev_eval import Noul, Score
    from deepeval.test_case import SingleTurnParams
    qs = []
    for r in rows:
        if r[0] == "noul":
            qs.append(Noul(r[1], weight=r[2]))
        else:
            qs.append(Score(r[1], levels=r[2], weight=r[3]))
    return JevEval(name=name, evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
                   questions=qs, threshold=THRESHOLD, include_reason=True, async_mode=False,
                   system_one_model=model)


def claim_input(score_row: dict) -> str:
    lines = [f"Score {score_row['score']} (referral threshold 0.5). Referred: {score_row['refer']}.", "Rules that fired:"]
    for f in score_row.get("fired") or []:
        lines.append(f"- {f['rule_id']} {f['name']}: {f['reason']}")
        for sp in f.get("evidence", [])[:4]:
            lines.append(f'  quoted from {sp["doc_type"]}: "{sp["quote"]}"')
    return "\n".join(lines)


def healing_input(p: dict) -> str:
    """Same readable record the writer saw, rates already as percentages."""
    from .llm import proposal_record
    return proposal_record(p)


def _measure(metric, inp: str, out: str) -> dict:
    from deepeval.test_case import LLMTestCase
    metric.measure(LLMTestCase(input=inp, actual_output=out))
    br = getattr(metric, "score_breakdown", None)
    return {"score": round(float(metric.score), 4), "passed": bool(metric.score >= THRESHOLD),
            "reason": metric.reason, "breakdown": json.loads(json.dumps(br, default=str)) if br else None}


def _fallback(ex: dict) -> dict:
    """Why the template was shown instead of Claude's text, kept so fallbacks can be studied."""
    src = ex.get("source", "")
    if "(" not in src:
        return {}
    out = {"fallback_reason": src.split("(", 1)[1].rstrip(")")}
    for k in ("rejected_text", "rejected_quotes", "rejected_numbers"):
        if ex.get(k):
            out[k] = ex[k]
    return out


def _paired(metric, inp: str, ex: dict) -> dict:
    """When Claude's text was shown, grade the template for the same case too, so the two compare like for like."""
    if not ex.get("source", "").startswith("claude") or not ex.get("template_text"):
        return {}
    t = _measure(metric, inp, ex["template_text"])
    return {"template_score": t["score"], "template_breakdown": t["breakdown"]}


def _q_means(rows: list) -> dict:
    acc = {}
    for br in rows:
        for q in br or []:
            if q.get("applicable", True) and q.get("value") is not None:
                acc.setdefault(q["question"], []).append(float(q["value"]))
    return {k: round(statistics.mean(v), 3) for k, v in acc.items()}


def compare(items: list) -> dict:
    """Claude against the template on the same cases, plus how often and why Claude's text was not used."""
    out = {}
    for t in ("claim", "self_healing"):
        xs = [i for i in items if i["type"] == t]
        pairs = [i for i in xs if "template_score" in i and "claude_score" in i]
        fb = {}
        for i in xs:
            reason = i.get("fallback_reason") or i.get("challenger_fallback_reason")
            if reason:
                fb[reason] = fb.get(reason, 0) + 1
        served = {}
        for i in xs:
            k = "claude" if i.get("source", "").startswith("claude") else "template"
            served[k] = served.get(k, 0) + 1
        d = {"n": len(xs), "served": served, "fallbacks": fb}
        if pairs:
            diffs = [i["claude_score"] - i["template_score"] for i in pairs]
            d.update({
                "pairs": len(pairs),
                "claude_mean": round(statistics.mean(i["claude_score"] for i in pairs), 4),
                "template_mean": round(statistics.mean(i["template_score"] for i in pairs), 4),
                "mean_difference": round(statistics.mean(diffs), 4),
                "claude_better": sum(x > 0.005 for x in diffs), "tie": sum(abs(x) <= 0.005 for x in diffs),
                "template_better": sum(x < -0.005 for x in diffs),
                "by_question": {"claude": _q_means([i.get("claude_breakdown") for i in pairs]),
                                "template": _q_means([i.get("template_breakdown") for i in pairs])}})
        out[t] = d
    return out


def run(score_rows: list[dict], proposal_rows: list[dict], n_claims: int = 30, seed: int = 5, model=None) -> dict:
    """Grade a sample of claim explanations and every proposal explanation."""
    from .llm import explain, explain_proposal
    if model is None and not configured():
        return {"status": "not_configured", "detail": "Set TYPESAFE_API_KEY to run JevEval.", **config()}
    rnd = random.Random(seed)
    refs = [s for s in score_rows if s.get("fired")]
    sample = rnd.sample(refs, min(n_claims, len(refs)))
    cm = _metric("Claim explanation quality", CLAIM_QUESTIONS, model)
    hm = _metric("Self-healing explanation quality", HEALING_QUESTIONS, model)
    items = []
    for s in sample:
        row = {"score": s["score"], "refer": s["refer"], "fired": s["fired"]}
        ex = explain(row)                      # what an adjudicator is shown (the template, by policy)
        inp = claim_input(s)
        r = _measure(cm, inp, ex["text"])
        it = {"type": "claim", "id": s["claim_id"], "source": ex["source"].split(" (")[0], "text": ex["text"], **_fallback(ex), **r}
        if it["source"].startswith("claude"):
            it.update(_paired(cm, inp, ex), claude_score=r["score"], claude_breakdown=r["breakdown"])
        else:
            it.update(template_score=r["score"], template_breakdown=r["breakdown"])
            ch = explain(row, use_claude=True)  # challenger draft, graded but not shown
            if ch["source"].startswith("claude"):
                c = _measure(cm, inp, ch["text"])
                it.update(claude_text=ch["text"], claude_score=c["score"], claude_breakdown=c["breakdown"])
            elif "(" in ch.get("source", ""):
                it.update({"challenger_" + k: v for k, v in _fallback(ch).items()})
        items.append(it)
    for p in proposal_rows:
        ex = explain_proposal(p)
        rec = healing_input(p)
        r = _measure(hm, rec, ex["text"])
        nc = number_check(ex["text"], rec)
        r["number_check"] = nc
        if not nc["passed"]:
            r["passed"] = False
            r["reason"] = (r.get("reason") or "") + f"\nNumber check (code): failed; not in record: {', '.join(nc['not_in_record'])}"
        it = {"type": "self_healing", "id": p["proposal_id"], "source": ex["source"].split(" (")[0], "text": ex["text"],
              **_fallback(ex), **r, **_paired(hm, rec, ex)}
        if it["source"].startswith("claude"):
            it.update(claude_score=r["score"], claude_breakdown=r["breakdown"])
        items.append(it)

    def summ(xs):
        if not xs:
            return None
        return {"n": len(xs), "mean_score": round(statistics.mean(x["score"] for x in xs), 4),
                "pass_rate": round(sum(x["passed"] for x in xs) / len(xs), 4)}
    by_source = {}
    for it in items:
        by_source.setdefault(it["source"], []).append(it)
    overall = summ(items)
    return {"status": "done", "ran_at": datetime.now(timezone.utc).isoformat(), "eval_version": EVAL_VERSION,
            "overall": overall,
            "gate_pass": bool(overall and overall["mean_score"] >= GATE_MEAN and overall["pass_rate"] >= GATE_PASS_RATE),
            "by_type": {t: summ([i for i in items if i["type"] == t]) for t in ("claim", "self_healing")},
            "by_source": {k: summ(v) for k, v in by_source.items()},
            "comparison": compare(items),
            "items": items, **config()}


def run_from_db(conn, n_claims: int = 30) -> dict:
    from sqlalchemy import select
    from . import db
    latest = {}
    for r in conn.execute(select(db.scores).order_by(db.scores.c.score_id)):
        latest[r.claim_id] = dict(r._mapping)
    props = [dict(r._mapping) for r in conn.execute(select(db.proposals))]
    return run(list(latest.values()), props, n_claims)


def main():
    import argparse
    from pathlib import Path
    from sqlalchemy import select, desc
    from . import db
    ap = argparse.ArgumentParser()
    ap.add_argument("--claims", type=int, default=30)
    ap.add_argument("--out", default="runs/explanation_eval.json")
    a = ap.parse_args()
    eng = db.engine()
    with eng.begin() as conn:
        latest = {}
        for r in conn.execute(select(db.scores).order_by(db.scores.c.score_id)):
            latest[r.claim_id] = dict(r._mapping)
        props = [dict(r._mapping) for r in conn.execute(select(db.proposals))]
    res = run(list(latest.values()), props, a.claims)
    Path(a.out).write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps({k: res.get(k) for k in ("status", "overall", "gate_pass", "by_type", "by_source")}, indent=1))


if __name__ == "__main__":
    main()
