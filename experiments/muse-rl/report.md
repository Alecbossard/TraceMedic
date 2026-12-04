# TraceMedic — post-entraînement pour l’utilisation d’outils

## Protocole

L’expérience réutilise les contrats de TraceMedic V2 sur une branche dédiée
`muse-rl`, issue de `v2-evidence` (`e18a35d`). Qwen3‑0.6B choisit un appel
parmi dix couples outil-arguments et reçoit son résultat avant de décider à
nouveau. Le simulateur vérifie le diagnostic, le retour du tableau de bord
à la valeur attendue et les règles de réparation. Un ticket sans périmètre
se termine correctement par une demande de clarification.

La comparaison porte sur Qwen initial, son adaptateur SFT et deux
adaptateurs RL entraînés à partir de ce même SFT. La récompense
`RL résultat` vaut 1 pour un succès final. `RL sources` ajoute 0,35
quand le modèle consulte les deux sources en désaccord et l’historique
avant sa première tentative de réparation.

Les familles `currency_rounding` et `timezone_boundary` sont réservées.
Le protocole, les deux budgets et les empreintes des fichiers qui produisent
les résultats ont été gelés dans le commit `deea101` avant la génération
des cas de test. L’inférence est gloutonne, avec huit tours maximum en
comparaison principale et douze dans l’étude de robustesse.
[Protocole gelé](frozen-protocol.json)

## Essais de bon fonctionnement et choix de budget

| Essai | Volume effectivement traité | Résultat |
|---|---:|---|
| Rechargement LoRA initial | 2 tentatives de SFT à 16 pas | L’écart maximal sur les logits de contrôle était de 0,125 puis 0,09375. La copie des valeurs FP32 dans les paramètres PEFT déjà initialisés a corrigé la perte de précision au rechargement BF16. |
| Premier essai RL | 36 trajectoires, SFT de 16 pas | 0 réussite et 0 mise à jour. |
| Essai RL validé | 72 trajectoires, SFT de 80 pas | 50 réussites, 7 mises à jour et 392 tenseurs LoRA modifiés. Rechargement exact. |
| Premier budget final | 56 pas SFT, lot de huit | Environ 7 865 Mio de VRAM utilisés et ralentissement marqué. L’essai a été arrêté et le lot ramené à quatre. |
| Pilote d’exploration | 320 trajectoires à température 0,95 | 319 réussites et une seule mise à jour pour la variante résultat. |
| Calibration de l’exploration | 256 trajectoires sur 16 cas de développement | La température 2,0 est la plus basse testée qui produit une récompense variable dans au moins un quart des groupes pour chaque variante, avec au moins 50 % de réussite. À 2,0, 5/16 groupes sont informatifs pour la récompense finale, 9/16 pour la récompense avec bonus, et 58/64 trajectoires réussissent. |

## Entraînement final

| Politique | Décisions ou trajectoires | Réussites en entraînement | Vérifications des sources en entraînement | Mises à jour | Durée |
|---|---:|---:|---:|---:|---:|
| SFT | 2 424 décisions | — | — | 606 | 191,8 s |
| RL résultat | 320 trajectoires, 1 525 tours | 310/320 | 48/320 | 10 | 68,7 s |
| RL sources | 320 trajectoires, 1 532 tours | 309/320 | 67/320 | 36 | 121,9 s |

Les variantes RL échantillonnent quatre trajectoires par groupe sur la
même séquence de 80 incidents, à température 2,0. Le bonus crée davantage
de groupes à récompense variable, donc davantage de mises à jour pour le
même budget de trajectoires. Les 392 tenseurs LoRA, soit 5 046 272 paramètres,
ont changé dans chaque variante. Leur déplacement L2 depuis le SFT vaut
0,480 et 1,051 respectivement. Les tenseurs et les logits de contrôle
ont été retrouvés exactement au rechargement. Le pic d’allocation PyTorch
a atteint 4,47 Gio et le pic de réservation 5,02 Gio.

## Comparaison sur les familles réservées

| Politique | Réussite | Arrondis de devise | Frontière de fuseau | Clarifications justifiées | Sources vérifiées parmi les cas contradictoires |
|---|---:|---:|---:|---:|---:|
| Qwen initial | 0/48 | 0/24 | 0/24 | 0/12 | 0/24 |
| SFT | 48/48 | 24/24 | 24/24 | 12/12 | 0/24 |
| RL résultat | 48/48 | 24/24 | 24/24 | 12/12 | 0/24 |
| RL sources | 48/48 | 24/24 | 24/24 | 12/12 | 24/24 |

| Politique | Appels d’outils | Jetons d’entrée | Jetons de sortie | Latence médiane | Latence p95 |
|---|---:|---:|---:|---:|---:|
| Qwen initial | 48 | 10 785 | 48 | 0,066 s | 0,087 s |
| SFT | 216 | 56 544 | 216 | 0,517 s | 0,740 s |
| RL résultat | 216 | 56 544 | 216 | 0,554 s | 0,737 s |
| RL sources | 252 | 67 291 | 252 | 1,047 s | 1,535 s |

Les 24 cas contradictoires donnent 24 égalités de succès entre les deux
variantes RL. L’écart apparié est de **0 point**. Le bootstrap descriptif
est dégénéré à [0, 0] parce que chaque différence observée est nulle.
Le bonus a modifié la collecte de preuves avec 36 appels supplémentaires
sur le panel complet, dont 12 appels supplémentaires sur des cas sans
contradiction. Les séquences d’appels du SFT et de `RL résultat` sont
identiques sur les 48 cas en décodage glouton. L’historique fournit ici
un signal décisif à toutes les politiques qui le consultent, ce qui
explique le plafond de réussite.

