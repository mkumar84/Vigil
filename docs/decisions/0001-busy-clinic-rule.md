# Decision 0001: what to do with R-002, the high-volume clinic rule

Status: **open, for a person to decide**. The nightly loop proposed retiring R-002 and its own recall guardrail blocked the change. This record sets out the evidence so a person can make the call. Changing rule weights is outside the loop's search space, so options C and D can only come from a person.

## The problem

R-002 refers a claim when its clinic filed at least twice the typical clinic's volume in the last 30 days. Fraud rings do raise volume. A busy, legitimate specialist clinic does too. Busy-clinic decoys make up most of the decoy referrals that keep Gate 3 from passing.

## What each option does

Each option was backtested against the final pack (v9). The 3,000-claim figures span the whole 90-day replay, scored with the final pack.

| Option | Sealed holdout (200): precision / recall / decoys | Dev golden (400): recall / decoys | All 3,000: precision / recall / false referrals / decoys |
| --- | --- | --- | --- |
| A. Keep R-002 as it is | 55.6% / 100% / 3 of 10 | 97.5% / 3 of 20 | 47.2% / 93.0% / 208 / 15 of 60 |
| B. Retire R-002 | 64.5% / 100% / 2 of 10 | 92.5% / 1 of 20 | 59.9% / 92.0% / 123 / 9 of 60 |
| C. Keep R-002 at weight 0.3, so it needs a second signal | same as B | same as B | same as B |
| D. Raise the volume bar to 3× | 62.5% / 100% / 3 of 10 | 92.5% / 2 of 20 | 55.9% / 92.0% / 145 / 11 of 60 |

Across all 3,000 claims, B and C remove 85 false referrals and lose 2 fraud cases. At the loop's own exchange rate (one missed fraud case = 10 false referrals), that's a net gain of 65.

## The two fraud cases R-002 alone catches

| Claim | Pattern | Day | Split |
| --- | --- | --- | --- |
| C00042 | Template reuse (copied physician notes) | 1 | dev |
| C00280 | Template reuse | 7 | dev |

Neither is clinic-volume fraud. Both are copied-notes fraud from the first week, when the note-similarity rule (R-004) had little history to compare against. R-002 caught them by coincidence. The recall guardrail is doing its job, but here it protects two cases that R-004 would catch once it has a few weeks of notes.

## Recommendation

**Option C: keep R-002 at weight 0.3.** Its referral decisions are the same as retiring it (B), with one difference. The high-volume signal still shows in the explanation when another rule fires, so an analyst sees "this clinic is also unusually busy" as context. That keeps a real fraud-ring signal visible without letting it refer a claim on its own.

What a person would need to accept:

- Dev-golden recall falls from 97.5% to 92.5%, beyond the 2-point guardrail. This change has to be a recorded human override of the guardrail, which is why the loop was right not to make it.
- In a real deployment, check that note similarity catches early copied-notes cases. Either seed it with historical notes or keep R-002 at full weight for a clinic's first 30 days.

## What still won't pass

No option meets the 2% decoy bar on the sealed holdout. With C, 2 of 10 sealed decoys are still referred: one seasonal-layoff claim (R-001) and one busy-clinic claim that another rule flags. There are also two measurement issues:

- **The bar is coarser than it looks.** The sealed holdout has only 10 decoys, so one referred decoy is 10 points. A 2% bar on 10 decoys really means zero.
- **A fairer measure would use all 60 decoys** across the 90 days, scored the same way: 15 of 60 (25%) today and 9 of 60 (15%) with C.

The next real gain is the seasonal-layoff decoy: R-001 flags 6 of 20. A layoff-notice signal that excludes seasonal employers would be a new rule. It would need investigator evidence for that pattern before the loop could propose it.

## Reproduce

`python3 scripts/decoy_options.py` from the repo root prints every figure above.

## Update, 13 December 2026: on data v2

On the harder v2 data the trade-off goes away. After the loop narrowed it, R-002 catches no fraud case that another rule doesn't also catch: none in the dev set, none in the sealed holdout, none across all 3,000 claims. Retiring it, or keeping it at weight 0.3, removes one decoy referral on the holdout (3 of 20 down to 2 of 20) and 35 false referrals across all claims. Holdout precision rises from 70% to 74% with no change in recall.

The recommendation is the same, and now it needs no override of the recall guardrail: keep R-002 at weight 0.3, so a busy clinic still shows as context when another rule fires. On v2, 2 of 20 decoys are still referred: a seasonal-layoff claim and a vacation-payout claim, not the busy clinic.
