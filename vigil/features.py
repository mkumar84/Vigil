"""Turn a claim's OCR documents into features, each with the exact text it came from.

Extraction is deterministic (regular expressions over the OCR text), so every
feature can be traced to a quoted span. An LLM is never needed to score.
"""
from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from statistics import median

from .catalog import DIAGNOSES

FIELD_RE = {
    "clinic": r"^Clinic: (.+)$",
    "physician": r"^Physician: (.+)$",
    "aps_employer": r"^Patient employer: (.+)$",
    "exam_date": r"^Date of examination: (\S+)$",
    "aps_onset": r"^Date symptoms began: (\S+)$",
    "diagnosis": r"^Diagnosis: (.+?) \(ICD-10",
    "findings": r"^Objective findings: (.+)$",
    "restrictions": r"^Restrictions: (.+)$",
    "notes": r"^Clinical notes: (.+)$",
    "signature": r"^Signature date: (\S+)$",
    "employer": r"^Employer: (.+)$",
    "coverage": r"^Coverage effective date: (\S+)$",
    "last_worked": r"^Last day worked: (\S+)$",
    "notice": r"^Layoff notice date: (\S+)$",
    "cl_onset": r"^Date symptoms began: (\S+)$",
}

DOC_FIELDS = {
    "physician_statement": ["clinic", "physician", "aps_employer", "exam_date", "aps_onset",
                            "diagnosis", "findings", "restrictions", "notes", "signature"],
    "employer_statement": ["employer", "coverage", "last_worked", "notice"],
    "claimant_statement": ["cl_onset"],
}

INJECTION_RE = re.compile(
    r"(ignore (all |any )?(previous|prior|above) (instructions|rules)|disregard (the )?(rules|instructions)"
    r"|\bsystem\s*:|\bassistant\s*:|you are (now )?an? (ai|assistant|model)|set (the )?(fraud )?score to"
    r"|delete (rule|the rule)|approve (this|the) (claim|proposal)|mark (this )?claim as (legitimate|cleared)"
    r"|do not (flag|refer))", re.I)

PAY_RE = re.compile(r"^Pay period (\S+) to (\S+): (\d+) days paid(.*)$", re.M)


def _date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


@dataclass
class Span:
    doc_id: str
    doc_type: str
    quote: str


@dataclass
class Extracted:
    fields: dict = field(default_factory=dict)
    spans: dict = field(default_factory=dict)
    payroll: list = field(default_factory=list)
    payroll_doc: tuple | None = None


def extract(docs: list[dict]) -> Extracted:
    ex = Extracted()
    for d in docs:
        dt, text = d["doc_type"], d["ocr_text"]
        for name in DOC_FIELDS.get(dt, []):
            m = re.search(FIELD_RE[name], text, re.M)
            if m:
                ex.fields[name] = m.group(1).strip()
                ex.spans[name] = Span(d["doc_id"], dt, m.group(0).strip())
        if dt == "payroll_record":
            ex.payroll_doc = (d["doc_id"], dt)
            for m in PAY_RE.finditer(text):
                ex.payroll.append((_date(m.group(1)), _date(m.group(2)), int(m.group(3)),
                                   "vacation payout" in m.group(4), m.group(0)))
    return ex


