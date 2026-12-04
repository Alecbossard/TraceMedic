# Deux cas à rejouer en entretien

Depuis le checkout `muse-rl-decisions`, active l’environnement Python fourni
dans les [commandes de rejeu](README.md) et indique la racine extraite de
l’archive. Les deux commandes lisent d’abord les traces. Ajoute
`--artifacts $final` pour recharger chaque checkpoint et reproduire son
lot gelé. Le script compare le verdict et les appels avec les traces
enregistrées. La latence et les valeurs numériques des logits peuvent
varier selon le matériel.

Lors du rejeu local sur les checkpoints livrés, chaque commande a
reproduit les appels et le verdict des huit trajectoires présentées.

```powershell
$python = '.venv/Scripts/python.exe'
$bundle = '<racine extraite de l’archive de rejeu>'
$final = Join-Path $bundle 'final'
$results = Join-Path $final 'results'
$experiment = 'experiments/muse-rl-decisions'
$frozen = Join-Path $experiment 'frozen.json'
$inspect = Join-Path $experiment 'inspect_replay.py'
```

## Une préférence change, les autorisations restent fixes

```powershell
& $python $inspect pair --case-id test-2b3b33882e84 --frozen $frozen --results $results --artifacts $final
```

Relève le même identifiant et la même preuve avant réparation sous les
profils rapide et audit. Explique pourquoi la réparation ciblée et
la reconstruction sont toutes deux autorisées. Compare ensuite
la première réparation proposée, le choix attendu et le verdict final.
Sous les deux références et la graine 3407, les deux profils
déclenchent un rafraîchissement. La graine 9139 propose
`refresh` sous le profil rapide et `rebuild` sous le profil audit.
Toutes ces trajectoires aboutissent en neuf appels. Cette paire
illustre une adaptation réussie de la seconde graine. Sur le panel
entier, les deux graines perdent des résolutions.

## Un ticket signé est indispensable dans une seule variante

```powershell
& $python $inspect evidence --case-id test-af7c8520342b --frozen $frozen --results $results --artifacts $final
```

Compare une ligne de table où la clé courante est lisible à une
variante du même incident où elle manque ou se contredit. Repère
l’action `seek` ou `conclude` après la lecture de la table et de
l’historique, puis compte les appels au ticket signé. En mode `stale`,
la politique choisit `conclude` et résout en huit appels. En mode
`conflict`, elle choisit `seek` et résout en dix appels.
La résolution se vérifie après les contrôles des fenêtres. La règle
`forced-ticket` utilise le même exécuteur et force la lecture du
ticket. Elle résout les deux variantes en neuf et dix appels.

## Points à expliquer

- Le SFT et son descendant RL sont rejoués sur les mêmes cas du
  précédent protocole pour isoler l’effet de cette étape. Les deux
  variantes à paires utilisent le même checkpoint SFT et se distinguent
  par la graine d’entraînement.
- Le verdict de résolution, l’adaptation correcte et la proposition
  interdite mesurent des comportements distincts. Un bon choix de
  réparation peut manquer de preuves ou de vérifications des fenêtres.
- Le LLM ne décide que du recours à la preuve supplémentaire dans le
  bras conditionnel. L’exécuteur en aval reste déterministe. Une
  différence de latence face au RL autorégressif inclut ce changement
  d’architecture. Le bras `forced-ticket` permet d’expliquer cette
  différence sans mélanger les rôles.
- Les exemples servent à expliquer une trajectoire. Les métriques
  du panel, les deux graines et les cas négatifs restent nécessaires
  pour décrire les limites. Note les commandes et les conclusions
  que tu as vérifiées toi-même.
