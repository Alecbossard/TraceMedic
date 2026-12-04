# TraceMedic et l’apprentissage par renforcement

L’expérience part de la branche livrée `v2-evidence` et réutilise ses contrats
`ModelAction`, `ToolResult`, `Evidence` et son journal d’événements. Les outils
interviennent uniquement sur les tables, le catalogue et l’historique générés par
le simulateur. Un épisode dispose de son propre état.

## Rejouer sur Windows

Depuis la racine du worktree, avec Python 3.13, `uv` et un pilote NVIDIA
compatible CUDA 12.8.

```powershell
uv venv .venv --python 3.13
uv pip install --python .venv/Scripts/python.exe torch==2.9.1 --extra-index-url https://download.pytorch.org/whl/cu128
uv pip install --python .venv/Scripts/python.exe -e '.[dev,rl]'
$python = '.venv/Scripts/python.exe'
$sftConfig = 'experiments/muse-rl/training-final-sft.json'
$config = 'experiments/muse-rl/training-final.json'
$run = '.runtime/muse-rl/replay'
& $python -m tracemedic.rl_incidents.cli generate --output "$run/data"
& $python -m tracemedic.rl_incidents.cli train --stage sft --config $sftConfig --data "$run/data" --output "$run/sft"
& $python -m tracemedic.rl_incidents.cli train --stage outcome --config $config --data "$run/data" --from-adapter "$run/sft" --output "$run/rl-outcome"
& $python -m tracemedic.rl_incidents.cli train --stage verify --config $config --data "$run/data" --from-adapter "$run/sft" --output "$run/rl-verify"
& $python -m tracemedic.rl_incidents.cli freeze --protocol experiments/muse-rl/protocol.json --output "$run/frozen-protocol.json"
& $python -m tracemedic.rl_incidents.cli evaluate --frozen "$run/frozen-protocol.json" --panel primary --artifacts $run --output "$run/results"
& $python -m tracemedic.rl_incidents.cli evaluate --frozen "$run/frozen-protocol.json" --panel personalization --artifacts $run --output "$run/results"
& $python -m tracemedic.rl_incidents.cli evaluate --frozen "$run/frozen-protocol.json" --panel robustness --artifacts $run --output "$run/results"
& $python -m pytest -q
```

Le premier chargement récupère la révision épinglée des poids publics de Qwen.
Après téléchargement, définir `HF_HUB_OFFLINE=1` dans l’environnement permet
d’utiliser le cache local. Trois dossiers d’adaptateurs contiennent chacun
`adapter_config.json`, `adapter_model.safetensors` et `checkpoint.json`. Un
rejeu peut utiliser ces dossiers existants en commençant par `evaluate`. Choisir
une nouvelle destination pour réentraîner. Sur un autre pilote ou matériel,
les logits et décisions proches d’une égalité peuvent varier.

Pour l’essai court, utiliser `training-smoke.json`, une nouvelle destination,
`generate --train-per-family 8 --dev-per-family 2` et les étapes `sft` puis
`outcome`. Le jeu d’essai court reste distinct des comparaisons finales.

## Décisions à expliquer

- **Unité de contrôle.** Le LLM produit un jeton de décision parmi les dix
  sérialisations autorisées. Le tableau de correspondance fixe fournit le nom
  et les arguments du tool call. Chaque observation revient dans le contexte du
  modèle, qui choisit de nouveau. La même grammaire complète est disponible
  avant chaque appel, y compris les actions que le simulateur peut rejeter.
- **Optimisation.** Le SFT minimise l’entropie croisée sur les décisions
  d’oracle. Le RL échantillonne des trajectoires dans l’environnement avec la
  politique courante. Il centre et standardise la récompense au sein d’un groupe
  de trajectoires du même incident, puis applique la perte REINFORCE aux
  log-probabilités des décisions sur ce groupe. Le crédit est moyenné par
  trajectoire et réparti sur ses décisions. Une récompense constante annule
  le gradient du groupe. PEFT applique LoRA aux projections de Qwen.
- **Contrôle expérimental.** Les deux branches RL chargent le même adaptateur
  SFT et utilisent le même ordre de scénarios, la même température, le même
  nombre de trajectoires et la même limite de tours. Le bonus peut augmenter le
  nombre de groupes avec un signal utile et, par conséquent, le nombre effectif
  de mises à jour. Le manifeste rend cette différence mesurable.
- **Deux vérifications.** Vérifier les sources récompense la lecture des deux
  sources discordantes et de l’historique avant la première tentative de
  réparation. Vérifier le résultat mesure ensuite le retour du tableau de bord
  à la valeur attendue dans les fenêtres requises. Une clarification justifiée
  clôt correctement un incident dont le périmètre manque.
- **Interprétation.** Les familles réservées changent le métier et le texte
  observé, sous un schéma d’outils et des mécanismes abstraits communs. Un
  résultat porte sur cette distribution synthétique et sur l’inférence à choix
  contraint. Le compteur d’entrée couvre le texte des observations fourni
  au LLM. Le compteur de sortie couvre les jetons de décision choisis par le
  modèle, à raison d’un jeton par appel.

Les interfaces consultées sont documentées par [TRL et OpenEnv](https://huggingface.co/docs/trl/en/openenv),
[le catalogue d’outils OpenEnv](https://huggingface.co/docs/openenv/tutorials/mcp-environment),
[PEFT LoRA](https://huggingface.co/docs/peft/main/package_reference/lora) et
[Qwen3‑0.6B](https://huggingface.co/Qwen/Qwen3-0.6B).

Les commandes de vérification des intégrations et du test natif TRL se trouvent
dans [Intégrations OpenEnv, TRL et PEFT](integrations.md).

Le [rapport expérimental](report.md) présente les résultats, les trajectoires
commentées et les conditions du rejeu.