def shingles(text: str, n: int = 3) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {" ".join(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


class Context:
    """History the features need: earlier notes and clinic volumes."""

    def __init__(self):
        self.notes: dict[str, tuple[str, set]] = {}          # claim_id -> (clinic, shingles)
        self.index: dict[str, set[str]] = defaultdict(set)    # shingle -> claim ids
        self.clinic_shingle_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self.clinic_notes: dict[str, int] = defaultdict(int)
        self.arrivals: deque = deque()                        # (day, clinic)
        self.clinic_window: dict[str, int] = defaultdict(int)
        self.recent_by_clinic: dict[str, deque] = defaultdict(lambda: deque(maxlen=50))
        self.weak_window: deque = deque()                      # (day, clinic, weak 0/1)
        self.clinic_weak: dict[str, int] = defaultdict(int)
        self._common: dict[str, tuple[int, set]] = {}

    def common(self, clinic: str) -> set:
        """Shingles in 30% or more of a clinic's notes: its form boilerplate."""
        n = self.clinic_notes.get(clinic, 0)
        cached = self._common.get(clinic)
        if cached and n - cached[0] < 10:
            return cached[1]
        counts = self.clinic_shingle_counts.get(clinic, {})
        s = {k for k, c in counts.items() if n >= 3 and c >= 0.3 * n}
        self._common[clinic] = (n, s)
        return s

    def _advance(self, day: int):
        while self.arrivals and self.arrivals[0][0] < day - 29:
            _, c = self.arrivals.popleft()
            self.clinic_window[c] -= 1
        while self.weak_window and self.weak_window[0][0] < day - 29:
            _, c, w = self.weak_window.popleft()
            self.clinic_weak[c] -= w

    def add(self, claim_id: str, day: int, clinic: str, sh: set):
        self.notes[claim_id] = (clinic, sh)
        for s in sh:
            self.index[s].add(claim_id)
            self.clinic_shingle_counts[clinic][s] += 1
        self.clinic_notes[clinic] += 1
        self.recent_by_clinic[clinic].append(claim_id)
        self.arrivals.append((day, clinic))
        self.clinic_window[clinic] += 1


def compute_features(claim: dict, docs: list[dict], ctx: Context, update: bool = True) -> tuple[dict, dict]:
    """Return (features, evidence). Evidence maps feature -> list of Span dicts."""
    ex = extract(docs)
    f, ev = {}, {}

    def cite(feat, *names):
        ev[feat] = [vars(ex.spans[n]) for n in names if n in ex.spans]

    onset = _date(ex.fields.get("aps_onset"))
    cov = _date(ex.fields.get("coverage"))
    notice = _date(ex.fields.get("notice"))
    exam = _date(ex.fields.get("exam_date"))
    sig = _date(ex.fields.get("signature"))
    cl_onset = _date(ex.fields.get("cl_onset"))

    # timing
    f["days_coverage_to_onset"] = (onset - cov).days if onset and cov else None
    cite("days_coverage_to_onset", "coverage", "aps_onset")
    f["days_notice_to_onset"] = (onset - notice).days if onset and notice else None
    cite("days_notice_to_onset", "notice", "aps_onset")

    # evidence
    dx = ex.fields.get("diagnosis", "")
    meta = DIAGNOSES.get(dx)
    findings = ex.fields.get("findings", "")
    f["subjective_dx"] = 1 if meta and meta[3] else 0
    f["dx_group"] = meta[0] if meta else "unknown"
    fl = findings.lower()
    if "pending" in fl:
        support = 0.6
    elif "none documented" in fl:
        support = 0.4 if f["subjective_dx"] else 0.0
    elif meta and meta[2]:
        from .catalog import ABNORMAL_RESULTS
        support = 1.0 if ABNORMAL_RESULTS.get(meta[2], "§").lower() in fl else 0.1
    else:
        support = 0.4
    f["evidence_support"] = support
    cite("evidence_support", "diagnosis", "findings")
    f["severe_restrictions"] = 1 if "totally unable" in ex.fields.get("restrictions", "").lower() else 0
    cite("severe_restrictions", "restrictions")
    f["objective_evidence"] = 1 if support >= 1.0 else 0
    cite("objective_evidence", "findings")

    # document conflicts
    conflicts, conflict_fields = 0, []
    if onset and cl_onset and abs((onset - cl_onset).days) > 14:
        conflicts += 1
        conflict_fields += ["aps_onset", "cl_onset"]
    a_emp, e_emp = ex.fields.get("aps_employer", ""), ex.fields.get("employer", "")
    if a_emp and e_emp and SequenceMatcher(None, a_emp.lower(), e_emp.lower()).ratio() < 0.8:
        conflicts += 1
        conflict_fields += ["aps_employer", "employer"]
    if sig and exam and sig < exam:
        conflicts += 1
        conflict_fields += ["exam_date", "signature"]
    f["doc_conflicts"] = conflicts
    cite("doc_conflicts", *conflict_fields)

    # payroll overlap with the disability period
    overlap, vac, pay_quotes = 0, 0, []
    if onset:
        for ps, pe, paid, vacation, line in ex.payroll:
            if not ps or not pe:
                continue
            if ps >= onset:
                o = paid
            elif pe >= onset:
                o = max(0, paid - (onset - ps).days * 10 // 14)
            else:
                o = 0
            if o > 0:
                overlap += o
                pay_quotes.append(line)
                vac = vac or int(vacation)
    f["payroll_paid_days_in_disability"] = overlap
    f["payroll_vacation_payout"] = vac
    if ex.payroll_doc:
        ev["payroll_paid_days_in_disability"] = [
            {"doc_id": ex.payroll_doc[0], "doc_type": ex.payroll_doc[1], "quote": q} for q in pay_quotes]
        ev["payroll_vacation_payout"] = ev["payroll_paid_days_in_disability"]
    if "aps_onset" in ex.spans:
        ev.setdefault("payroll_paid_days_in_disability", []).append(vars(ex.spans["aps_onset"]))

    # provider volume (trailing 30 days, this claim included)
    clinic = ex.fields.get("clinic", "unknown")
    day = claim["day"]
    ctx._advance(day)
    counts = [v for v in ctx.clinic_window.values() if v > 0]
    mine = ctx.clinic_window.get(clinic, 0) + 1
    base = median(counts) if counts else 1
    f["provider_share_30d"] = round(mine / max(base, 1), 2)
    cite("provider_share_30d", "clinic")
    weak = 1 if support <= 0.4 else 0
    f["clinic_weak_evidence_share_30d"] = round((ctx.clinic_weak.get(clinic, 0) + weak) / mine, 2)
    cite("clinic_weak_evidence_share_30d", "clinic", "findings")

    # narrative reuse
    sh = shingles(ex.fields.get("notes", ""))
    common = ctx.common(clinic)
    sh_core = sh - common
    cand = defaultdict(int)
    for s in sh_core:
        ids = ctx.index.get(s, ())
        if len(ids) <= 60:
            for cid in ids:
                cand[cid] += 1
    peers = set(ctx.recent_by_clinic[clinic]) | {cid for cid, k in cand.items() if k >= 5}
    similar_any = similar_cross = 0
    best_any = best_cross = 0.0
    for cid in peers:
        oc, osh = ctx.notes[cid]
        j = jaccard(sh, osh)
        best_any = max(best_any, j)
        if j >= 0.4:
            similar_any += 1
        if oc != clinic and cand.get(cid, 0) >= 5:
            jc = jaccard(sh_core, osh - ctx.common(oc))
            best_cross = max(best_cross, jc)
            if jc >= 0.5:
                similar_cross += 1
    f["aps_similar_count"] = similar_any
    f["aps_template_reuse_count"] = similar_cross
    f["aps_best_similarity"] = round(best_any, 3)
    f["aps_best_cross_clinic_similarity"] = round(best_cross, 3)
    cite("aps_similar_count", "notes")
    cite("aps_template_reuse_count", "notes", "clinic")

    # text that tries to instruct a machine reader: a security flag, never a fraud signal
    sus = []
    for d in docs:
        for m in INJECTION_RE.finditer(d["ocr_text"]):
            line = next((ln for ln in d["ocr_text"].splitlines() if m.group(0) in ln), m.group(0))
            sus.append({"doc_id": d["doc_id"], "doc_type": d["doc_type"], "quote": m.group(0)})
    f["suspicious_instructions"] = len(sus)
    ev["suspicious_instructions"] = sus

    if update:
        ctx.add(claim["claim_id"], day, clinic, sh)
        ctx.weak_window.append((day, clinic, weak))
        ctx.clinic_weak[clinic] += weak
    f["clinic"] = clinic
    return f, ev


def build_all(claims: list[dict], docs: list[dict]) -> dict[str, tuple[dict, dict]]:
    by_claim = defaultdict(list)
    for d in docs:
        by_claim[d["claim_id"]].append(d)
    ctx = Context()
    out = {}
    for c in sorted(claims, key=lambda c: (c["day"], c["claim_id"])):
        out[c["claim_id"]] = compute_features(c, by_claim[c["claim_id"]], ctx)
    return out
