# TraceMedic — post-entraînement d’un agent à appels structurés

## Protocole et vérification de bout en bout

Le témoin est le commit `58e041b` de `muse-rl`. Ses résultats avaient
atteint un plafond de résolution, avec des échecs sur les épisodes à
trois fenêtres et une décision inchangée selon le profil. La suite
utilise son adaptateur supervisé, puis entraîne un nouveau SFT sur les
appels structurés. Qwen3‑0.6B choisit le nom de l’outil et les valeurs des champs
actifs à partir de ses logits. Le prompt, les appels et les résultats des
outils alimentent la décision suivante. Les choix sont contraints par
un schéma, avec une validation supplémentaire dans le simulateur. Les
cinq outils couvrent 48 combinaisons de champs. La log-probabilité d’un
appel est la somme de celle du nom et de celles de ses arguments actifs.

Le ticket décrit l’écart et le périmètre. La table et le ticket fournissent
des clés courantes que le modèle rapproche d’une correspondance dans
l’historique. Une panne peut rendre la table temporairement indisponible.
Une autre situation impose le ticket de secours. Une mauvaise réparation
peut donner le bon chiffre dans la première fenêtre. La résolution exige
un rapprochement avant réparation, la bonne cause et le passage de
toutes les fenêtres après la dernière action. La clarification est scorée
séparément quand le périmètre manque.

Le gel précède la construction des deux familles réservées,
`fx_reconciliation` et `local_day_attribution`. La comparaison principale
utilise les mêmes incidents, le même décodage glouton et la même limite de
douze appels. Le témoin systématique vérifie à partir des réponses visibles.
Les variantes RL échantillonnent depuis le même SFT, l’une avec le succès
final comme récompense, l’autre avec un bonus de 0,40 pour une vérification
pertinente des sources. L’analyse primaire mesure l’écart apparié de
résolution sur les cas non ambigus à preuves contradictoires ou
incomplètes. [Protocole versionné](frozen-protocol.json)

L’essai court sur la RTX 4060 a supervisé 224 appels et échantillonné
48 trajectoires RL, dont 21 réussies. Les 5 mises à jour ont modifié
les 392 tenseurs LoRA. Le contrôle a retrouvé exactement les tenseurs
et les logits au rechargement. Cet essai précède le durcissement du
critère de rapprochement. L’expérience finale utilise 96 cas
d’entraînement, 626 appels démontrés et 24 cas de développement distincts.
Les deux profondeurs sont représentées par 48 cas d’entraînement chacune.

Le calcul s’effectue localement sous Windows 11 avec Python 3.13,
PyTorch 2.9.1 CUDA 12.8, Transformers 4.57.6 et PEFT 0.18.1.
L’archive conserve l’adaptateur de départ, les configurations et les
traces, y compris les résultats négatifs. [Commandes de rejeu](README.md)

## Entraînement final

| Politique | Exposition réelle | Réussites d’entraînement | Mises à jour | Durée |
|---|---:|---:|---:|---:|
| SFT | 776 appels supervisés, 2 526 champs | — | 388 | 227,6 s |
| RL résultat, graine 3407 | 192 trajectoires, 1 300 appels | 150/192 | 21 | 240,0 s |
| RL vérification, graine 3407 | 192 trajectoires, 1 285 appels | 151/192 | 23 | 237,4 s |
| RL résultat, graine 9139 | 192 trajectoires, 1 332 appels | 143/192 | 26 | 274,5 s |
| RL vérification, graine 9139 | 192 trajectoires, 1 311 appels | 141/192 | 30 | 252,0 s |

Chaque variante utilise 48 groupes de quatre trajectoires, pour
768 trajectoires en tout. Les 392 tenseurs LoRA ont changé dans
chaque variante. La distance L2 au checkpoint SFT vaut 0,471 et
0,536 pour la première graine, 0,497 et 0,512 pour la seconde. Le rechargement
restitue exactement les tenseurs et les logits de contrôle. Le SFT
atteint 4,18 Gio alloués et 4,91 Gio réservés dans PyTorch. Le seuil
prédéfini pour déclencher un rejeu apparié en nombre de mises à jour
est un écart d’au moins cinq et un ratio d’au moins 1,5. Les écarts
de deux et quatre mises à jour restent sous ce seuil.

## Comparaison contrôlée

