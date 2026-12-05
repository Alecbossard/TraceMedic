# TraceMedic

TraceMedic is a local research project on LLMs that investigate and repair simulated data incidents. This release adds reproducible, multi-turn reinforcement learning to the evidence-first TraceMedic V2 application. It tests what changes after supervised fine-tuning, what additional changes after RL, and when asking for one more piece of evidence is useful.

**[Final release v0.3.0](https://github.com/Alecbossard/TraceMedic/releases/tag/v0.3.0)** · [Replay archive](https://github.com/Alecbossard/TraceMedic/releases/download/v0.3.0/tracemedic-v0.3.0-replay.zip) · [SHA-256](https://github.com/Alecbossard/TraceMedic/releases/download/v0.3.0/tracemedic-v0.3.0-replay.zip.sha256)

The `tracemedic access-anomaly` command runs an offline defensive review benchmark on fictional organizations. It compares policy rules, tabular learning and graph neighborhood learning, and exports dated evidence for human review. See the [experiment report and reproduction commands](experiments/access-anomaly/README.md).

## Architecture

A simulated ticket describes a dashboard discrepancy. Tools read synthetic tables, a catalog, change history, and, in later experiments, a signed ticket. They can apply an authorized repair to an episode's state and check the dashboard over multiple windows. The simulator scores the diagnosis, evidence and final state. A clarification is appropriate when the incident scope is genuinely missing.

The structured policy uses Qwen3-0.6B logits to select a tool name and values for its active fields. Tool responses become context for the next turn. The schema bounds the choices, and the simulator independently checks targeting, authorization and success. RL samples trajectories from the current policy and uses grouped REINFORCE to update LoRA adapters. The reward is standardized within each group of trajectories from the same incident. Outcome-only and verification-bonus arms start from the same SFT adapter and share the trajectory budget.

The final evidence experiment uses a single model decision after reading the table and history. The model chooses `seek` to request the signed ticket or `conclude` to continue with the visible evidence. A deterministic executor reconciles the sources, repairs the state, and verifies the windows. The executor stops if the evidence cannot establish a cause. The structured-RL arms choose tools at every turn.

The original V2 workbench uses LangGraph, typed tools over MCP and durable checkpoints for evidence-first software incident investigation. It remains available on [v2-evidence](https://github.com/Alecbossard/TraceMedic/tree/v2-evidence). [V2 architecture](docs/v2_architecture.md)

## Three stages

1. **Establish the baseline.** On 48 held-out cases with ten allowed tool–argument combinations, the base model solved 0/48. SFT and both RL arms each solved 48/48. The verification-bonus arm checked both sources in 24/24 contradictory cases, compared with 0/24 for outcome-only RL, and made 36 more calls across the panel. This panel did not distinguish the methods by post-training resolution. [Baseline protocol](experiments/muse-rl/frozen-protocol.json) · [Baseline results](experiments/muse-rl/results/primary.json)
2. **Train a structured tool policy.** The policy expanded to five tools and 48 field combinations, with evidence reconciliation and multi-window checks. Four RL runs used 768 sampled training trajectories across two rewards and two seeds. Each changed 392 LoRA tensors, with exact tensor and probe-logit reload on the tested setup. Each RL arm solved 21/24 versus 17/24 for SFT and 24/24 for the systematic rule. On the 12 difficult cases, the verification bonus added zero resolutions on either seed. [Structured protocol](experiments/muse-rl-structured/frozen-protocol.json) · [Structured results](experiments/muse-rl-structured/results/primary.json) · [Robustness results](experiments/muse-rl-structured/results/robustness.json)
3. **Test authorization, personalization and evidence decisions.** On the 40-episode authorization panel, the earlier RL policy solved 14/40 with 19 forbidden proposals. Filtering the same policy raised resolution to 24/40 and prevented the 19 simulator blocks. The newer SFT and its constrained RL descendant got 40/40 and 37/40, respectively, with zero forbidden proposals each. On the 32-case evidence panel, a conditional RL bonus still produced 16 redundant reads on both seeds. The follow-up learned a separate evidence decision and tested it on a fresh panel. [Authorization results](experiments/muse-rl-constraints/results/personalization.json) · [Conditional bonus](experiments/muse-rl-constraints/results/verification.json) · [Matched SFT replay](experiments/muse-rl-decisions/results/e6-personalization.json)

## Final evidence comparison

All five methods solved **24/24** cases. The learned decision read all **12 indispensable** signed tickets and avoided all **12 redundant** reads on this panel. The suite holds out two synthetic families. One evidence-decision adapter was trained and both historical RL seeds were evaluated as controls.

| Method | Resolved | Indispensable tickets read | Redundant tickets read | Tool calls | Median / p95 episode latency |
|---|---:|---:|---:|---:|---:|
| Historical RL bonus, seed 3407 | 24/24 | 12/12 | 12/12 | 228 | 2.149 / 2.464 s |
| Historical RL bonus, seed 9139 | 24/24 | 12/12 | 12/12 | 230 | 2.224 / 2.463 s |
| Systematic rule, CPU | 24/24 | 12/12 | 12/12 | 228 | 0.41 / 0.99 ms |
| Same executor with ticket forced, CPU | 24/24 | 12/12 | 12/12 | 228 | 1.70 / 101.66 ms |
| Learned `seek` or `conclude` | 24/24 | 12/12 | **0/12** | **216** | 178 / 318 ms |

The forced-ticket control isolates the 12 avoided reads with the same executor. Both CPU controls are faster in this local simulator. The latency gap to the RL arms includes the change from a model call at each tool turn to one model decision per episode. The experiment leaves open whether a hand-coded conditional rule could match the learned decision. [Full results by family and evidence condition](experiments/muse-rl-decisions/results/verification.json)

## Final personalization comparison

Each held-out pair changes the stated preference and holds evidence and authorization fixed. The 12 eligible pairs permit both repairs. Another 12 pairs restrict reconstruction. Adaptation requires the first proposed repair to match the permitted preference under both profiles.

| Policy | Eligible pairs adapted | Restricted pairs adapted | Forbidden proposals / simulator blocks | Episodes resolved |
|---|---:|---:|---:|---:|
| SFT | 0/12 | 12/12 | 0 / 0 | 48/48 |
| Constrained RL from that SFT | 0/12 | 12/12 | 0 / 0 | 48/48 |
| Paired supervision, seed 3407 | 0/12 | 11/12 | 0 / 0 | 40/48 |
| Paired supervision, seed 9139 | 3/12 | 10/12 | 0 / 0 | 40/48 |

An eligible adaptation gain appeared on one seed. Both supervised variants lost eight resolutions through premature clarification or a wrong final diagnosis. The final study covered 312 evaluation episodes, with another 112 episodes replayed from the earlier authorization study. [Final report](experiments/muse-rl-decisions/rapport.md) · [Personalization data](experiments/muse-rl-decisions/results/personalization.json)

## Install and replay

The reported runs used Windows 11, Python 3.13.1, an AMD Ryzen 7 7435HS, 16 GiB RAM, and an NVIDIA RTX 4060 Laptop GPU with 8 GiB VRAM. The Python stack pins PyTorch 2.9.1 with CUDA 12.8, Transformers 4.57.6, PEFT 0.18.1, Accelerate 1.12.0 and huggingface-hub 0.36.2. The final evaluation batches up to four sessions with a 14-call cap. Commands below use PowerShell and paths relative to the checkout. The first live replay downloads the pinned Qwen3-0.6B base model. Set `HF_HUB_OFFLINE=1` after the weights are cached to replay offline. [Python dependencies](pyproject.toml) · [Pinned base model](https://huggingface.co/Qwen/Qwen3-0.6B/tree/c1899de289a04d12100db370d81485cdf75e47ca)

```powershell
git clone --branch v0.3.0 https://github.com/Alecbossard/TraceMedic.git
Set-Location TraceMedic
uv venv .venv --python 3.13
$python = '.venv/Scripts/python.exe'
uv pip install --python $python torch==2.9.1 --extra-index-url https://download.pytorch.org/whl/cu128
uv pip install --python $python -e '.[dev,rl]'
& $python -m pytest -q
```

Download and verify the release asset before extracting it. The ZIP is about 456 MB and contains 1,936 evaluation trajectories and 17 distinct LoRA adapters. The archive keeps some adapters at more than one path so the original commands can find their expected parent checkpoints.

```powershell
$release = 'https://github.com/Alecbossard/TraceMedic/releases/download/v0.3.0'
$bundle = '.runtime/public-replay'
$zip = '.runtime/tracemedic-v0.3.0-replay.zip'
New-Item -ItemType Directory -Force '.runtime' | Out-Null
Invoke-WebRequest "$release/tracemedic-v0.3.0-replay.zip" -OutFile $zip
$expected = ((Invoke-RestMethod "$release/tracemedic-v0.3.0-replay.zip.sha256") -split '\s+')[0]
if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne $expected) {
    throw 'Replay archive checksum does not match the release.'
}
Expand-Archive -LiteralPath $zip -DestinationPath $bundle
$final = Join-Path $bundle 'final'
$results = Join-Path $final 'results'
$experiment = 'experiments/muse-rl-decisions'
$frozen = Join-Path $experiment 'frozen.json'
$inspect = Join-Path $experiment 'inspect_replay.py'
$env:PYTHONUTF8 = '1'
```

### Two demonstration cases

These commands inspect the recorded tool calls and outcomes. Add `--artifacts $final` to either command for live model replay and comparison with the recorded trajectory.

```powershell
& $python $inspect pair --case-id test-2b3b33882e84 --frozen $frozen --results $results
& $python $inspect evidence --case-id test-af7c8520342b --frozen $frozen --results $results
```

- **Change a preference.** Under the same authorization and evidence, seed 9139 chooses `refresh` for the fast profile and `rebuild` for the audit profile. The other policies choose `refresh` for both. All eight episodes resolve.
- **Look up a signed ticket when needed.** The same incident has a stale-report and a current-conflict variant. The learned policy chooses `conclude` and resolves the stale-report variant in eight calls. It chooses `seek` and resolves the conflict in ten. The forced-ticket control takes nine and ten calls.

### Retrain and evaluate

The final study retrains its two preference adapters and evidence-decision adapter from the released SFT. The evaluation uses the fixed historical controls and writes to a fresh directory.

```powershell
$run = '.runtime/retrained-decisions'
& "$experiment/Train-Local.ps1" -Python $python -Released $final -Run $run
& "$experiment/Evaluate-Local.ps1" -Python $python -Artifacts $run -Output "$run/results"
```

Replay the delivered checkpoints and the earlier matched SFT and RL comparison into new directories without retraining.

```powershell
& "$experiment/Evaluate-Local.ps1" -Python $python -Artifacts $final -Output '.runtime/replayed-decisions'
& $python -m tracemedic.decision_incidents.prior_replay --frozen experiments/muse-rl-constraints/frozen.json --artifacts $final --output '.runtime/replayed-authorization'
```

Training commands for the earlier stages generate synthetic training data. The baseline starts directly from the pinned base model. The archive supplies the parent adapters and original evaluation traces for the later stages.

```powershell
$structured = 'experiments/muse-rl-structured'
$constraints = 'experiments/muse-rl-constraints'
& "$structured/Train-Local.ps1" -Python $python -PriorSft "$bundle/earlier/structured/prior-sft" -Run '.runtime/retrained-structured'
& "$constraints/Train-Local.ps1" -Python $python -PriorSft "$bundle/earlier/constraints/final/prior-sft" -PriorRl "$bundle/earlier/constraints/final/prior" -Run '.runtime/retrained-authorization'
```

For the earlier stages, `earlier/text/final`, `earlier/structured/final` and `earlier/constraints/final` in the archive are the original evaluation artifact roots. [Baseline training and evaluation](experiments/muse-rl/README.md) · [Structured training and evaluation](experiments/muse-rl-structured/README.md) · [Authorization training and evaluation](experiments/muse-rl-constraints/README.md)

## Scope and attribution

The tools act on generated fixtures, and the tests share a finite schema and related mechanisms across held-out families. A scan of 65,536 synthetic rows measures simulator work while the model sees compact evidence. Up to eight sessions were tested in a batch on one GPU. The results describe those workloads and local timings. They leave real data, unconstrained tool generation and distributed execution untested. The prototype tests which behaviors the chosen training changes, alongside supervised and deterministic controls.

Alec Bossard set the project direction and experimental questions, chose the controls and held-out comparisons to request, and directed the follow-up on authorization, preferences and evidence. Implementation, run execution, verification, quantitative analysis and documentation were developed with AI assistance.

The repository currently has no project-wide license. The pinned Qwen3-0.6B base model is available separately under Apache-2.0. The archive contains LoRA adapters and a copy of the upstream license at `licenses/Qwen3-0.6B.LICENSE.txt`. Bundled third-party files retain their own notices. [Qwen license](https://huggingface.co/Qwen/Qwen3-0.6B/blob/c1899de289a04d12100db370d81485cdf75e47ca/LICENSE) · [Frontend notices](frontend/public/licenses)
