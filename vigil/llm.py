"""Optional plain-language explanations with Claude.

Claude never scores, never reads a whole claim file and never touches rules. It
gets only the fired rules and the quoted evidence spans, and every quotation in
its answer is checked against those spans; anything that fails the check falls
back to the template text. Without ANTHROPIC_API_KEY the template is used.
"""
from __future__ import annotations

import os
import re

MODEL = os.environ.get("VIGIL_LLM_MODEL", "claude-haiku-4-5")

# Serving policy, from the paired explanation checks (docs/evals): Claude writes rule-change
# explanations, where it beat the template on every case; claim explanations use the template,
# which stayed better grounded. VIGIL_CLAUDE_CLAIMS=1 turns Claude back on for claims.
def claude_for_claims() -> bool:
    return os.environ.get("VIGIL_CLAUDE_CLAIMS") == "1"


def template_explanation(result: dict) -> str:
    if not result["fired"]:
        return "No rule fired; the claim was not referred."
    parts = [f"{f['name']}: {f['reason']}" for f in result["fired"]]
    return ("Referred for review. " if result["refer"] else "Below the referral threshold. ") + " ".join(parts)


_EDGE = " \t,.;:!?'’‘"


def _bad_quotes(text: str, spans: list[str]) -> list[str]:
    """Quotes that are not word for word in the allowed text. Punctuation at a quote's
    edges (the comma that ends up inside the marks) is ignored; the words must match exactly."""
    bad = []
    for q in re.findall(r"“([^”]+)”|\"([^\"]+)\"", text):
        q = (q[0] or q[1]).strip(_EDGE)
        if q and not any(q in s for s in spans):
            bad.append(q)
    return bad


def _plain(text: str) -> str:
    """Drop markdown headings and bold markers; the console shows plain sentences."""
    lines = [l for l in text.splitlines() if not l.lstrip().startswith("#")]
    return re.sub(r"\*\*([^*]+)\*\*", r"\1", " ".join(l.strip() for l in lines if l.strip())).strip()


def _quotes_ok(text: str, spans: list[str]) -> bool:
    return not _bad_quotes(text, spans)


def explain(result: dict, use_claude: bool | None = None) -> dict:
    """Claim explanation. The template is served unless use_claude (or VIGIL_CLAUDE_CLAIMS=1);
    the weekly check still drafts with Claude as a challenger to keep the comparison current."""
    base = template_explanation(result)
    if use_claude is None:
        use_claude = claude_for_claims()
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not use_claude or not key or not result["fired"]:
        return {"text": base, "source": "template", "template_text": base}
    spans = [sp["quote"] for f in result["fired"] for sp in f["evidence"]]
    reasons = [f["reason"] for f in result["fired"]]
    facts = "\n".join(f"- Rule {f['rule_id']} ({f['name']}): {f['reason']}" for f in result["fired"])
    quotes = "\n".join(f"- {q}" for q in spans[:12])
    prompt = (
        "You write two plain sentences for a disability claims adjudicator explaining why a claim was "
        "flagged. Every statement must come from the facts or quoted lines below: add no medical, "
        "clinical or fraud knowledge of your own, and no detail that is not written there. If you quote, "
        "copy the words exactly inside double quotes. Do not speculate about guilt; say what needs "
        "checking. Plain text only, no headings or formatting.\n\n"
        f"Score: {result['score']} (referral threshold 0.5)\nFacts:\n{facts}\nQuoted lines:\n{quotes}")
    try:
        import anthropic
        msg = anthropic.Anthropic(api_key=key).messages.create(
            model=MODEL, max_tokens=200, messages=[{"role": "user", "content": prompt}])
        text = _plain("".join(b.text for b in msg.content if getattr(b, "type", "") == "text"))
        bad = _bad_quotes(text, spans + reasons) if text else []
        if text and not bad:
            return {"text": text, "source": f"claude:{MODEL}", "template_text": base}
        return {"text": base, "source": "template (model output failed the quote check)", "template_text": base,
                "rejected_text": text, "rejected_quotes": bad[:5]}
    except Exception as e:
        return {"text": base, "source": f"template (model unavailable: {type(e).__name__})", "template_text": base}


# ---------------------------------------------------------------- self-healing explanations

def _plain_cond(node) -> str:
    if node is None:
        return "(none)"
    if "all" in node:
        return " AND ".join(_plain_cond(n) for n in node["all"])
    if "any" in node:
        return "(" + " OR ".join(_plain_cond(n) for n in node["any"]) + ")"
    return f"{node['feature']} {node['op']} {node['value']}"


def template_healing(p: dict) -> str:
    h = p.get("healing") or {}
    t, c, e = h.get("trigger", {}), h.get("change", {}), h.get("expected", {})
    why = t.get("summary", "")
    if c.get("kind") == "retire":
        what = f"Retire {c.get('rule_id')}."
    elif c.get("kind") == "new_rule":
        what = f"Add a rule: {_plain_cond(c.get('after'))}."
    else:
        what = f"Change {c.get('rule_id')} from [{_plain_cond(c.get('before'))}] to [{_plain_cond(c.get('after'))}]."
    eff = (f"Expected effect on the backtest: precision {e.get('precision_points', 0):+} points "
           f"({e.get('precision_relative_pct')}% relative), recall {e.get('recall_points', 0):+} points, "
           f"referrals {e.get('referrals_change_pct')}%.")
    return f"Why: {why} What changes: {what} {eff}"


