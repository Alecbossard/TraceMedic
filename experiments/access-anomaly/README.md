# Access anomaly detection

This offline TraceMedic experiment uses fictional access logs to evaluate a temporal knowledge graph, learned neighborhood aggregation and behavioral clustering. Every exported alert recommends human review. The evidence contract identifies the policy that applied, the observations behind a behavior cue and the times at which those facts were visible.

## Reproduce the run

Run these commands from the worktree root in PowerShell. Installation fetches Python packages. Generation, training, evaluation and the demo run locally on CPU without a model service or external data.

```powershell
uv venv .venv --python 3.13
$python = '.venv/Scripts/python.exe'
uv pip install --python $python -e '.[dev,access]' 'scipy==1.18.1' 'joblib==1.6.0' 'threadpoolctl==3.8.0'
$cli = '.venv/Scripts/tracemedic.exe'
$env:PYTHONHASHSEED = '0'
& $cli access-anomaly generate --seed 2026
& $cli access-anomaly train
& $cli access-anomaly benchmark
& $python -m pytest -q tests/test_access_anomaly.py
& $python -m pytest -q -rs
& $cli access-anomaly demo
```

Each command uses `.runtime/access-anomaly` by default. To run in a fresh directory, add `--run-dir .runtime/access-anomaly-replay` before each access subcommand. The model file is a Python pickle intended for reload from a run directory you generated locally.

- `dataset.json` contains the graph, evaluation labels, known identity profiles and organization settings.
- `model.pkl` stores the fitted CPU models. `protocol.json` records the validation sweep, frozen rates, seeds and data/model hashes.
- `results.json` contains per-organization and pooled metrics, bootstrap intervals, ranking hashes and leakage probes. `alerts.json` contains every distinct selected event and the queues that selected it. `review-samples.json` attaches evaluation labels to 12 sampled alert records. `demo.json` contains three inspected examples.

Published run outputs include the [frozen protocol](protocol.json), [held-out results](results.json) and [demo transcript](demo.json).