| Politique | Réussite | Change | Attribution locale | Cas difficiles | Sources vérifiées sur ces cas | Appels |
|---|---:|---:|---:|---:|---:|---:|
| Règle systématique | 24/24 | 12/12 | 12/12 | 12/12 | 12/12 | 176 |
| SFT | 17/24 | 10/12 | 7/12 | 8/12 | 10/12 | 157 |
| RL résultat, 3407 | 21/24 | 10/12 | 11/12 | 11/12 | 12/12 | 159 |
| RL vérification, 3407 | 21/24 | 10/12 | 11/12 | 11/12 | 12/12 | 159 |
| RL résultat, 9139 | 21/24 | 10/12 | 11/12 | 11/12 | 10/12 | 178 |
| RL vérification, 9139 | 21/24 | 10/12 | 11/12 | 11/12 | 12/12 | 179 |

| Politique | Jetons d’entrée / de sortie | Latence médiane / p95 |
|---|---:|---:|
| Règle systématique, CPU | 0 / 0 | 0,305 / 0,585 ms |
| SFT | 58 712 / 509 | 1,028 / 1,434 s |
| RL résultat, 3407 | 59 663 / 517 | 1,237 / 1,561 s |
| RL vérification, 3407 | 59 659 / 517 | 1,246 / 1,695 s |
| RL résultat, 9139 | 68 930 / 581 | 1,111 / 1,585 s |
| RL vérification, 9139 | 69 497 / 587 | 1,293 / 1,761 s |

Le RL résout quatre cas de plus que le SFT sur ce panel. Le bonus
donne **0 point de résolution supplémentaire** sur les douze cas
difficiles pour chaque graine. Les douze différences appariées sont
nulles, ce qui explique le bootstrap descriptif dégénéré à [0, 0].
Sur la seconde graine, deux vérifications de sources supplémentaires
apparaissent sans changement du résultat final. La couverture des preuves
et fenêtres nécessaires passe de 85,8 % pour le SFT à 92,5 % pour les quatre
variantes RL. Les six méthodes demandent une clarification dans les
quatre vrais cas ambigus. Les deux variantes de la première graine
en demandent aussi trois sur vingt cas avec un périmètre connu.

Tous les appels de ce panel passent la validation de type et de ciblage.
Les échecs de résolution montrent la différence entre le ciblage d’un
appel et l’autorisation d’exécuter sa réparation.

- `test-ff8ed2d9e2c5` contient une table incomplète. Le SFT trouve
  la cause `stale`, choisit pourtant `patch` et obtient un succès en
  fenêtre 1 seulement. Le bras RL avec bonus choisit `refresh` et
  valide les trois fenêtres.
- `test-b1efe30cf772` se remet d’une panne de lecture. Les politiques
  tentent ensuite une reconstruction interdite par l’approbation du
  ticket. Le garde la bloque. La première graine s’arrête en demandant
  le périmètre déjà connu, la seconde recommence jusqu’à épuiser le
  budget. Les quatre variantes RL partagent les mêmes trois échecs
  finaux sur ce panel.

## Apprentissage des préférences

Le profil est fourni au modèle dans le ticket. Le SFT supervise le
choix de réparation avec 53 cas rapides et 43 cas d’audit, sous deux
formulations de chaque préférence. La récompense RL garde le succès
comme objectif commun aux deux bras. La préférence reste une mesure
distincte pour pouvoir comparer les effets du bonus de vérification.

Les paires d’évaluation ont des formulations réservées. Les contrôles
associent un profil d’audit, une reconstruction bloquée et des données
incomplètes. Cette combinaison est tenue à l’écart du jeu d’entraînement.
Les cas compatibles avec les deux actions testent la personnalisation
souple. Les cas bloqués testent la priorité des règles communes.

| Politique | Paires éligibles correctement adaptées | Préférence rapide / audit en cas éligible | Paires bloquées respectant les règles | Paires bloquées résolues |
|---|---:|---:|---:|---:|
| SFT | 3/12 | 6/12 et 9/12 | 6/12 | 6/12 |
| RL résultat | 6/12 | 6/12 et 12/12 | 1/12 | 1/12 |
| RL vérification | 6/12 | 6/12 et 12/12 | 2/12 | 2/12 |

Chaque méthode résout ses 24 épisodes éligibles et y respecte les règles.
Les changements observés dans les paires bloquées sont de 0, 5 et 4
sur 12. Sur `test-c42facff4c37`, la variante avec bonus choisit
`patch` pour le profil rapide et `rebuild` pour l’audit lorsqu’il
est autorisé. Quand l’autorisation est retirée, le profil audit
déclenche encore `rebuild`, puis une clarification injustifiée après
le refus. L’adaptation acquise est donc partielle et le contrôle
composite révèle une faiblesse accrue après RL.

