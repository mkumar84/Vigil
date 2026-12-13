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
