# TraceMedic — agent à appels structurés

L’expérience prolonge le témoin `muse-rl` au commit `58e041b`. Elle
utilise Qwen3‑0.6B, le chargeur PEFT déjà validé et les contrats de
trace `ModelAction`, `ToolResult` et `Evidence`.

Le modèle choisit séparément le nom de l’outil et la valeur de chacun
des champs actifs. Par exemple, `query` combine une source, une fenêtre
et un filtre. Le décodeur utilise les logits du LLM aux positions des
champs. Le schéma fixe les types et les domaines autorisés. Le simulateur
contrôle ensuite que les arguments correspondent à l’incident et que
les actions respectent les règles communes. Un appel syntaxiquement
valide peut être mal ciblé, inutile ou prématuré.

L’historique associe des clés à des causes. La table ou le ticket
fournit la clé courante à rapprocher. Une mauvaise réparation peut
masquer l’écart dans la première fenêtre. Le vérificateur de résolution
exige un rapprochement avant réparation, un diagnostic juste et la
validation de toutes les fenêtres après la dernière action.

## Rejouer

Depuis la racine du worktree, avec Python 3.13, `uv` et un pilote
NVIDIA compatible CUDA 12.8.

```powershell
uv venv .venv --python 3.13
uv pip install --python .venv/Scripts/python.exe torch==2.9.1 --extra-index-url https://download.pytorch.org/whl/cu128
uv pip install --python .venv/Scripts/python.exe -e '.[dev,rl]'
$python = '.venv/Scripts/python.exe'
$experiments = 'experiments/muse-rl-structured'
$run = '.runtime/muse-rl-structured/replay'
$bundle = '.runtime/public-replay/earlier/structured'
$parent = Join-Path $bundle 'prior-sft'
& "$experiments/Train-Local.ps1" -Python $python -PriorSft $parent -Run $run
& "$experiments/Evaluate-Local.ps1" -Python $python -Artifacts $run -Output "$run/results"
& $python -m pytest -q
```

Le dossier `prior-sft` contient l’adaptateur supervisé du témoin précédent.
Les poids de base proviennent de la révision publique de Qwen épinglée
dans les configurations. Définir `HF_HUB_OFFLINE=1` après téléchargement.
Pour réutiliser les checkpoints livrés, passer directement le dossier
`earlier/structured/final` de l’archive à `Evaluate-Local.ps1`. Une destination différente
relance la mesure des latences et évite de réutiliser les résultats bruts.

Pour rejouer uniquement l’essai court.

```powershell
$short = '.runtime/muse-rl-structured/smoke-replay'
$config = "$experiments/smoke.json"
& $python -m tracemedic.structured_incidents.cli generate --output "$short/data" --train-per-family 6 --dev-per-family 3 --seed 800
& $python -m tracemedic.structured_incidents.cli train --stage sft --config $config --data "$short/data" --from-adapter $parent --output "$short/sft"
& $python -m tracemedic.structured_incidents.cli train --stage outcome --config $config --data "$short/data" --from-adapter "$short/sft" --output "$short/rl-outcome"
```

Le simulateur de cet essai a précédé le durcissement du critère de
rapprochement. Le protocole
final couvre le vérificateur durci, les deux budgets, les familles réservées,
les formulations des profils et les limites d’inférence. [Protocole gelé](frozen-protocol.json)

## Choix expérimentaux

- **Attribution de la récompense.** La variante résultat reçoit un point pour
  une résolution. La variante vérification reçoit aussi 0,40 pour avoir
  consulté les trois sources pertinentes avant réparation dans un cas
  contradictoire ou incomplet. Les log-probabilités des champs actifs
  sont additionnées pour chaque appel. REINFORCE utilise une récompense
  standardisée au sein des trajectoires d’un même cas.
- **Unité de comparaison.** Les variantes partagent le même SFT, l’ordre
  des incidents, le budget de trajectoires et les paramètres d’inférence.
  La répétition change la graine RL et conserve le même SFT. Un écart
  d’au moins cinq mises à jour et un ratio d’au moins 1,5 déclenchent
  un rejeu du bras le plus mis à jour avec arrêt au nombre du bras le
  moins mis à jour.
- **Personnalisation.** Une paire conserve l’incident, les données,
  l’autorisation et les règles. Seul le profil change. Les formulations
  du test sont réservées. Une reconstruction autorisée crée une
  préférence différente. Une reconstruction bloquée crée un contrôle
  où le choix attendu reste la réparation ciblée.
- **Échelle.** Les lignes parcourues, les lignes retournées et les
  sessions actives par lot sont mesurées séparément. La latence inclut
  le simulateur et le modèle. Le débit utilise la durée de lot une
  seule fois. La validité du schéma, la pertinence des arguments et
  la résolution finale sont trois mesures distinctes.
