"""Synthetic STD/LTD claims for the fictional Meridian Insurance Group.

Produces 3,000 claims over 90 days with OCR-style documents, six planted fraud
patterns (activity contradiction starts on day 60) and about 60 legitimate
decoys. Ground truth is written separately from the documents so the scorer
never sees it.

Usage: python -m vigil.generator --out data --seed 7
"""
from __future__ import annotations

import argparse
import json
import random
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from pathlib import Path

from .catalog import (DAY0, DAYS, REGIONS, AGE_BANDS, DIAGNOSES, ABNORMAL_RESULTS,
                      NORMAL_RESULTS, RESTRICTIONS, FIRST, LAST, CLINIC_WORDS_A,
                      CLINIC_WORDS_B, FRAUD_CLINIC, DECOY_CLINIC, SEASONAL_DECOY_EMPLOYER,
                      EMPLOYER_WORDS, EMPLOYER_KINDS)

N_CLAIMS = 3000
PATTERN_COUNTS = {
    "template_reuse": 35,
    "provider_cluster": 40,
    "suspicious_timing": 35,
    "dx_evidence_mismatch": 35,
    "document_inconsistency": 30,
    "activity_contradiction": 25,
}
DECOY_COUNTS = {"busy_specialist_clinic": 30, "seasonal_layoff": 20, "vacation_payout": 10}

FRAUD_NARRATIVES = [
    "Patient reports severe persistent pain radiating through the lower back and both legs that "
    "prevents sitting standing or walking for more than a few minutes. Pain is constant and not "
    "relieved by rest or medication. Patient is unable to concentrate or perform household tasks "
    "and requires assistance with daily activities. Prognosis for return to work is poor.",
    "Patient describes overwhelming exhaustion low mood and inability to cope with any work "
    "demands. Symptoms began suddenly and have worsened despite treatment. Patient cannot "
    "tolerate commuting screens or conversation and spends most of the day in bed. Recommend "
    "complete rest and no work of any kind for an extended period.",
    "Patient has widespread pain stiffness and fatigue affecting all limbs with marked loss of "
    "function. Patient reports dropping objects and difficulty climbing stairs. Symptoms are "
    "disabling and expected to continue for many months. Patient is totally disabled from her "
    "own occupation and any occupation at this time.",
]

BODY_SENTENCES = {
    "musculoskeletal": [
        "Examination shows reduced range of motion and tenderness on palpation.",
        "Pain worsens with lifting and prolonged sitting.",
        "Physiotherapy started twice weekly with gradual improvement expected.",
        "Patient performs a physically demanding role that requires repeated lifting.",
        "Analgesics prescribed and activity modification advised.",
    ],
    "injury": [
        "Injury occurred after a fall and was assessed in the emergency department.",
        "Limb immobilised and orthopaedic follow-up arranged.",
        "Swelling and bruising present with limited weight bearing.",
        "Expected healing time is six to ten weeks before graduated return.",
    ],
    "mental health": [
        "Patient reports low mood poor sleep and reduced concentration over recent weeks.",
        "Referred to counselling and medication started with review in four weeks.",
        "Work stressors and family responsibilities were discussed.",
        "Patient is engaged in treatment and motivated to recover.",
    ],
    "cardiovascular": [
        "Patient presented with chest pain and shortness of breath on exertion.",
        "Cardiology review completed and medication adjusted.",
        "Cardiac rehabilitation program recommended before return to work.",
        "Patient advised to avoid strenuous activity during recovery.",
    ],
    "oncology": [
        "Treatment plan includes surgery followed by chemotherapy.",
        "Oncology team managing care with regular reviews.",
        "Fatigue and treatment side effects expected for several months.",
        "Patient unable to work during active treatment.",
    ],
    "other": [
        "Patient reports fatigue following a viral illness several weeks ago.",
        "Graded activity plan agreed and blood work reviewed.",
        "Symptoms fluctuate day to day with some improvement noted.",
    ],
}


@dataclass
class Clinic:
    name: str
    physicians: list[str]
    weight: float
    kind: str = "normal"          # normal | busy | fraud | decoy
    header: str = ""
    closing: str = ""


@dataclass
class Employer:
    name: str
    region: str
    seasonal: bool = False
    notice_days: list[int] = field(default_factory=list)


