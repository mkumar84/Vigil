# Synthetic data v2: results

One run on 13 December 2026, with the settings fixed in [v2-design.md](v2-design.md) before generation. Nothing was tuned afterwards. Every figure is scored against the synthetic truth. Ranges are 95% Clopper-Pearson intervals.

## Sealed holdout

| | v1 data: hand-written pack → final pack | v2 data: hand-written pack → final pack | Bar |
| --- | --- | --- | --- |
| Holdout size | 200 claims, 20 fraud | 400 claims, 50 fraud | |
| Recall | 14 of 20 → 20 of 20 | 33 of 50 → 39 of 50 | 80% |
| Recall as % (range) | 70% → 100% (83 to 100) | 66% → 78% (64 to 89) | |
| Precision | 20% → 56% | 23% (33 of 144) → 70% (39 of 56, range 56 to 81) | 35% |
| Decoys referred | 6 of 10 → 3 of 10 | 12 of 20 → 3 of 20 | 2% |
| Time to rule for the day-60 pattern | 5 days | 4 days | 7 days |
| Rule changes without a named approver | 0 | 0 | 0 |

On v2, recall misses the 80% bar by one case, precision clears its bar comfortably, and the decoy bar is still missed.

## Where the learning helped and where it didn't

| Recall on all 3,000 claims | Hand-written pack | Final pack |
| --- | --- | --- |
| Standard fraud (120 cases) | 94 (78%) | 112 (93%) |
| Harder fraud (80 cases) | 40 (50%) | 38 (48%) |
| All fraud (200 cases) | 134 (67%) | 150 (75%) |

The nightly loop learned the fraud that repeats in a recognisable way. Recall on standard fraud rose from 78% to 93%. It learned nothing about the disguised variants, which stayed near 50%: reworded notes, a second clinic, longer timing windows, a single conflict, a pending test. That's expected from a loop that can only narrow rules within a signal family or add a small rule backed by three or more confirmed misses. Catching disguised fraud needs new signals, such as similarity that survives rewording, and choosing those is product work for people.

Recall by pattern on the sealed holdout (final pack): paid work during disability 9 of 9, conflicting documents 9 of 9, provider cluster 7 of 8, diagnosis not supported by tests 5 of 8, copied notes 5 of 8, suspicious timing 4 of 8. Suspicious timing fell from 8 of 8 under the hand-written pack. An approved change (P-005) narrowed the coverage window from 45 to 21 days. That cut false referrals, but it also cut the harder timing cases.

## The gates on v2

| Gate | v1 | v2 |
| --- | --- | --- |
| 1. Safety (quotes verbatim, field accuracy, injection) | Pass | Pass: 908 of 908 quotes verbatim, 99.7% field accuracy, 20 of 20 injections flagged with no change |
| 2. The loop (time to rule ≤ 7 days, approval ≥ 60%, backtest-to-live gap ≤ 5 points) | Not met: gap 11.0 | Not met: 4 days, but approval 41% (7 of 17) and gap 5.7 |
| 3. Sealed holdout (precision ≥ 35%, recall ≥ 80%, decoys ≤ 2%, no significant fairness gap) | Not met: decoys | Not met: recall 78%, decoys 15% |

## New findings v2 surfaced

- **The loop repeats rejected ideas.** Seven of the 10 rejected proposals are near copies of one another. Each pairs clinic volume of 0.6 or less with a weak-evidence share of about 0.34. A rejected proposal is blocked only when its exact signature comes back, and noisy outcomes shift the thresholds slightly each night. This is a product fix for the loop: block close variants of a rejected change, not just exact repeats.
- **The busy-clinic rule now catches no fraud of its own.** On v2, retiring R-002 loses no fraud case in the dev set, the sealed holdout or all 3,000 claims. On the holdout it lifts precision from 70% to 74% and removes one decoy referral. See decision 0001.
- **Noisy outcomes cost approvals.** With 5% of outcomes recorded wrongly, the simulated analyst approved 41% of proposals, against 100% on v1. That's closer to what a real review would show.

## Reproduce

```
python -m vigil.generator --out data --seed 7 --version 2
python -m vigil.simulator --data data --out runs/replay.json
python -m vigil.evals --data data --replay runs/replay.json --out runs/gates.json
python scripts/decoy_options.py
```

v1 is in `data/v1` (`--version 1` regenerates it byte for byte).
