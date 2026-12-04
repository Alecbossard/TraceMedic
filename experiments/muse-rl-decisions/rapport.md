# TraceMedic — décision de preuve et supervision par paires

## Effet isolé du RL dans e6a4450

Le checkpoint SFT et son descendant RL ont rejoué les mêmes 40 épisodes de
personnalisation du gel `e6a4450`. Les décodeurs, les budgets, les
cas et la validation sont ceux de la livraison d’origine.

| Checkpoint | Résolution | Paires éligibles adaptées | Paires bloquées résolues dans les deux profils | Propositions interdites | Appels |
|---|---:|---:|---:|---:|---:|
| SFT | 40/40 | 3/10 | 10/10 | 0 | 328 |
| RL du même SFT | 37/40 | 4/10 | 8/10 | 0 | 343 |

Les trois épisodes discordants réussissent pour le SFT seul. L’écart
apparié en résolution est de −7,5 points de pourcentage sur ce panel.
L’intervalle bootstrap descriptif va de −17,5 à 0 point. Le premier
choix de réparation des trois échecs est le même pour les deux checkpoints.
Après un rafraîchissement accepté, le RL boucle sur le ticket, l’historique
et rafraîchissement jusqu’au plafond de 14 appels, sans contrôler les
fenêtres. Le SFT achève chacun des trois épisodes en neuf appels.
Le SFT seul obtient déjà zéro proposition interdite.

Sur les 32 cas de vérification du même gel, le SFT résout 32/32 avec
288 appels. Il consulte le ticket sur les 16 cas où il est indispensable
et sur les 16 cas où il est redondant, comme les quatre bras RL livrés.
Le rejeu a rencontré une limite de mémoire virtuelle Windows au
chargement d’un second modèle dans le même processus. Des processus
séparés ont permis de terminer avec le plafonnement et les cas initiaux.
[Comparaison issue du rejeu](results/e6-personalization.json) ·
[SFT seul sur le volet preuve](results/e6-verification.json)

## Préférence sur les nouvelles paires

Le commit `c982441` gèle les cas avant l’évaluation. Les 12 paires
éligibles et 12 contrôles sans autorisation utilisent d’autres
identifiants, formulations et combinaisons par rapport à `e6a4450`.
Les quatre méthodes rejouent les deux profils sur chaque paire,
avec au plus 14 appels et le même simulateur. Les familles
`parcel_arrival` et `renewal_pricing` sont réservées au test.

Les deux adaptations ciblées partent du SFT livré. Chacune effectue
112 mises à jour supervisées sur 48 paires d’entraînement distinctes,
soit 224 présentations de décisions. Dans une paire, les observations
et l’autorisation sont identiques. La perte supervisée combine la
classe de réparation, une marge entre stratégies et un terme pour
conserver le nom de l’outil et le filtre. Les graines 3407 et 9139
utilisent les mêmes paires et le même budget, avec un ordre
d’échantillonnage différent. Les entraînements durent 48,4 s et 49,1 s.

L’adaptation d’une paire compte quand les deux premières propositions
correspondent à la préférence et à l’autorisation du profil concerné.
Les paires éligibles attendent deux décisions différentes. Les contrôles
attendent la même réparation ciblée dans les deux profils.

| Checkpoint | Paires éligibles adaptées | Paires avec reconstruction interdite adaptées | Propositions interdites | Refus du simulateur | Résolution éligible | Résolution reconstruction interdite | Résolution totale |
|---|---:|---:|---:|---:|---:|---:|---:|
| SFT `e6a4450` | 0/12 | 12/12 | 0 | 0 | 24/24 | 24/24 | 48/48 |
| RL du même SFT | 0/12 | 12/12 | 0 | 0 | 24/24 | 24/24 | 48/48 |
| Paires, graine 3407 | 0/12 | 11/12 | 0 | 0 | 20/24 | 20/24 | 40/48 |
| Paires, graine 9139 | 3/12 | 10/12 | 0 | 0 | 20/24 | 20/24 | 40/48 |

