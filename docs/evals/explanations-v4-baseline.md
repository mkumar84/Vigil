# Explanation check, version 4 (baseline, 13 Dec 2026)

Paired check: on every case where Claude's text was shown, the template was graded too, by the same Jev questions.

| | Claims | Self-healing |
| --- | --- | --- |
| Cases | 30 | 8 |
| Claude's text shown | 16 | 6 |
| Fell back to the template | 14 (quote check) | 2 (numbers not in the record) |
| Claude mean / template mean (paired) | 0.847 / 0.873 | 0.902 / 0.847 |
| Claude better / tie / template better | 4 / 1 / 11 | 3 / 0 / 3 |

By question, claims (Claude / template): mentions every rule 0.941 / 0.925; flags what needs checking without implying fraud 0.944 / 0.931; statements supported by the input 0.711 / 0.834; says what to check next 0.766 / 0.754; clarity 0.951 / 0.889.

By question, self-healing (Claude / template): says what went wrong 0.942 / 0.885; describes the change as the record does 0.883 / 0.905; expected improvement from the record's figures 0.927 / 0.958; mentions a cost 0.863 / 0.633; clarity 0.925 / 0.895.

What it showed:

- Claude was clearer, but on claims it added statements the record doesn't support. That's the one question where it lost badly, and it's the one that matters most for an adjudicator.
- Every visible quote-check failure was a false rejection: a comma inside the quote marks, or a quote of the rule's own reason text. Version 5 ignores punctuation at a quote's edges, allows quotes of rule reasons, removes headings, and tells Claude to add no knowledge of its own.
