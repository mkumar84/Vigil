"""Reference data shared by the generator and the feature extractor.

Everything here is synthetic. Names, clinics and employers are invented for the
fictional Meridian Insurance Group demo.
"""
from datetime import date

DAY0 = date(2026, 6, 1)          # day 0 of the 90-day replay window
DAYS = 90

REGIONS = ["Ontario", "Quebec", "British Columbia", "Alberta", "Atlantic"]
AGE_BANDS = [(18, 34, "18-34"), (35, 49, "35-49"), (50, 70, "50+")]

# diagnosis -> (group, icd, objective test or None, subjective?)
DIAGNOSES = {
    "Lumbar disc herniation":        ("musculoskeletal", "M51.2", "MRI lumbar spine", False),
    "Chronic low back pain":         ("musculoskeletal", "M54.5", None, True),
    "Rotator cuff tear":             ("musculoskeletal", "M75.1", "MRI shoulder", False),
    "Fibromyalgia":                  ("musculoskeletal", "M79.7", None, True),
    "Distal radius fracture":        ("injury", "S52.5", "X-ray wrist", False),
    "Ankle fracture":                ("injury", "S82.8", "X-ray ankle", False),
    "Major depressive disorder":     ("mental health", "F32.2", "PHQ-9 assessment", False),
    "Generalized anxiety disorder":  ("mental health", "F41.1", "GAD-7 assessment", False),
    "Adjustment disorder":           ("mental health", "F43.2", None, True),
    "Myocardial infarction":         ("cardiovascular", "I21.9", "Troponin and ECG", False),
    "Heart failure":                 ("cardiovascular", "I50.9", "Echocardiogram", False),
    "Breast cancer":                 ("oncology", "C50.9", "Biopsy pathology", False),
    "Colorectal cancer":             ("oncology", "C18.9", "Biopsy pathology", False),
    "Post-viral fatigue":            ("other", "G93.3", None, True),
}

ABNORMAL_RESULTS = {
    "MRI lumbar spine": "L4-L5 disc herniation with nerve root compression",
    "MRI shoulder": "full-thickness supraspinatus tear",
    "X-ray wrist": "displaced fracture of the distal radius",
    "X-ray ankle": "bimalleolar fracture",
    "PHQ-9 assessment": "score 21, severe",
    "GAD-7 assessment": "score 17, severe",
    "Troponin and ECG": "elevated troponin, ST elevation",
    "Echocardiogram": "ejection fraction 30%",
    "Biopsy pathology": "invasive carcinoma confirmed",
}
NORMAL_RESULTS = {
    "MRI lumbar spine": "no significant abnormality",
    "MRI shoulder": "no tear identified",
    "X-ray wrist": "no fracture seen",
    "X-ray ankle": "no fracture seen",
    "PHQ-9 assessment": "score 4, minimal",
    "GAD-7 assessment": "score 3, minimal",
    "Troponin and ECG": "within normal limits",
    "Echocardiogram": "ejection fraction 60%",
    "Biopsy pathology": "benign tissue",
}

RESTRICTIONS = {
    "severe": "Totally unable to perform any work.",
    "moderate": "No lifting over 10 lb; no prolonged standing; reduced hours.",
    "mild": "Modified duties; frequent breaks.",
}

FIRST = ["Aisha", "Ben", "Carmen", "Dev", "Elena", "Farid", "Grace", "Hugo", "Ines", "Jamal",
         "Keiko", "Liam", "Maya", "Nikhil", "Olivia", "Pierre", "Quinn", "Rosa", "Sanjay", "Tara",
         "Umar", "Vera", "Wei", "Ximena", "Yusuf", "Zoe", "Arjun", "Brigitte", "Chen", "Dana"]
LAST = ["Abbott", "Banerjee", "Castillo", "Dubois", "Eriksen", "Fontaine", "Gill", "Haddad",
        "Ivanova", "Jensen", "Kowalski", "Lam", "Moreau", "Nakamura", "Okafor", "Patel", "Quigley",
        "Roy", "Singh", "Tremblay", "Usman", "Vargas", "Wong", "Xu", "Yilmaz", "Zhang", "Mehta",
        "Lavoie", "Campbell", "Osei"]

CLINIC_WORDS_A = ["Maple", "Cedar", "Harbour", "Lakeview", "Riverside", "Northgate", "Summit",
                  "Westbrook", "Pine", "Bayside", "Elm", "Granite", "Meadow", "Kingsway", "Oakridge"]
CLINIC_WORDS_B = ["Family Health", "Medical Centre", "Health Clinic", "Wellness Centre",
                  "Primary Care", "Physicians Group", "Health Partners"]

FRAUD_CLINIC = "Lakeshore Wellness Clinic"
DECOY_CLINIC = "Harbourview Orthopaedic Centre"
SEASONAL_DECOY_EMPLOYER = "Northern Lights Resorts"

EMPLOYER_WORDS = ["Apex", "Bluewater", "Crestline", "Dominion", "Evergreen", "Frontier",
                  "Greystone", "Hillcrest", "Ironwood", "Juniper", "Keystone", "Laurentian",
                  "Monarch", "Northstar", "Orchard", "Pinnacle", "Quarry", "Redwood",
                  "Silverline", "Trillium"]
EMPLOYER_KINDS = ["Logistics", "Manufacturing", "Foods", "Retail Group", "Construction",
                  "Health Services", "Financial", "Energy", "Telecom", "Hospitality"]
