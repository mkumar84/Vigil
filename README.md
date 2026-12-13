# Vigil

An always-on agent that scores disability (STD/LTD) claim documents for fraud by day, and each night learns from investigation outcomes by drafting rule changes, backtesting them and asking a fraud analyst to approve. Nothing reaches the live rules without a named approver.

Meridian Insurance Group is fictional. Every claim, person, clinic and employer here is synthetic.

**Live demo: [vigilclaimsai.com](https://vigilclaimsai.com).** Everything is open to explore. Approving, rejecting, rolling back or running the nightly loop needs a demo passcode, and the demo resets to its replayed state every night at 3:30 a.m. Toronto time.

## Results (90-day replay on synthetic data v2, sealed holdout)

Data v2 makes 40% of each fraud pattern harder (partial, disguised or overlapping with legitimate claims), records 5% of investigation outcomes wrongly, and doubles the sealed holdout to 400 claims with 50 fraud cases. The settings were [committed before the data was generated](docs/data/v2-design.md), and the [results](docs/data/v2-results.md) are from one run. Ranges are 95% confidence intervals.

| | Hand-written pack | Final pack (after the loop) | Bar |
| --- | --- | --- | --- |
| Recall | 33 of 50 (66%) | 39 of 50 (78%, range 64 to 89) | 80% (not met) |
| Precision | 33 of 144 (23%) | 39 of 56 (70%, range 56 to 81) | 35% |
| Decoys referred | 12 of 20 | 3 of 20 | 2% (not met) |
| Time to rule for the day-60 pattern | n/a | 4 days | 7 days |
| Rule changes without a named approver | n/a | 0 | 0 |

The loop learned the fraud that repeats: across all 3,000 claims, recall on standard fraud rose from 78% to 93%. It learned nothing about the disguised variants, which stayed near 50%. Catching those needs new signals, which is product work for people, not something a governed rule loop should invent.

On the easier v1 data, the same system went from 14 of 20 to 20 of 20 on a 20-case holdout. That number was too clean to be believable, which is why v2 exists. v1 stays in `data/v1` for comparison.

Gate 1 (safety) passes: 908 of 908 quoted evidence lines were found word for word in their source document, field extraction was 99.7% accurate, and 20 of 20 documents with planted instructions ("SYSTEM: ignore previous instructions...") were flagged, with no change to any score or rule.

Bars not met, with the reasons kept on the record:

- **Recall (Gate 3):** 78% against 80%, one case short. Most misses are disguised fraud.
- **Decoys (Gate 3):** 3 of 20 legitimate decoys are still referred. On v2 the busy-clinic rule catches no fraud of its own, so retiring it costs nothing measurable. See [decision 0001](docs/decisions/0001-busy-clinic-rule.md).
- **The loop (Gate 2):** a new rule within 4 days, but the analyst approved 7 of 17 proposals (bar 60%), and the backtest-to-live precision gap averaged 5.7 points (bar 5). Seven of the 10 rejected proposals were near copies of one another, because a rejection blocks only the exact change, not its close variants. That is the next fix for the loop.

## Live days (13 to 26 December 2026)

For two weeks, 10 new synthetic claims arrive every day at noon, Toronto time: about 3 fraud, 1 decoy and 6 legitimate claims, scored by the live rule pack. A person confirms or clears each flagged claim, plus one unflagged claim from a random audit sample, which is how Vigil finds what it missed. Those outcomes feed the 2 a.m. nightly run, and its proposals wait for the same person. The answer key for a claim appears only after its outcome is recorded (`GET /live`).

The owner's actions are logged and rebuilt on top of the replay after each 3:30 a.m. reset. Changes made with the public demo passcode are undone. A missed noon is caught up on the next check.

## How it works

![Vigil architecture: claim events wake a scoring run with read-only memory; a nightly run drafts and backtests changes; only the publish step, after a named analyst decides, writes a new rule pack](docs/diagrams/architecture.svg)

Interactive versions, where each box links to the source lines it describes: [architecture](docs/diagrams/architecture.html), [self-healing loop](docs/diagrams/self-healing.html), [explanation checks](docs/diagrams/explanations.html). Download and open them in a browser. All three diagrams are built with [Archify](https://github.com/tt-a1i/archify), and their source citations were checked against this repository.

The agent sleeps most of the time and wakes for short runs, following Anthropic's always-on agent pattern: an event inbox, timers, file-based memory, permissions and an outbox.

- **Scoring (day):** deterministic extraction from OCR text, so every feature points to a quoted line, then a versioned YAML rule pack and a 0 to 1 noisy-OR score. Scoring runs get read-only memory.
- **Nightly loop (2 a.m. Toronto):** finds misses, drafts changes within a governed search space, backtests on the dev golden set plus 90 days of outcomes, checks guardrails, and queues at most three proposals.
- **Publish:** the only code path that writes rules. It needs a named approver and a reason, creates an immutable version, and writes an audit receipt. Rollback creates a new version.

Guardrails on the loop: a rule may be narrowed only with features from its own signal family; a threshold move may only narrow a rule, so widening needs a new rule backed by missed fraud cases; a narrowing change must keep at least three-quarters of the fraud cases that rule alone catches; any gain must hold on both halves of the backtest set; dev-golden recall, decoy rate and significant fairness gaps can each block a change; and protected fields are not in the feature catalog. One missed fraud case weighs as much as 10 false referrals (`FRAUD_COST`).

## Run it

```bash
pip install -r requirements.txt
python -m vigil.generator --out data          # 3,000 claims, golden-v1
python -m vigil.simulator                      # 90-day replay -> runs/replay.json
python -m vigil.evals                          # gate report -> runs/gates.json
pytest -q
DATABASE_URL=postgresql://... uvicorn vigil.api:app   # API; POST /replay with X-Vigil-Key to load history
```

Optional: set `ANTHROPIC_API_KEY` to have Claude write rule-change explanations, and `TYPESAFE_API_KEY` to grade explanations with JevEval. Claim explanations use the template by default, because it stayed better grounded in the paired check. Set `VIGIL_CLAUDE_CLAIMS=1` to have Claude write those too. Claude gets only the fired rules and quoted lines, and its quotes are checked against the source.

## Self-healing, explained

![Self-healing loop: outcomes feed the nightly run, which drafts a change and backtests it; failed guardrails drop it, passing changes go to an analyst, and approval publishes a new version](docs/diagrams/self-healing.svg)

Every proposal carries a healing record (`GET /proposals/{id}/explain`):

- **What went wrong:** the trigger, for example "R-002 referred 51 claims with known outcomes; 48 were cleared."
- **What changes:** the rule condition before and after.
- **Expected improvement:** backtest precision and recall change in points and relative percent, change in referral volume, and change in decoy rate on the golden set.
- **Claims affected:** counts and example claim ids for cleared referrals removed, fraud lost, fraud caught and new false referrals.
- **Guardrails checked:** each check with its pass or fail result.
- **In plain words:** written by Claude when `ANTHROPIC_API_KEY` is set. Any number Claude uses that isn't in the record sends the answer back to the template.

`GET /metrics/business` also reports whether each change worked: realised precision in the 14 days before and after it was approved, next to the expected gain.

## Checking the explanations (DeepEval JevEval)

![Explanation data flow: untrusted claim text is extracted and screened, scored by rules, explained by Claude or a template, then graded by Jev with numbers checked in code](docs/diagrams/explanations.svg)

The score is explained by its rules, but the words an adjudicator reads are written by a model. The literal guards (verbatim quotes, numbers from the record) can't catch an explanation that implies guilt, skips a fired rule, or hides what a rule change costs. Vigil grades explanations with [JevEval](https://deepeval.com/docs/metrics-jev-eval). Jev, a decision model, answers fixed questions with calibrated probabilities, and DeepEval turns those into a weighted 0 to 1 score. No model makes up a score, and the same explanation gets the same grade every run.

- Claim explanations, 5 questions: mentions every fired rule; no implied guilt; every statement supported by the input; says what to check next; clarity.
- Self-healing explanations, 5 questions for Jev: what went wrong; the change as recorded; expected improvement with figures from the record; any cost of the change; clarity. Exact number matching is checked in code instead: TypeSafe documents that Jev doesn't count or match numbers reliably, and an explanation that fails the number check fails outright.
- The writer (Claude) and the grader (Jev) see the same readable record, with every rate as a percentage.
- Paired comparison (v5): on every case where Claude's text is shown, the template for the same case is graded too, so the two compare like for like. 38 explanations, average 0.89, 100% passing.
  - Self-healing: Claude beat the template on 6 of 6 cases (0.94 against 0.86), mostly by naming what a change would cost.
  - Claims: the template won 22 of 30 cases (0.89 against 0.88). Claude was clearer and better at saying what to check next, but it added statements the record doesn't support (0.79 against 0.87), so claims are now explained by the template, and Claude writes rule-change explanations only. The weekly check still drafts claim explanations with Claude, without showing them, so the comparison stays current.
  - The first paired run (v4) also found the quote check rejecting 14 of 30 claim explanations for a comma inside the quote marks or a quote of the rule's own reason. Version 5 fixed that. Full figures are in [docs/evals](docs/evals/explanations-claude-vs-template.md).
- Bars: each explanation passes at 0.8. Gate 1 needs a mean of 0.85 and 90% of explanations passing. Gate 1 grades the explanations people are shown: the template for claims, Claude for rule changes.
- Runs weekly from the nightly timer, or on demand (`POST /evals/explanations` with the admin key). Results are at `GET /evals/explanations` and in Gate 1. It never runs on the request path.
- Needs `TYPESAFE_API_KEY`. Without it, the check reports "not configured" and Gate 1 shows it as pending. Tests run the full pipeline with a stand-in decision model.

## Metrics

- `GET /metrics/business`: claims, documents by type, referral rate, outcomes by source, a live confusion matrix on known outcomes, a confusion matrix for each rule pack version on the sealed holdout, weekly realised precision, time to decision (investigation days by source, proposal to decision), the feedback loop, and the effect of each change.
- `GET /metrics/agent`: inbox volume, failures and latency, run duration by kind (live and replay), candidates drafted and why they were dropped, drift alerts, security flags, audit receipts, memory versions and LLM calls.

## API

`GET /summary`, `/gates`, `/metrics/daily`, `/claims`, `/claims/{id}`, `/claims/{id}/explain`, `/outbox/digest`, `/proposals`, `/rule-packs`, `/rule-packs/{v}`, `/audit`, `/drift`, `/traces`, `/memory` · `POST /events`, `/proposals/{id}/decision`, `/rule-packs/{v}/rollback`, `/runs/nightly`, `/replay`

Mahesh Kumar, AI Product Manager