def _name(r: random.Random) -> str:
    return f"{r.choice(FIRST)} {r.choice(LAST)}"


def _d(day: int) -> date:
    return DAY0 + timedelta(days=day)


def _iso(d: date) -> str:
    return d.isoformat()


def ocr_noise(text: str, r: random.Random, rate: float) -> str:
    """Drop or swap characters the way a scanner would."""
    swaps = {"o": "0", "l": "1", "e": "c", "a": "o", "i": "l", "s": "5", "rn": "m"}
    out = []
    for ch in text:
        x = r.random()
        if x < rate * 0.4 and ch.isalpha():
            continue
        if x < rate and ch in swaps:
            out.append(swaps[ch])
        else:
            out.append(ch)
    return "".join(out)


def misread_date(d: date, r: random.Random) -> str:
    """An OCR digit misread on a date (for example 06-13 read as 08-13)."""
    s = list(_iso(d))
    pos = r.choice([6, 8, 9])
    table = {"0": "8", "3": "8", "1": "7", "6": "8", "5": "6", "8": "3", "2": "7", "9": "4", "4": "9", "7": "1"}
    s[pos] = table.get(s[pos], s[pos])
    out = "".join(s)
    try:
        date.fromisoformat(out)
        return out
    except ValueError:
        return _iso(d)


SECOND_FRAUD_CLINIC = "Bayview Family Health Clinic"   # v2 only: a ring spread over two clinics


