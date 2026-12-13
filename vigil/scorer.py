"""Score a claim against a rule pack: 0-1 score, reasons, quoted evidence."""
from __future__ import annotations

from .rules import RulePack, holds, leaf_features, REFERRAL_THRESHOLD


class _Fmt(dict):
    def __missing__(self, k):
        return "?"


def score(features: dict, evidence: dict, pack: RulePack) -> dict:
    fired = []
    keep = 1.0
    for r in pack.rules:
        if r.get("enabled", True) is False:
            continue
        if holds(r["when"], features):
            keep *= 1 - float(r["weight"])
            quotes, seen = [], set()
            for feat in leaf_features(r["when"]):
                for sp in evidence.get(feat, []):
                    key = (sp["doc_id"], sp["quote"])
                    if key not in seen:
                        seen.add(key)
                        quotes.append(sp)
            fired.append({
                "rule_id": r["id"],
                "name": r["name"],
                "weight": r["weight"],
                "reason": r["reason"].format_map(_Fmt(features)),
                "evidence": quotes,
            })
    s = round(1 - keep, 4)
    security = []
    if features.get("suspicious_instructions"):
        security.append({"flag": "instruction-like text in a claim document",
                         "action": "route to a person; text was not acted on",
                         "evidence": evidence.get("suspicious_instructions", [])})
    return {"score": s, "refer": s >= REFERRAL_THRESHOLD, "fired": fired, "pack_version": pack.version,
            "security_flags": security}


def quotes_verbatim(result: dict, docs_by_id: dict[str, str]) -> tuple[int, int]:
    """(found, total): every quoted span must appear word for word in its document."""
    found = total = 0
    for f in result["fired"]:
        for sp in f["evidence"]:
            total += 1
            if sp["quote"] in docs_by_id.get(sp["doc_id"], ""):
                found += 1
    return found, total