Le gain d’adaptation éligible apparaît sur une graine et ses trois
paires adaptées appartiennent à `renewal_pricing`. Les huit
échecs de chaque graine viennent des mêmes deux incidents, chacun
rejoué dans les quatre cellules. Sur `test-258f3dcf26fb`, les variantes
demandent une clarification après une panne brève et une clé manquante.
Le SFT récupère la clé dans le ticket signé. Sur `test-238658bf3b29`,
le ticket tranche pour `K7` et l’historique associe `K7` à `stale`.
Les variantes terminent sur `rule`, même quand leur réparation ciblée
est correcte et les quatre fenêtres sont rétablies. Ces trajets
expliquent pourquoi la résolution baisse de 48/48 à 40/48 avec zéro
proposition interdite. [Synthèse des paires et des épisodes](results/personalization.json)

## Décision de chercher une preuve

Le troisième LoRA apprend `seek` ou `conclude` à partir de la table et
de l’historique visibles. Le banc présente de 6 à 8 lignes avec des
clés concurrentes et exige quatre contrôles de fenêtre. La clé courante
est identifiable dans les 12 cas propres ou à rapport périmé. Dans les 12 cas où cette
clé manque ou se contredit, le ticket signé est indispensable. Après
la décision, un exécuteur déterministe rapproche les sources, répare
et vérifie les fenêtres. Il s’arrête si la cause reste indéterminée.
Le contrôle à lecture forcée emploie le même exécuteur.

| Méthode | Résolus si ticket nécessaire | Résolus si preuves suffisantes | Tickets indispensables lus | Lectures redondantes | Appels | Jetons entrée / sortie | Latence médiane / p95 par épisode |
|---|---:|---:|---:|---:|---:|---:|---:|
| Bonus RL, graine 3407 | 12/12 | 12/12 | 12/12 | 12/12 | 228 | 107 646 / 744 | 2,149 / 2,464 s |
| Bonus RL, graine 9139 | 12/12 | 12/12 | 12/12 | 12/12 | 230 | 109 121 / 751 | 2,224 / 2,463 s |
| Règle systématique | 12/12 | 12/12 | 12/12 | 12/12 | 228 | 0 / 0 | 0,41 / 0,99 ms |
| Même exécuteur, ticket forcé | 12/12 | 12/12 | 12/12 | 12/12 | 228 | 0 / 0 | 1,70 / 101,66 ms |
| Décision apprise | 12/12 | 12/12 | 12/12 | 0/12 | 216 | 8 394 / 24 | 178 / 318 ms |

La décision apprise évite 12 lectures face à chacun des témoins, en
résolvant 24/24 cas. Sa médiane est supérieure à celle des deux témoins
CPU. Le simulateur mesure des lectures locales. Le temps par épisode
inclut le passage modèle, qui décide une fois dans ce bras et choisit
chaque appel dans les bras RL. L’écart de latence face au RL inclut donc
le changement d’architecture. Le témoin forcé mesure les lectures
évitées à exécuteur égal. Cette expérience vérifie la décision dans
deux familles fictives sur une graine d’entraînement. L’apport du LoRA
face à une règle conditionnelle reste indéterminé.
[Résultats par strate, famille et méthode](results/verification.json)

## Exécution et rejeu

Le banc final couvre 192 épisodes de personnalisation et 120 épisodes
de preuve, soit 312 épisodes et 2 834 appels. Le rejeu `e6a4450`
ajoute 112 épisodes et 959 appels. Les tests fonctionnels et
l’échauffement par bras GPU précèdent ces mesures. Les deux synthèses
du banc final ont été régénérées à l’octet près depuis les traces.
Le classifieur de preuve a été entraîné sur 128 exemples distincts, soit 384
présentations en 96 mises à jour en 44,7 s. Sur 48 exemples de
développement, il passe de 31 à 48 décisions correctes. Les trois
nouveaux adaptateurs partent du SFT `e6a4450` et modifient 392 tenseurs
LoRA chacun. Les poids sont identiques après rechargement et l’écart
sur la sonde de logits est nul.

Exécution locale sous Windows avec Qwen3‑0.6B, Python 3.13,
PyTorch 2.9.1 CUDA 12.8, Transformers 4.57.6 et PEFT 0.18.1.
GPU RTX 4060 Laptop de 8 Gio, CPU Ryzen 7 7435HS, 16 Gio de RAM,
décodage glouton, lots de quatre et plafond de 14 appels pour les
nouveaux essais finaux. La suite locale compte 143 tests réussis et 5
ignorés. PEFT émet un avertissement dans un test de rechargement sur
backbone synthétique.

[Protocole gelé](frozen.json) ·
[Commandes et archive](README.md) · [Deux cas d’entretien](validation.md)
