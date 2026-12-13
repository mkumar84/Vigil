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


def template_explanation(result: dict) -> str:
    if not result["fired"]:
        return "No rule fired; the claim was not referred."
    parts = [f"{f['name']}: {f['reason']}" for f in result["fired"]]
    return ("Referred for review. " if result["refer"] else "Below the referral threshold. ") + " ".join(parts)


def _quotes_ok(text: str, spans: list[str]) -> bool:
    for q in re.findall(r"“([^”]+)”|\"([^\"]+)\"", text):
        q = q[0] or q[1]
        if not any(q in s for s in spans):
            return False
    return True


def explain(result: dict) -> dict:
    base = template_explanation(result)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or not result["fired"]:
        return {"text": base, "source": "template"}
    spans = [sp["quote"] for f in result["fired"] for sp in f["evidence"]]
    facts = "\n".join(f"- Rule {f['rule_id']} ({f['name']}): {f['reason']}" for f in result["fired"])
    quotes = "\n".join(f"- {q}" for q in spans[:12])
    prompt = (
        "You write two plain sentences for a disability claims adjudicator explaining why a claim was "
        "flagged. Use only the facts and quoted lines below. If you quote, copy the words exactly inside "
        "double quotes. Do not speculate about guilt; say what needs checking.\n\n"
        f"Score: {result['score']} (referral threshold 0.5)\nFacts:\n{facts}\nQuoted lines:\n{quotes}")
    try:
        import anthropic
        msg = anthropic.Anthropic(api_key=key).messages.create(
            model=MODEL, max_tokens=200, messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
        if text and _quotes_ok(text, spans):
            return {"text": text, "source": f"claude:{MODEL}"}
        return {"text": base, "source": "template (model output failed the quote check)"}
    except Exception as e:
        return {"text": base, "source": f"template (model unavailable: {type(e).__name__})"}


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


def explain_proposal(p: dict) -> dict:
    """Plain-language account of a self-healing change. Every number in Claude's
    answer must appear in the proposal record, or the template is used."""
    base = template_healing(p)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return {"text": base, "source": "template"}
    import json as _json
    record = _json.dumps({"rationale": p.get("rationale"), "healing": p.get("healing"),
                          "backtest_before": p.get("backtest_before"), "backtest_after": p.get("backtest_after"),
                          "expected_live_precision_before": p.get("expected_live_before"),
                          "expected_live_precision_after": p.get("expected_live_after"),
                          "net_benefit": p.get("net_benefit")}, default=str)
    prompt = ("Explain this proposed fraud-rule change to a fraud analyst and a model-risk reviewer in at most "
              "five short sentences: what went wrong, what the change is, what it is expected to improve and by "
              "how much, and what it could cost. Use only numbers that appear in the record, written the same "
              "way. Do not invent facts. Record:\n" + record)
    try:
        import anthropic
        msg = anthropic.Anthropic(api_key=key).messages.create(
            model=MODEL, max_tokens=350, messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
        allowed = _numbers(record) | _numbers(base)
        bad = [n for n in _numbers(text) if n not in allowed]
        if text and not bad:
            return {"text": text, "source": f"claude:{MODEL}"}
        return {"text": base, "source": "template (model output used numbers not in the record)", "rejected_numbers": bad[:5]}
    except Exception as e:
        return {"text": base, "source": f"template (model unavailable: {type(e).__name__})"}