The published experiment and full-suite counts were recorded on the [original experiment branch](https://github.com/Alecbossard/TraceMedic/tree/access-anomaly-detection), based on `v0.3.0`.

## Protocol and implementation

Seed 2026 produced 8,643 events including warm-up and 5,710 scored events. The 10 training, four validation and eight test organizations contributed 2,094, 1,167 and 2,449 scored events. Their simulated time windows are disjoint and ordered train, validation, then test. The test organizations vary in role and resource structure, profile mix and staffing shifts. Their 2,449 scored events contain 136 policy violations, 270 authorized behavioral interventions, 135 ambiguous events and 1,908 ordinary events.

- **Temporal knowledge graph.** Identity, role, resource and event nodes have observation times. `ACTOR_OF`, `USES_ROLE` and `TARGETS` connect the access to its participants, and `HAS_ROLE`, `ALLOWS` and `DENIES` link membership and policy. The rule evaluates the latest applicable policy for that operation. Event history stops strictly before the access, including for simultaneous events. Incomplete or conflicting facts trigger the shared abstention gate. The generator retains scenario labels and identity profiles only for fitting and evaluation. Point-in-time feature extraction uses observed facts and a score window.
- **Detection.** The rules arm ranks verified denials first and scores authorized behavior by clock, resource-group and operation rarity. The tabular arm uses a class-balanced histogram gradient booster on 20 local attributes and personal history statistics. The graph arm applies a shared learned message function to typed actor, same-role peer and target-resource histories. It pools recent messages with a masked mean, fuses the result with center features and learns a 16-dimensional representation from the event-label objective. The ablation uses the same center features, architecture, seed and optimizer with the graph messages suppressed in training and inference. The learning methods use the evidence sufficiency gate and leave the exact policy decision to the dedicated rule.
- **Review policy.** Before test scoring, validation selected the smallest rate in 2%, 4%, 6% and 8% retaining at least 80% of the best mean validation recall across the four methods. Both families locked at 6%. The quota is rounded down with a minimum of one for each nonempty organization and family queue. All conclusive cases qualify for the policy queue. Verified allowed accesses qualify for the behavior queue. All methods use the same queue capacity and rank with a fixed hash tie-break. Precision and recall pool counts across organizations. The offline review queue closes after its observation window and uses precomputed event-time scores.
- **Clustering.** For each identity, the mean and standard deviation of its conclusive event vectors summarize observed activity. Standardization and K-means run separately within each held-out organization, with four clusters fixed from the training profile taxonomy. Five seeds measure ARI against the hidden profiles and pairwise ARI between seed assignments. Reported means weight organizations equally. The graph representation was trained for detection. Clustering receives observed vectors, and scoring uses the held-out profile labels.

## Held-out results

All four methods received **135 policy review slots** and **126 behavior review slots**. Precision and recall refer to the target family for each queue.

| Method | Policy TP | Policy precision | Policy recall | Behavior TP | Behavior precision | Behavior recall |
|---|---:|---:|---:|---:|---:|---:|
| Deterministic | 125 | 92.6% | 91.9% | 62 | 49.2% | 23.0% |
| Tabular | 21 | 15.6% | 15.4% | 82 | 65.1% | 30.4% |
| Learned graph | 25 | 18.5% | 18.4% | 49 | 38.9% | 18.1% |
| No-neighborhood ablation | 22 | 16.3% | 16.2% | 56 | 44.4% | 20.7% |

Deterministic policy verification found the most rule violations in all eight organizations. The learned graph found four additional violations overall versus tabular and improved precision by 3.0 percentage points, with a paired organization-bootstrap 95% interval of −3.4 to +9.3 points. Relative to the ablation its precision gain was 2.2 points, with an interval of −3.4 to +9.6. These intervals include zero.

The tabular model found more behavior anomalies in all eight organizations. The graph found nine behavior positives unique to its queue, while the tabular queue found 42 unique positives. The graph–tabular precision difference was −26.2 points (95% interval −33.1 to −18.1), and the recall difference was −12.2 points (−15.9 to −8.3). The graph–ablation behavior precision difference was −5.6 points (−12.6 to +1.5). Intervals use 2,000 paired resamples of the eight organizations with frozen models and budgets.

| Clustering input | Mean profile ARI | Mean seed stability ARI |
|---|---:|---:|
| Tabular activity features | 0.209 | 0.253 |
| Learned graph embeddings | 0.148 | 0.294 |

Across 125 test identities, the graph clusters were slightly more stable across seeds. Tabular clusters aligned more closely with the true profiles. The shared gate abstained on all **135 of 135** ambiguous events and on **0 of 2,314** conclusive events.

## Evidence checks

The benchmark verified dated, typed graph relations on 670 distinct alerts and exported 12 review samples. The relation checker resolves endpoints and enforces visibility and connectivity to the current access. An independent raw-log review recomputed the applicable permission and prior access counts for the three demo cases and three false positives.

| Case ID prefix | Manual finding |
|---|---|
| `c7b21407` | At 16:08 UTC, the recorded role was subject to a dated `DENIES` for the observed update. |
| `61433192` | The 02:06 UTC read was allowed. Zero of the actor's 33 earlier complete accesses fell within three clock hours. The graph behavior score was 0.974 with messages and 0.953 with them masked. |
| `db318c65` | The event lacked a `USES_ROLE` observation. The recommendation requests the missing fact before assigning a finding. |
| `3a62127c` | The policy allowed the read. The graph ranked it highly in the violation queue, with a score of 0.983. |
| `f3da5239` | The graph flagged an ordinary, authorized read. Seventeen of 23 prior complete accesses used the same resource group and 19 used the same operation. The behavior score went from 0.964 to 0.889 when neighbor messages were masked. |
| `e5638589` | The tabular model flagged an ordinary, authorized update. Zero of 11 previous accesses matched the clock window, showing how occasional legitimate activity can resemble a planted intervention. |

Eight regression tests cover data round-trip, organization and time isolation, ID renaming, independence from evaluation metadata, future/simultaneous event masking, dated policy revisions, evidence validity, abstention, review budgets and repeatable rankings. The full suite returned 130 passed and nine optional tests skipped. Two independently generated runs produced byte-identical data, protocol, results, alert evidence and demo output on the tested Python 3.13.1 Windows setup.

The identifier-only probe yielded average precision 0.054 for rule and 0.112 for behavior, against prevalences 0.056 and 0.110. A probe using only day since the score window opened, within-hour timestamp and event ordinal yielded 0.054 and 0.110. The probes and ID-renaming test check plausible generator shortcuts.

## Decisions and limits to discuss

- **Proof and ranking answer different questions.** The policy reason cites the current access, role membership and the active rule. A high statistical score prioritizes review. The exact-budget comparison can fill a rule queue with zero-score cases when an organization's observed violations fall below its quota. The alert retains its verified policy result.
- **Ablation and per-event masking test different properties.** The ablation retrains without any neighborhood input and compares held-out performance under the same budget. Per-event masking removes the messages from the fitted graph and measures score sensitivity. Sampled edges show where messages came from. The individual contribution of each historical access remains unidentified.
- **The synthetic mechanism defines the scope.** Behavior labels mark planted changes to time or resource group in a stream where ordinary activity can also be unusual. Recording gaps drive the measured abstention result. The classifier scores are class-weighted ranking values, the profile population is small, and only eight organizations inform the bootstrap. The study supports deterministic policy verification and tabular behavior ranking on this panel. Evidence footprints, complementary graph hits and cluster stability are separately measured results.
