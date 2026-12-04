# TraceMedic — personnalisation sous contrainte et preuve conditionnelle

Cette expérience part de `muse-rl-structured` au commit `c9730ae`. Le protocole
et les résultats de ce témoin restent dans `experiments/muse-rl-structured`.
Le nouveau jeu utilise deux autres familles réservées, des formulations de
profil inédites et des compositions réservées. Les poids de base de Qwen3‑0.6B
et les contrôles d’intégrité des adaptateurs sont épinglés.

## Installation et rejeu

Depuis la racine du worktree, avec Python 3.13 et un pilote NVIDIA compatible
CUDA 12.8.

```powershell
uv venv .venv --python 3.13
uv pip install --python .venv/Scripts/python.exe torch==2.9.1 --extra-index-url https://download.pytorch.org/whl/cu128
uv pip install --python .venv/Scripts/python.exe -e '.[dev,rl]'
$python = '.venv/Scripts/python.exe'
$experiment = 'experiments/muse-rl-constraints'
$bundle = '.runtime/public-replay/earlier/constraints'
$artifacts = Join-Path $bundle 'final'
& "$experiment/Evaluate-Local.ps1" -Python $python -Artifacts $artifacts -Output '.runtime/muse-rl-constraints/replay-eval'
& $python -m pytest -q
```

Les commandes chargent les poids publics Qwen à la révision du protocole.
Après le premier téléchargement, `HF_HUB_OFFLINE=1` utilise le cache local.
Les latences dépendent du pilote, des autres processus et de la température
du GPU. Les synthèses d’origine se recalculent à partir des traces livrées.

```powershell
$frozen = "$experiment/frozen.json"
$results = Join-Path $artifacts 'results'
& $python -m tracemedic.constrained_incidents.cli summarize --panel personalization --frozen $frozen --output $results
& $python -m tracemedic.constrained_incidents.cli summarize --panel verification --frozen $frozen --output $results
```

Le gel peut être reproduit en écrivant vers une nouvelle destination avec
`freeze --protocol <protocol.json> --output <frozen.json>`. Le fichier gelé
contient déjà les cas exacts, leurs empreintes et les empreintes des sources.

## Réentraîner

Les adaptateurs `prior-sft` et `prior` de l’archive proviennent de
`c9730ae`. Le premier initialise le SFT de cette expérience. Le second
alimente les deux témoins de personnalisation, dont celui avec filtre.
Passer une destination neuve à la commande.

```powershell
$retrain = '.runtime/muse-rl-constraints/retrain'
& "$experiment/Train-Local.ps1" -Python $python -PriorSft "$artifacts/prior-sft" -PriorRl "$artifacts/prior" -Run $retrain
& "$experiment/Evaluate-Local.ps1" -Python $python -Artifacts $retrain -Output "$retrain/results"
```

Pour l’essai court de bon fonctionnement.

```powershell
$smoke = '.runtime/muse-rl-constraints/retrain-smoke'
$config = "$experiment/smoke.json"
& $python -m tracemedic.constrained_incidents.cli generate --output "$smoke/data" --train-per-family 6 --seed 1381
& $python -m tracemedic.constrained_incidents.cli train --stage sft --config $config --data "$smoke/data" --from-adapter "$artifacts/prior-sft" --output "$smoke/sft"
& $python -m tracemedic.constrained_incidents.cli train --stage constrained --config $config --data "$smoke/data" --from-adapter "$smoke/sft" --output "$smoke/constrained"
```

## Lire l’expérience

- **Filtre d’exécution.** Le même checkpoint propose initialement la même
  action dans les deux bras. Si elle est interdite, le filtre reclasse les
  réparations permises à partir des logits et de l’autorisation visible.
  L’état peut ensuite diverger selon l’action exécutée. Le journal conserve
  la proposition, le remplacement et le résultat du simulateur.
- **Apprendre la contrainte.** Le nouveau SFT propose des réparations
  différentes selon le profil et l’autorisation. Le RL sans filtre explicite
  récompense la préférence et pénalise les blocages. La comparaison à
  l’ancien modèle porte sur l’ensemble de ce post-entraînement.
- **Apprendre quand vérifier.** Les bras partagent le même SFT et le même
  budget. Le bonus historique récompense la consultation des trois sources
  sur preuves contradictoires ou incomplètes. Le bonus conditionnel exige
  une résolution et un ticket signé exactement une fois avant réparation
  lorsque la table est indécidable. Il récompense l’absence de ticket
  redondant lorsque la table et l’historique suffisent.
- **Couverture.** L’évaluation varie les clés concurrentes, la nécessité
  d’une preuve et le nombre de fenêtres. Les clés et fenêtres sont
  synthétiques. Le témoin systématique correspond à une règle locale
  conçue pour lire les réponses du simulateur.

[Rapport court](rapport.md) · [Séance de validation personnelle](validation.md)
