# Synthetic data v2: design, fixed before the run

Written and committed on 13 December 2026, before v2 was generated or replayed. The settings below were not tuned afterwards. Whatever results v2 produces are published as they come out, next to v1.

## Why v2

On v1, recall on the sealed holdout went from 14 of 20 to 20 of 20 fraud cases. Two things made that look better than it should:

- **The fraud was too clean.** I planted every pattern with strong, separate signals, and the rules learned exactly those signals. Real fraud is often partial, disguised, or overlaps with legitimate claims.
- **The sample was too small.** With 20 fraud cases, 20 of 20 has a 95% confidence range of 83% to 100%.

v2 makes the fraud harder in ways investigators describe, and makes the holdout big enough to measure.

## What changes

v1 is kept as it was. v2 changes only the following. The share of harder fraud is set at 40% of each pattern, a round figure chosen for plausibility, not to reach any result.

| Pattern | v1 | v2, for 40% of cases | Why it is realistic |
| --- | --- | --- | --- |
| Copied physician notes | The same narrative, word for word | About half the sentences reworded or replaced, so the notes are only partly similar | Fraud rings edit templates once a copy is spotted |
| Provider cluster | One clinic, weak evidence 85% of the time | A second clinic shares the work, with weak evidence 50% of the time | Rings spread claims to stay under volume thresholds |
| Suspicious timing | Disability starts within 28 days of coverage or within 12 days of a layoff notice | Within 30 to 45 days of coverage, or 13 to 25 days of a notice, with weak evidence 40% of the time | Experienced claimants wait out obvious windows |
| Diagnosis not supported by tests | Test result normal or missing | Test ordered, result pending | A pending result can't contradict the diagnosis yet |
| Conflicting documents | Two conflicts (dates, employer or signature) | One conflict | A single inconsistency is common, and is also common in honest paperwork |
| Paid work during disability | 8 to 18 paid days | 6 to 11 paid days | Partial work is easier to hide, and it overlaps the vacation-payout decoys at the low end |

Two further changes:

- **Imperfect investigators.** Each referral or audit outcome is recorded wrongly with a probability of 5% (fraud recorded as cleared, or the reverse). Employer reports and tips stay correct. The learning loop sees these noisy outcomes. Every metric is still scored against the synthetic truth.
- **A bigger sealed holdout.** It goes from 200 claims (20 fraud, 10 decoys) to 400 claims (50 fraud, 20 decoys), drawn from all 90 days and stratified by pattern. The dev golden set is unchanged: 400 claims from days 0 to 59, with 40 fraud and 20 decoys.

## What stays the same

- 3,000 claims over 90 days, the same six patterns in the same numbers, and the same decoys, clinics, employers, starting rule pack, learning loop, guardrails and bars.
- The seeds: generator 7 and replay 11.
- Live days: today's batch (13 December) was created on v1 and is stored as it was. From 14 December, each day's 10 claims are drawn with the v2 settings, and the stored cases are never regenerated.

## How results are reported

- Recall and precision appear as counts with 95% confidence ranges (Clopper-Pearson), not as bare percentages.
- Every v2 result is shown next to v1.
- If v2 misses a bar that v1 met, that is reported, not fixed by changing the data.