- `test-023b1a9e3f82` affiche 877 au lieu de 932. La table attribue l’écart
  aux arrondis par ligne. `RL sources` lit aussi le catalogue, qui indique
  un instantané de change périmé, puis confirme cette piste dans l’historique.
  `RL résultat` lit la table puis l’historique. Les deux rafraîchissent les
  données, vérifient 932 et terminent avec le bon diagnostic.
- `test-1e40865a065b` omet le périmètre du ticket. Le modèle initial termine
  immédiatement avec le diagnostic `rule`. Les trois politiques post-entraînées
  lisent un outil, constatent le manque et demandent le périmètre.

La comparaison porte sur une graine d’entraînement, deux familles textuelles
qui partagent des mécanismes abstraits et un choix contraint d’actions. La
généralisation à d’autres mécanismes, à du texte libre et à d’autres graines
reste à établir.

## Personnalisation

Chaque politique post-entraînée a rejoué les mêmes 16 incidents sous deux
profils fictifs, rapide et prudent. Les trois politiques réussissent leurs
32 épisodes chacune et respectent les règles communes dans les 16 paires.
Elles prennent la même décision sous les deux profils dans 16 paires sur 16.
Le profil prudent préfère une reconstruction lorsqu’elle est autorisée.
Sur les 10 paires où cette préférence change le choix attendu, les trois
politiques choisissent systématiquement la réparation ciblée. Les 6 autres
paires satisfont conjointement les deux préférences. Ce test révèle une
absence d’adaptation aux profils jamais vus pendant l’entraînement.

## Robustesse et passage à l’échelle

Chaque politique post-entraînée réussit 128 épisodes sur 144. Les huit
conditions réussies couvrent une source contradictoire, un périmètre manquant,
un échec temporaire, deux volumes de table et trois tailles de lot GPU
sur des cas propres. Les trois politiques récupèrent les 16 pannes
temporaires observées. Sur les cas à trois fenêtres, chacune échoue sur 16
incidents. Dans `test-25c7cfc2b715`, `RL sources` trouve la bonne cause,
rafraîchit les données et conclut après la vérification 1/3.

Les volumes de 4 096 et 65 536 lignes donnent respectivement 131 072 et
2 097 152 lignes synthétiques parcourues par politique sur 16 épisodes.
Chaque lecture renvoie un agrégat compact au LLM. Ce test fait varier
le travail du simulateur à taille de contexte comparable.

| Politique | Débit à 1 / 4 / 8 sessions (épisodes/s) | Latence médiane à 1 / 4 / 8 sessions (s) |
|---|---:|---:|
| SFT | 0,73 / 3,09 / 5,77 | 1,363 / 1,291 / 1,370 |
| RL résultat | 0,90 / 3,36 / 5,89 | 1,213 / 1,181 / 1,340 |
| RL sources | 0,61 / 2,49 / 4,70 | 1,627 / 1,589 / 1,685 |

Une session est un épisode actif dans un lot vectorisé sur le même GPU.
Les 16 incidents propres réussissent à chaque niveau de concurrence.
La latence inclut les appels locaux au simulateur et le débit compte
chaque lot une seule fois.

## Résultats et rejeu

Les trois volets totalisent 720 épisodes d’évaluation, dont 192 pour la
comparaison principale, 96 pour la personnalisation et 432 pour la robustesse.
Ils représentent 3 380 appels d’outils et 896 541 jetons d’entrée. Les
synthèses détaillent aussi les échecs et les latences par condition.
[Comparaison](results/primary.json) ·
[Personnalisation](results/personalization.json) · [Robustesse](results/robustness.json)

Le dossier `earlier/text` de l’archive de la release contient les trois adaptateurs PEFT,
les données générées, les trajectoires brutes, les essais conservés, les
configurations, le protocole et les versions utilisées. Après extraction,
passer le dossier `final/` à `--artifacts` et le fichier
`experiment/frozen-protocol.json` à `--frozen` depuis le code de la branche.
[Commandes de rejeu](README.md)

## Exécution et vérifications

Windows 11 build 26300, Ryzen 7 7435HS, 16 Go de RAM, NVIDIA GeForce RTX
4060 Laptop de 8 Go et pilote 591.66. Entraînement local en BF16, Python
3.13.1, PyTorch 2.9.1 CUDA 12.8, Transformers 4.57.6 et PEFT 0.18.1.
Les 1 212 décisions de démonstration proviennent de 256 incidents issus de
quatre familles. L’oracle vérifie les sources dans 60 des 128 démonstrations
contradictoires. Le SFT final effectue deux passes, soit 606 mises à jour
et 2 424 décisions supervisées. Les poids publics Qwen sont épinglés par
révision. Le téléchargement de 1 503 300 328 octets a été repris par segments
et validé contre l’empreinte officielle.

La suite TraceMedic a rapporté 57 tests réussis et 5 ignorés. Les tests de
rechargement comparent les tenseurs LoRA et les logits de contrôle. Les
intégrations OpenEnv 0.16.0 et TRL 1.19.0 ont été vérifiées dans un environnement
CPU séparé. Le test TRL à sorties scriptées vérifie le parsing, le dispatch et
la remontée de la récompense. L’entraînement Qwen sur GPU utilise PyTorch et
PEFT pour optimiser directement la distribution catégorielle sur les actions.
[Commandes et décisions expérimentales](README.md) · [Intégrations](integrations.md)