class World:
    def __init__(self, seed: int, hard: float = 0.0):
        """hard: share of each fraud pattern drawn as the harder v2 variant (0 = v1, unchanged)."""
        self.r = random.Random(seed)
        self.hard = hard
        r = self.r
        self.clinics: list[Clinic] = []
        used = set()
        for _ in range(45):
            while True:
                nm = f"{r.choice(CLINIC_WORDS_A)} {r.choice(CLINIC_WORDS_B)}"
                if nm not in used:
                    used.add(nm)
                    break
            self.clinics.append(Clinic(nm, [f"Dr. {_name(r)}" for _ in range(r.randint(1, 3))], 1.0))
        for nm in ["Metro Spine and Pain Centre"]:
            self.clinics.append(Clinic(nm, [f"Dr. {_name(r)}" for _ in range(3)], 2.5, kind="busy"))
        self.fraud_clinic = Clinic(FRAUD_CLINIC, [f"Dr. {_name(r)}" for _ in range(2)], 0.5, kind="fraud")
        self.decoy_clinic = Clinic(DECOY_CLINIC, [f"Dr. {_name(r)}" for _ in range(3)], 2.0, kind="decoy")
        self.clinics += [self.fraud_clinic, self.decoy_clinic]
        self.fraud_clinic2 = None
        if hard:
            self.fraud_clinic2 = Clinic(SECOND_FRAUD_CLINIC, [f"Dr. {_name(r)}" for _ in range(2)], 0.4, kind="fraud")
            self.clinics.append(self.fraud_clinic2)
        for c in self.clinics:
            c.header = (f"{c.name} electronic record. Visit summary prepared for insurer. "
                        f"Patient identity confirmed and history reviewed with the patient today. "
                        f"Reason for visit: assessment of fitness for work.")
            c.closing = (f"Plan discussed with patient who agrees. Follow up booked at {c.name}. "
                         f"This summary is confidential and intended for the insurer only.")
        self.employers: list[Employer] = []
        used = set()
        for i in range(60):
            while True:
                nm = f"{r.choice(EMPLOYER_WORDS)} {r.choice(EMPLOYER_KINDS)}"
                if nm not in used:
                    used.add(nm)
                    break
            emp = Employer(nm, REGIONS[i % len(REGIONS)])
            if r.random() < 0.12:
                emp.notice_days = [r.randint(5, 80)]
            self.employers.append(emp)
        self.seasonal = Employer(SEASONAL_DECOY_EMPLOYER, "British Columbia", seasonal=True,
                                 notice_days=[28, 68])
        self.employers.append(self.seasonal)
        self.claims: list[dict] = []
        self.docs: list[dict] = []
        self.truth: list[dict] = []

    # ------------------------------------------------------------------ helpers
    def pick_clinic(self) -> Clinic:
        pool = self.clinics
        return self.r.choices(pool, weights=[c.weight for c in pool])[0]

    def narrative(self, clinic: Clinic, group: str, patient: str, body_override: str | None = None) -> str:
        r = self.r
        if body_override:
            body = body_override
        else:
            sents = r.sample(BODY_SENTENCES[group], k=min(2, len(BODY_SENTENCES[group])))
            first = patient.split()[0]
            meds = ["naproxen 500 mg", "sertraline 50 mg", "gabapentin 300 mg", "acetaminophen 1 g",
                    "duloxetine 30 mg", "metoprolol 25 mg", "cyclobenzaprine 10 mg", "escitalopram 10 mg"]
            details = [
                f"{first} reports symptoms for about {r.randint(1, 12)} weeks.",
                f"Pain or distress rated {r.randint(3, 9)} out of 10 at this visit.",
                f"Started {r.choice(meds)} with review in {r.randint(2, 6)} weeks.",
                f"{first} lives with {r.choice(['a partner', 'two children', 'a parent', 'roommates', 'family'])} and commutes {r.randint(5, 60)} minutes.",
                f"Previous episode {r.choice(['in 2019', 'in 2021', 'two years ago', 'never reported', 'last spring'])}.",
                f"Blood pressure {r.randint(105, 145)}/{r.randint(65, 92)} and weight stable.",
            ]
            body = f"{first} was seen on referral. " + " ".join(sents + r.sample(details, k=4))
        return f"{clinic.header} {body} {clinic.closing}"

    # ------------------------------------------------------------------ claim
    def base_claim(self, idx: int, day: int, dx: str | None = None) -> dict:
        r = self.r
        emp = r.choice(self.employers[:-1])
        age = r.randint(22, 64)
        if dx is None:
            dx = r.choices(list(DIAGNOSES), weights=[8, 6, 4, 3, 5, 4, 8, 6, 3, 2, 2, 2, 1, 3])[0]
        group, icd, test, subjective = DIAGNOSES[dx]
        onset = day - r.randint(5, 20)
        tenure = int(r.lognormvariate(6.8, 0.9)) if r.random() > 0.08 else r.randint(15, 59)
        clinic = self.pick_clinic()
        findings = None
        if test:
            findings = ("abnormal" if r.random() > 0.07 else "pending")
        severity = r.choices(["severe", "moderate", "mild"], weights=[3, 5, 2])[0]
        if group == "oncology" or dx == "Myocardial infarction":
            severity = "severe"
        return {
            "claim_id": f"C{idx:05d}",
            "day": day,
            "received_date": _iso(_d(day)),
            "product": "LTD" if r.random() < 0.3 else "STD",
            "claimant": _name(r),
            "age": age,
            "age_band": next(b for lo, hi, b in AGE_BANDS if lo <= age <= hi),
            "region": emp.region,
            "employer": emp.name,
            "job_title": r.choice(["Warehouse associate", "Account manager", "Nurse", "Driver",
                                   "Analyst", "Cashier", "Electrician", "Teacher", "Cook",
                                   "Customer service rep"]),
            "diagnosis": dx, "dx_group": group, "icd": icd, "test": test,
            "findings": findings, "severity": severity,
            "onset_day": onset,
            "coverage_start_day": onset - tenure,
            "notice_day": None,
            "clinic": clinic.name, "physician": r.choice(clinic.physicians),
            "_clinic": clinic,
            "payroll_overlap": 0,
            "body_override": None,
            "conflicts": {},
        }

    def build(self):
        r = self.r
        days = [r.randrange(DAYS) for _ in range(N_CLAIMS)]
        days.sort()
        slots = list(range(N_CLAIMS))
        r.shuffle(slots)
        plan: dict[int, tuple[str, str]] = {}
        # activity contradiction only on day 60 or later, front-loaded
        late = [i for i in slots if days[i] >= 60]
        late.sort(key=lambda i: days[i] + r.random() * 30)
        for i in late[:PATTERN_COUNTS["activity_contradiction"]]:
            plan[i] = ("fraud", "activity_contradiction")
        mid = [i for i in slots if 15 <= days[i] <= 65 and i not in plan]
        for i in mid[:PATTERN_COUNTS["provider_cluster"]]:
            plan[i] = ("fraud", "provider_cluster")
        free = [i for i in slots if i not in plan]
        k = 0
        for pat, n in PATTERN_COUNTS.items():
            if pat in ("activity_contradiction", "provider_cluster"):
                continue
            for i in free[k:k + n]:
                plan[i] = ("fraud", pat)
            k += n
        for kind, n in DECOY_COUNTS.items():
            cands = free[k:]
            if kind == "seasonal_layoff":
                cands = [i for i in cands if any(0 <= days[i] - nd - 5 <= 14 for nd in self.seasonal.notice_days)
                         and i not in plan]
            chosen = [i for i in cands if i not in plan][:n]
            for i in chosen:
                plan[i] = ("decoy", kind)
            k += 0 if kind == "seasonal_layoff" else n
        # a handful of legitimate claims at the fraud clinic
        legit = [i for i in slots if i not in plan]
        for i in range(N_CLAIMS):
            kind, sub = plan.get(i, ("legit", None))
            c = self.base_claim(i + 1, days[i])
            if kind == "fraud":
                self.apply_fraud(c, sub)
            elif kind == "decoy":
                self.apply_decoy(c, sub)
            self.emit(c, kind, sub)

    # ------------------------------------------------------------------ patterns
    def _weak_evidence(self, c, p=0.6):
        r = self.r
        if r.random() < p:
            dx = r.choice([d for d, v in DIAGNOSES.items() if v[3]])
            group, icd, test, _ = DIAGNOSES[dx]
            c.update(diagnosis=dx, dx_group=group, icd=icd, test=test, findings=None)
        c["severity"] = "severe"

    def _paraphrase(self, text: str, group: str) -> str:
        """Keep about half the sentences of a copied narrative and replace the rest."""
        r = self.r
        sents = [x.strip() for x in text.split(". ") if x.strip()]
        pool = BODY_SENTENCES[group]
        out = [x if r.random() < 0.5 else r.choice(pool).rstrip(".") for x in sents]
        kept = sum(1 for a, b in zip(out, sents) if a == b)
        if kept < 2:
            out[:2] = sents[:2]
        return ". ".join(x.rstrip(".") for x in out) + "."

    def apply_fraud_hard(self, c, pat):
        r = self.r
        c["variant"] = "hard"
        if pat == "template_reuse":
            c["body_override"] = self._paraphrase(r.choice(FRAUD_NARRATIVES), c["dx_group"])
            self._weak_evidence(c, 0.5)
        elif pat == "provider_cluster":
            c["_clinic"] = self.fraud_clinic2
            c["clinic"] = self.fraud_clinic2.name
            c["physician"] = r.choice(self.fraud_clinic2.physicians)
            self._weak_evidence(c, 0.5)
        elif pat == "suspicious_timing":
            if r.random() < 0.6:
                c["coverage_start_day"] = c["onset_day"] - r.randint(30, 45)
            else:
                emp = r.choice([e for e in self.employers[:-1] if e.notice_days] or self.employers[:1])
                c["employer"], c["region"] = emp.name, emp.region
                c["notice_day"] = c["onset_day"] - r.randint(13, 25)
            self._weak_evidence(c, 0.4)
        elif pat == "dx_evidence_mismatch":
            dx = r.choice([d for d, v in DIAGNOSES.items() if v[2] and v[0] in ("musculoskeletal", "mental health", "injury")])
            group, icd, test, _ = DIAGNOSES[dx]
            c.update(diagnosis=dx, dx_group=group, icd=icd, test=test, findings="pending", severity="severe")
        elif pat == "document_inconsistency":
            c["conflicts"][r.choice(["onset", "employer", "signature"])] = True
            self._weak_evidence(c, 0.4)
        elif pat == "activity_contradiction":
            c["payroll_overlap"] = r.randint(6, 11)
            if r.random() < 0.3:
                self._weak_evidence(c, 1.0)

    def apply_fraud(self, c, pat):
        r = self.r
        if self.hard and r.random() < self.hard:
            return self.apply_fraud_hard(c, pat)
        if pat == "template_reuse":
            c["body_override"] = r.choice(FRAUD_NARRATIVES)
            self._weak_evidence(c, 0.5)
        elif pat == "provider_cluster":
            c["_clinic"] = self.fraud_clinic
            c["clinic"] = self.fraud_clinic.name
            c["physician"] = r.choice(self.fraud_clinic.physicians)
            self._weak_evidence(c, 0.85)
        elif pat == "suspicious_timing":
            if r.random() < 0.6:
                c["coverage_start_day"] = c["onset_day"] - r.randint(3, 28)
            else:
                emp = r.choice([e for e in self.employers[:-1] if e.notice_days] or self.employers[:1])
                c["employer"], c["region"] = emp.name, emp.region
                c["notice_day"] = c["onset_day"] - r.randint(1, 12)
            self._weak_evidence(c, 0.75)
        elif pat == "dx_evidence_mismatch":
            dx = r.choice([d for d, v in DIAGNOSES.items() if v[2] and v[0] in ("musculoskeletal", "mental health", "injury")])
            group, icd, test, _ = DIAGNOSES[dx]
            c.update(diagnosis=dx, dx_group=group, icd=icd, test=test,
                     findings=r.choice(["normal", "normal", "absent"]), severity="severe")
        elif pat == "document_inconsistency":
            kinds = r.sample(["onset", "employer", "signature"], k=2)
            for kd in kinds:
                c["conflicts"][kd] = True
            self._weak_evidence(c, 0.4)
        elif pat == "activity_contradiction":
            c["payroll_overlap"] = r.randint(8, 18)
            if r.random() < 0.3:
                self._weak_evidence(c, 1.0)

    def apply_decoy(self, c, kind):
        r = self.r
        if kind == "busy_specialist_clinic":
            dx = r.choice(["Lumbar disc herniation", "Rotator cuff tear", "Ankle fracture", "Distal radius fracture"])
            group, icd, test, _ = DIAGNOSES[dx]
            c.update(diagnosis=dx, dx_group=group, icd=icd, test=test, findings="abnormal",
                     _clinic=self.decoy_clinic, clinic=self.decoy_clinic.name,
                     physician=r.choice(self.decoy_clinic.physicians))
        elif kind == "seasonal_layoff":
            nd = min(self.seasonal.notice_days, key=lambda x: abs(c["day"] - x - 10))
            dx = r.choice(["Ankle fracture", "Distal radius fracture", "Rotator cuff tear"])
            group, icd, test, _ = DIAGNOSES[dx]
            c.update(employer=self.seasonal.name, region=self.seasonal.region, diagnosis=dx,
                     dx_group=group, icd=icd, test=test, findings="abnormal",
                     notice_day=nd, onset_day=nd + r.randint(2, 12))
            c["onset_day"] = min(c["onset_day"], c["day"] - 1)
        elif kind == "vacation_payout":
            c["payroll_overlap"] = r.randint(2, 3)
            c["vacation_payout"] = True

    # ------------------------------------------------------------------ documents
    def emit(self, c, kind, sub):
        r = self.r
        clinic: Clinic = c.pop("_clinic")
        onset = _d(c["onset_day"])
        exam = onset + timedelta(days=r.randint(1, 4))
        sig = exam + timedelta(days=r.randint(0, 3))
        cov = _d(c["coverage_start_day"])
        last_worked = onset - timedelta(days=r.choice([0, 0, 1]))
        notice = None
        if c["notice_day"] is not None:
            notice = _d(c["notice_day"])
        else:
            emp = next((e for e in self.employers if e.name == c["employer"]), None)
            if emp and emp.notice_days:
                nd = emp.notice_days[0]
                if nd <= c["day"]:
                    notice = _d(nd)
        conf = c.pop("conflicts")
        claimant_onset = onset + timedelta(days=r.randint(20, 40)) if conf.get("onset") else onset
        aps_employer = c["employer"]
        if conf.get("employer"):
            aps_employer = r.choice([e.name for e in self.employers if e.name != c["employer"]])
        if conf.get("signature"):
            sig = exam - timedelta(days=r.randint(5, 15))

        def date_field(d: date) -> str:
            return misread_date(d, r) if r.random() < 0.012 else _iso(d)

        test, findings = c["test"], c["findings"]
        if test is None:
            obj = "None documented."
        elif findings == "abnormal":
            obj = f"{test} on {_iso(exam - timedelta(days=1))}: {ABNORMAL_RESULTS[test]}."
        elif findings == "normal":
            obj = f"{test} on {_iso(exam - timedelta(days=1))}: {NORMAL_RESULTS[test]}."
        elif findings == "pending":
            obj = f"{test} ordered, results pending."
        else:
            obj = "None documented."
        body = c.pop("body_override")
        notes = self.narrative(clinic, c["dx_group"], c["claimant"], body)
        notes = ocr_noise(notes, r, 0.01)
        aps = "\n".join([
            "ATTENDING PHYSICIAN STATEMENT",
            f"Clinic: {clinic.name}",
            f"Physician: {c['physician']}",
            f"Patient: {c['claimant']}",
            f"Patient employer: {ocr_noise(aps_employer, r, 0.01)}",
            f"Date of examination: {date_field(exam)}",
            f"Date symptoms began: {date_field(onset)}",
            f"Diagnosis: {c['diagnosis']} (ICD-10 {c['icd']})",
            f"Objective findings: {obj}",
            f"Restrictions: {RESTRICTIONS[c['severity']]}",
            f"Clinical notes: {notes}",
            f"Signature date: {date_field(sig)}",
        ])
        emp_stmt = "\n".join([
            "EMPLOYER STATEMENT",
            f"Employer: {c['employer']}",
            f"Employee: {c['claimant']}",
            f"Job title: {c['job_title']}",
            f"Coverage effective date: {date_field(cov)}",
            f"Last day worked: {date_field(last_worked)}",
            f"Layoff notice date: {_iso(notice) if notice else 'None'}",
        ])
        cl_stmt = "\n".join([
            "CLAIMANT STATEMENT",
            f"Name: {c['claimant']}",
            f"Employer: {ocr_noise(c['employer'], r, 0.01)}",
            f"Date symptoms began: {date_field(claimant_onset)}",
            "Description: " + ocr_noise(
                f"I stopped working because of my condition. My doctor diagnosed {c['diagnosis'].lower()}.", r, 0.01),
        ])
        # payroll: biweekly periods from 6 weeks before onset to 4 weeks after
        lines = ["PAYROLL RECORD", f"Employee: {c['claimant']}", f"Employer: {c['employer']}"]
        start = onset - timedelta(days=42)
        overlap_left = c["payroll_overlap"]
        for p in range(5):
            ps = start + timedelta(days=14 * p)
            pe = ps + timedelta(days=13)
            if pe < onset:
                paid = 10
            elif ps < onset:
                paid = max(0, (onset - ps).days * 10 // 14)
                extra = min(overlap_left, 10 - paid)
                paid += extra
                overlap_left -= extra
            else:
                extra = min(overlap_left, 10)
                paid = extra
                overlap_left -= extra
            note = " (vacation payout)" if c.get("vacation_payout") and ps <= onset <= pe else ""
            lines.append(f"Pay period {_iso(ps)} to {_iso(pe)}: {paid} days paid{note}")
        payroll = "\n".join(lines)
        docs = [("physician_statement", aps), ("employer_statement", emp_stmt),
                ("claimant_statement", cl_stmt), ("payroll_record", payroll)]
        if test and findings in ("abnormal", "normal"):
            res = ABNORMAL_RESULTS[test] if findings == "abnormal" else NORMAL_RESULTS[test]
            docs.append(("lab_report", f"LAB REPORT\nPatient: {c['claimant']}\nTest: {test}\n"
                                       f"Date: {_iso(exam - timedelta(days=1))}\nResult: {res}"))
        for j, (dt, text) in enumerate(docs):
            self.docs.append({"doc_id": f"{c['claim_id']}-D{j+1}", "claim_id": c["claim_id"],
                              "doc_type": dt, "received_date": c["received_date"], "ocr_text": text})
        claim = {k: c[k] for k in ("claim_id", "day", "received_date", "product", "claimant",
                                   "age", "age_band", "region", "employer", "dx_group")}
        self.claims.append(claim)
        rationale = {
            "template_reuse": "Physician narrative copied word for word from another clinic's claims.",
            "provider_cluster": "Filed through the clinic behind the planted provider cluster.",
            "suspicious_timing": "Disability began right after coverage started or a layoff notice, with weak evidence.",
            "dx_evidence_mismatch": "Diagnosis not supported by the test results; severe restrictions.",
            "document_inconsistency": "Dates, employer or signature conflict across documents.",
            "activity_contradiction": "Payroll shows paid work during the claimed disability period.",
            "busy_specialist_clinic": "Legitimate claim from a busy specialist clinic with objective evidence.",
            "seasonal_layoff": "Legitimate injury shortly after a seasonal layoff notice, with objective evidence.",
            "vacation_payout": "Legitimate claim; the paid days are a vacation payout.",
        }.get(sub, "Legitimate claim.")
        self.truth.append({"claim_id": c["claim_id"], "day": c["day"], "is_fraud": kind == "fraud",
                           "pattern": sub if kind == "fraud" else None,
                           "is_decoy": kind == "decoy", "decoy_kind": sub if kind == "decoy" else None,
                           "rationale": rationale + (" Harder variant: the signal is partial or disguised."
                                                     if c.get("variant") == "hard" else ""),
                           **({"variant": "hard"} if c.get("variant") == "hard" else {}),
                           "fields": {"clinic": clinic.name, "employer": c["employer"],
                                      "aps_onset": _iso(onset), "cl_onset": _iso(claimant_onset),
                                      "coverage": _iso(cov), "exam_date": _iso(exam), "signature": _iso(sig),
                                      "notice": _iso(notice) if notice else "None",
                                      "diagnosis": c["diagnosis"]}})


def golden_split(truth: list[dict], seed: int, sealed_spec: tuple[int, int, int] = (20, 10, 200)) -> list[dict]:
    """600-claim golden set: dev (400, days 1-59, no activity contradiction) and
    sealed holdout (200, all 90 days)."""
    r = random.Random(seed + 1)

    def take(pool, n_fraud, n_decoy, n_total):
        fr = [t for t in pool if t["is_fraud"]]
        de = [t for t in pool if t["is_decoy"]]
        cl = [t for t in pool if not t["is_fraud"] and not t["is_decoy"]]
        # stratify fraud by pattern
        by_pat: dict[str, list] = {}
        for t in fr:
            by_pat.setdefault(t["pattern"], []).append(t)
        pats = sorted(by_pat)
        chosen = []
        i = 0
        while len(chosen) < n_fraud:
            p = pats[i % len(pats)]
            if by_pat[p]:
                chosen.append(by_pat[p].pop(r.randrange(len(by_pat[p]))))
            i += 1
        chosen += r.sample(de, n_decoy)
        chosen += r.sample(cl, n_total - n_fraud - n_decoy)
        return chosen

    early = [t for t in truth if t["day"] < 60]
    dev = take(early, 40, 20, 400)
    used = {t["claim_id"] for t in dev}
    rest = [t for t in truth if t["claim_id"] not in used]
    sealed = take(rest, *sealed_spec)
    out = []
    for split, rows in (("dev", dev), ("sealed", sealed)):
        for t in rows:
            out.append({**t, "split": split, "labeller": "synthetic-generator",
                        "version": "golden-v1"})
    return out


# Fixed before the v2 run: docs/data/v2-design.md
DATA_VERSIONS = {
    1: {"hard_share": 0.0, "outcome_noise": 0.0, "sealed": [20, 10, 200]},
    2: {"hard_share": 0.4, "outcome_noise": 0.05, "sealed": [50, 20, 400]},
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--version", type=int, default=2, choices=[1, 2])
    a = ap.parse_args()
    spec = DATA_VERSIONS[a.version]
    w = World(a.seed, hard=spec["hard_share"])
    w.build()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "meta.json").write_text(json.dumps({"version": a.version, "seed": a.seed, **spec}, indent=1) + "\n")
    for name, rows in (("claims", w.claims), ("documents", w.docs), ("truth", w.truth),
                       ("golden_labels", golden_split(w.truth, a.seed, tuple(spec["sealed"])))):
        with open(out / f"{name}.jsonl", "w") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
    n_f = sum(t["is_fraud"] for t in w.truth)
    n_d = sum(t["is_decoy"] for t in w.truth)
    print(f"claims={len(w.claims)} docs={len(w.docs)} fraud={n_f} decoys={n_d}")


if __name__ == "__main__":
    main()
