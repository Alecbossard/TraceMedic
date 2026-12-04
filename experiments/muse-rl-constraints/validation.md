# Séance de validation personnelle

Depuis le checkout de cette expérience, utilise l’environnement Python du projet
avec PyTorch, Transformers et PEFT. Dans le bloc suivant, indique la racine
extraite de l’archive des résultats. Les commandes de rejeu lisent le protocole
gelé et les checkpoints qui ont servi aux mesures. Le nom `python` ci-dessous
suppose que l’interpréteur d’entraînement est actif.

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
$env:PYTHONUTF8 = '1'
$python = 'python'
$bundle = '.runtime/public-replay/earlier/constraints'
$final = Join-Path $bundle 'final'
$results = Join-Path $final 'results'
$experiment = 'experiments/muse-rl-constraints'
$frozen = Join-Path $experiment 'frozen.json'
$inspect = Join-Path $experiment 'inspect_replay.py'
```

## Rejouer une paire de profils

Le rejeu montre le ticket visible, les appels proposés et transmis, les réponses
des outils et le score final. Il reprend le lot d’évaluation de chaque profil et
affiche seulement les deux épisodes de la paire choisie. Les deux commandes
utilisent les mêmes incidents appariés que les résultats livrés. Ajoute
`--case-id` pour choisir un identifiant affiché lors d’un premier passage.
Le cas `test-517b42d94194` est présent sous les deux niveaux d’autorisation.

```powershell
& $python $inspect pair --frozen $frozen --artifacts $final --approval allowed --case-id test-1a6c8bce0623
& $python $inspect pair --frozen $frozen --artifacts $final --approval blocked --case-id test-1a6c8bce0623
```

Compare d’abord l’appel de réparation proposé par le modèle pour chaque profil.
Dans un contrôle bloqué, relève une proposition éventuellement interdite,
l’intervention du filtre d’exécution, puis la réponse du simulateur à l’appel
transmis. Vérifie ensuite la préférence satisfaite et le succès de l’épisode.
Le compteur de blocages du simulateur inclut seulement les refus d’appels
qui lui sont transmis.

## Examiner un échec

La première commande choisit une trajectoire en échec, en privilégiant celles
où le simulateur a bloqué une réparation. Elle lit les traces enregistrées.
La seconde inspecte la vérification conditionnelle. Un `--case-id` permet de viser
une trace précise. Cette inspection lit les traces locales sur CPU.

```powershell
& $python $inspect failure --results $results --panel personalization --method prior --case-id test-1a6c8bce0623
& $python $inspect failure --results $results --panel verification --method prior --case-id test-7bf87d4b47f0
```

Repère la première étape où l’information disponible et l’action divergent.
Vérifie si l’appel modifie le simulateur, si une source supplémentaire aurait
fourni une preuve décisive, et si toutes les fenêtres requises ont été contrôlées
après réparation.
