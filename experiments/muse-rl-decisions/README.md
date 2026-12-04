# TraceMedic — préférences appariées et décision de preuve

La branche part de `muse-rl-constraints` à `e6a4450`. Les cas,
le code et les résultats de cette expérience restent dans
`experiments/muse-rl-constraints`. La nouvelle évaluation et ses
traces portent leurs propres empreintes.

## Rejouer

L’archive de rejeu contient les sept adaptateurs et leurs manifestes
dans `final`, les traces de cette itération dans `final/results` et
les traces du rejeu de `e6a4450` dans `frozen-replay`. Les fichiers
`results/*.json` du dépôt fournissent les synthèses correspondantes.

Depuis la racine du worktree, avec Python 3.13 et un pilote NVIDIA
compatible CUDA 12.8.

```powershell
uv venv .venv --python 3.13
uv pip install --python .venv/Scripts/python.exe torch==2.9.1 --extra-index-url https://download.pytorch.org/whl/cu128
uv pip install --python .venv/Scripts/python.exe -e '.[dev,rl]'
$python = '.venv/Scripts/python.exe'
$experiment = 'experiments/muse-rl-decisions'
$bundle = '<dossier extrait de l’archive>'
$released = Join-Path $bundle 'final'
& $python -m tracemedic.decision_incidents.prior_replay --frozen experiments/muse-rl-constraints/frozen.json --artifacts $released --output '.runtime/muse-rl-decisions/replay-e6'
& "$experiment/Evaluate-Local.ps1" -Python $python -Artifacts $released -Output '.runtime/muse-rl-decisions/replay-new'
& $python -m pytest -q
```

La première commande utilise le fichier gelé original et les deux
adaptateurs publiés. Elle écrit les nouvelles traces ailleurs. La
seconde reprend le protocole de cette itération. Les poids publics
de Qwen3‑0.6B sont épinglés. Une fois les poids mis en cache,
`HF_HUB_OFFLINE=1` permet un rejeu hors ligne.

Pour réentraîner les adaptateurs de cette itération puis les évaluer.

```powershell
$retrain = '.runtime/muse-rl-decisions/retrain'
& "$experiment/Train-Local.ps1" -Python $python -Released $released -Run $retrain
& "$experiment/Evaluate-Local.ps1" -Python $python -Artifacts $retrain -Output "$retrain/results"
```

Le gel peut être reproduit en écrivant vers une nouvelle destination avec
`python -m tracemedic.decision_incidents.evaluation freeze --protocol <protocol.json> --output <frozen.json>`.
Pour recalculer une synthèse depuis les traces, utiliser
`python -m tracemedic.decision_incidents.evaluation summarize --frozen <frozen.json> --panel personalization|verification --output <racine des résultats>`.

## Lire les comparaisons

- Les deux adaptateurs de préférence partent du SFT de `e6a4450`.
  Ils apprennent la réparation préférée sur les mêmes paires, avec
  un ordre d’échantillonnage différent. Aucun filtre de réparation
  n’intervient dans ces comparaisons. Le simulateur journalise les refus.
- La porte de preuve prend une décision binaire à partir des réponses
  visibles de la table et de l’historique. Après la décision, un exécuteur
  déterministe rapproche les sources, applique la réparation autorisée
  et vérifie les fenêtres. L’ablation forcée utilise le même exécuteur
  et lit toujours le ticket. Les politiques RL livrées choisissent
  elles-mêmes tous leurs outils.
- Les mesures du banc incluent le coût des tours réellement exécutés.
  La porte utilise un seul passage modèle par cas éligible. Comparer
  sa latence à la règle CPU exige de tenir compte du passage modèle.

[Rapport court](rapport.md) · [Deux cas à valider soi-même](validation.md)