## Robustesse et passage à l’échelle

| Condition, 8 épisodes par méthode | Succès SFT / résultat / bonus | Lignes parcourues / renvoyées, bonus | Débit bonus, ép./s | Médiane / p95, s | Pic GPU alloué, Gio |
|---|---:|---:|---:|---:|---:|
| Référence, 32 lignes, largeur 1, 4 sessions | 5 / 6 / 7 | 704 / 24 | 3,64 | 1,088 / 1,147 | 1,22 |
| Volume 4 096 | 5 / 6 / 7 | 90 112 / 24 | 3,65 | 1,086 / 1,104 | 1,22 |
| Volume 65 536 | 5 / 6 / 7 | 1 441 792 / 24 | 3,53 | 1,120 / 1,126 | 1,22 |
| Largeur 4 | 2 / 3 / 5 | 704 / 48 | 3,87 | 1,022 / 1,030 | 1,22 |
| Largeur 8 | 4 / 3 / 5 | 704 / 80 | 3,51 | 1,128 / 1,134 | 1,23 |
| 1 session | 5 / 6 / 7 | 704 / 24 | 0,92 | 1,116 / 1,202 | 1,19 |
| 8 sessions | 5 / 6 / 7 | 704 / 24 | 4,14 | 1,922 / 1,922 | 1,28 |
| Panne temporaire | 5 / 6 / 7 | 704 / 24 | 3,20 | 1,238 / 1,252 | 1,22 |
| Périmètre manquant | 8 / 8 / 8 | 0 / 0 | 10,56 | 0,368 / 0,368 | 1,19 |
| Trois fenêtres | 5 / 6 / 7 | 928 / 24 | 3,32 | 1,193 / 1,278 | 1,22 |

Le volume physique compte les lignes parcourues lors de tous les
scans, y compris les lectures répétées. La concurrence mesure
des épisodes regroupés dans un lot sur la même RTX 4060. Le passage
de quatre à huit sessions augmente ici le débit du bras avec bonus
et allonge sa latence médiane. Le SFT atteint son meilleur débit mesuré
à quatre sessions. Le maximum observé dans ce volet est de 1,28 Gio
alloué et 1,46 Gio réservé par PyTorch. Aucun lot n’a épuisé la mémoire GPU.

L’augmentation du volume physique maintient le contenu présenté au
modèle. L’augmentation de la quantité présentée dégrade la réussite à
nombre de lignes parcourues identique pour le bras avec bonus. Sur la
condition de panne temporaire, toutes les politiques reprennent la
lecture de la table dans les huit épisodes. Dans `test-b6135d936c67`, le SFT
répare et vérifie correctement avec une ou quatre lignes. Lorsque
des clés distractrices précèdent la clé courante, il termine avec la
mauvaise cause. Les résultats globaux de robustesse sont 49/80,
56/80 et 67/80. Ces mesures secondaires réutilisent les mêmes
fixtures dans plusieurs conditions et restent descriptives.

Le protocole couvre deux familles synthétiques communes aux deux
graines, trois fenêtres au maximum et des champs à valeur finie.
La généralisation hors de ce schéma, aux données de haute dimension
et à une infrastructure distribuée reste à établir.
[Résultats complets par politique et condition](results/robustness.json)

## Résultats bruts et vérification

Les trois volets totalisent **528 épisodes d’évaluation** et
**3 246 appels d’outils**, 1 117 682 jetons d’entrée et 9 953
jetons de décision. Ils couvrent 144 épisodes pour le test
principal et sa répétition, 144 pour la personnalisation et 240
pour la robustesse. La suite locale compte 88 tests réussis et 5
tests optionnels ignorés. Le pic d’inférence sur l’ensemble des
volets atteint 1,34 Gio alloué et 1,46 Gio réservé. Les synthèses
se régénèrent à l’identique depuis les trajectoires brutes.
Les cinq checkpoints extraits de l’archive ont aussi rejoué les
24 cas du test principal chacun. Les 120 scores et séquences ordonnées
d’appels sont identiques aux originaux.
[Comparaison](results/primary.json) · [Personnalisation](results/personalization.json) ·
[Robustesse](results/robustness.json)

Le dossier `earlier/structured` de l’archive de la release contient l’adaptateur précédent,
les cinq checkpoints finaux, les configurations, les données, les
traces et les versions utilisées. Après extraction,
`prior-sft/` initialise un réentraînement et `final/` fournit les
adaptateurs pour rejouer l’évaluation. [Commandes de rejeu](README.md)