def _numbers(s: str) -> set[str]:
    return {n.lstrip("+-").rstrip(".").rstrip("0").rstrip(".") or "0" for n in re.findall(r"[-+]?\d+(?:\.\d+)?", s)}


def _pct(x, digits=None):
    if x is None:
        return "not available"
    v = 100 * float(x)
    if digits is None:
        digits = 1 if abs(v) < 10 and v != round(v) else 0
    return f"{v:.{digits}f}%"


def proposal_record(p: dict) -> str:
    """The proposal as plain text with every rate already a percentage, so the
    writer (Claude) and the grader (Jev) compare like with like."""
    h = p.get("healing") or {}
    t, c, e, n = h.get("trigger", {}), h.get("change", {}), h.get("expected", {}), h.get("counts", {})
    b, a = p.get("backtest_before") or {}, p.get("backtest_after") or {}
    db, da = p.get("dev_before") or {}, p.get("dev_after") or {}
    lines = [
        f"Proposal {p.get('proposal_id', '')}: {c.get('kind', p.get('kind'))} on rule {c.get('rule_id') or 'new rule'}.",
        f"What went wrong: {t.get('summary', '')}",
    ]
    if t.get("rule_precision") is not None:
        lines.append(f"Share of this rule's referrals confirmed as fraud: {_pct(t['rule_precision'])}.")
    if c.get("kind") == "retire":
        lines.append("Change: retire the rule.")
    else:
        lines.append(f"Rule before: {_plain_cond(c.get('before'))}.")
        lines.append(f"Rule after: {_plain_cond(c.get('after'))}.")
    lines += [
        f"Backtest precision: {_pct(b.get('precision'))} before, {_pct(a.get('precision'))} after "
        f"({e.get('precision_points', 0):+} points, {e.get('precision_relative_pct')}% relative).",
        f"Backtest recall: {_pct(b.get('recall'))} before, {_pct(a.get('recall'))} after ({e.get('recall_points', 0):+} points).",
        f"Referrals in the backtest: {b.get('referrals')} before, {a.get('referrals')} after ({e.get('referrals_change_pct')}%).",
        f"Golden dev set: recall {_pct(db.get('recall'))} before, {_pct(da.get('recall'))} after; "
        f"decoys flagged {_pct(db.get('decoy_rate'))} before, {_pct(da.get('decoy_rate'))} after.",
    ]
    if p.get("expected_live_before") is not None or p.get("expected_live_precision_before") is not None:
        elb = p.get("expected_live_before", p.get("expected_live_precision_before"))
        ela = p.get("expected_live_after", p.get("expected_live_precision_after"))
        prev = p.get("prevalence_estimate", e.get("prevalence_estimate"))
        lines.append(f"Expected live precision: {_pct(elb)} before, {_pct(ela)} after"
                     + (f", at an estimated fraud rate of {_pct(prev)}." if prev is not None else "."))
    lines.append(f"Claims affected: {n.get('cleared_referrals_removed', 0)} cleared referrals removed, "
                 f"{n.get('fraud_cases_lost', 0)} fraud cases lost, {n.get('fraud_cases_caught', 0)} fraud cases newly caught, "
                 f"{n.get('new_false_referrals', 0)} new false referrals.")
    if p.get("net_benefit") is not None:
        lines.append(f"Net benefit: {p['net_benefit']:g} (one missed fraud case counts as 10 false referrals).")
    failed = [g["check"] for g in h.get("guardrails", []) if not g.get("passed")]
    lines.append("Guardrails: all passed." if not failed else "Guardrails failed: " + "; ".join(failed) + ".")
    return "\n".join(lines)


def explain_proposal(p: dict) -> dict:
    """Plain-language account of a self-healing change. Every number in Claude's
    answer must appear in the proposal record, or the template is used."""
    base = template_healing(p)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return {"text": base, "source": "template", "template_text": base}
    record = proposal_record(p)
    prompt = ("Explain this proposed fraud-rule change to a fraud analyst and a model-risk reviewer in at most "
              "five short sentences: what went wrong, what the change is, what it is expected to improve and by "
              "how much, and what it could cost. Copy every number exactly as it is written in the record, "
              "percent signs included; do not convert, round or derive new numbers. Do not invent facts. "
              "Record:\n" + record)
    try:
        import anthropic
        msg = anthropic.Anthropic(api_key=key).messages.create(
            model=MODEL, max_tokens=350, messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
        allowed = _numbers(record) | _numbers(base)
        bad = [n for n in _numbers(text) if n not in allowed]
        if text and not bad:
            return {"text": text, "source": f"claude:{MODEL}", "template_text": base}
        return {"text": base, "source": "template (model output used numbers not in the record)", "template_text": base,
                "rejected_text": text, "rejected_numbers": bad[:5]}
    except Exception as e:
        return {"text": base, "source": f"template (model unavailable: {type(e).__name__})", "template_text": base}
