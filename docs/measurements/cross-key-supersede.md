# T4.4 — cross-key supersession measurement

## Question

Can semantic similarity safely replace an active fact whose `(entity, key)` is
different? The measured policy was cosine ≥ 0.88 plus a confidence window of
−0.10. Labels mean **replace the old claim** versus **retain both claims**;
similar topic or wording alone does not count as replacement.

## Measurement method

- Fixture: `tests/fixtures/cross_key_supersede.json` — 10 hand-labeled
  cross-key cases (3 replacements, 7 coexist cases), including three
  compatible hard negatives, plus 3 controls for same-key correction,
  confidence gating, and namespace isolation.
- Harness: `scripts/conflict_eval.py`; runs the real `store_fact` path on an
  isolated temporary SQLite DB for each pair, with the requested embedder and
  production scoring text (`entity + key + value`). It reports actual write
  outcomes, candidate similarity, candidate-review coverage, and a threshold
  sweep. It never touches the configured/user DB.
- Labels are fixture expectations with written rationales, not judgments from
  the same embedding or another LLM. This is a challenge set, not a random sample
  and not a population estimate.
- Production detector snapshot before the policy change: 0 active candidate
  pairs at sim ≥ 0.85. Of 10 historical supersession edges, 4 were cross-key;
  inspection found 3 same-value duplicate records and 1 measurement update, with
  no obvious false supersession. This small history does not establish safety.

## Baseline result — ST, all-MiniLM-L6-v2, 384 dimensions

| Policy / signal | TP | FP | TN | FN | Precision | Recall | False-positive rate |
|---|---:|---:|---:|---:|---:|---:|---:|
| Write auto-supersede, sim ≥ 0.88 | 0 | 1 | 6 | 3 | 0% | 0% | 14.3% (1/7) |
| `doctor facts` candidate, sim ≥ 0.85 | 2 | 2 | 5 | 1 | 50% | 66.7% | 28.6% (2/7) |

The write-path false positive was **production vs staging** deployment guidance:
sim 0.9037, but both facts can be true. The 3 intended cross-key replacements
scored 0.8402, 0.8522, and 0.8587, all below the auto threshold. The control
cases passed 3/3.

Threshold sweep showed no useful operating point on this fixture:

| Similarity threshold | Recall | Precision | False-positive rate |
|---:|---:|---:|---:|
| 0.82 | 100% | 50% | 42.9% |
| 0.84 | 100% | 50% | 42.9% |
| 0.88 | 0% | 0% | 14.3% |
| 0.92 | 0% | undefined (no positive decisions) | 0% |

The hash fallback found none of the 3 positive cases at these thresholds. That is
expected: hash vectors are a lexical fallback, not a semantic conflict judge.

## Post-change check

After disabling cross-key automatic mutation, replay reports 0 cross-key
auto-supersedes; the same-key, confidence-window, and namespace controls still
pass 3/3. The `doctor facts` candidate signal remains available at sim ≥ 0.85;
it has 2/3 recall and 2/7 false candidates on this fixture, so it is a review
queue, not a verdict. No existing production facts were reactivated or rewritten.
After MCP reload, the live audit still had 0 active candidates at sim ≥ 0.85
(101 active, 10 historical superseded facts).

## Decision

Disabled automatic supersession for **different keys**. Similarity remains a
diagnostic candidate via `doctor facts`; both facts stay active until an owner
uses the explicit supersede verdict. Same-key corrections and procedure dedupe
are unchanged. This avoids an irreversible false replacement; it does not claim
that the candidate audit itself is a truth classifier.

## Limits and next gate

The fixture is deliberately adversarial but small (10 scored cases). We use it
to demonstrate a failure mode and guard against regressions—not to claim a
general precision estimate. Before reconsidering cross-key automatic writes,
expand to independently reviewed, held-out examples across namespaces, scopes,
conditional rules, corrections, duplicates, and compatible near-neighbors. Report
the denominator and an uncertainty bound for false supersessions; do not pick a
threshold by maximizing accuracy on this same fixture.

Reproduce:

```bash
AI_MEMORY_EMBED=st uv run python scripts/conflict_eval.py --embed st
AI_MEMORY_EMBED=hash uv run python scripts/conflict_eval.py --embed hash
```
