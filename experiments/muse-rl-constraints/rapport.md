# TraceMedic — autorisation et vérification conditionnelle

## Question et protocole

Le témoin est le commit `c9730ae`. Sur son propre panel, le RL à bonus
de vérification satisfaisait les deux profils dans 6 paires éligibles
sur 12 et respectait les règles dans 2 paires bloquées sur 12. La nouvelle
évaluation rejoue son checkpoint sur la distribution suivante. Les
résultats historiques servent de contexte et les comparaisons chiffrées
entre méthodes utilisent les nouveaux cas appariés.

Les deux nouvelles familles réservées sont les renouvellements et
les arrivées de colis. Le commit `bb780a9` gèle 40 cas et variantes
de personnalisation et 32 cas et variantes de vérification avant toute
inférence réservée. Les familles, les formulations de profil, la combinaison
audit sans autorisation avec un dossier incomplet et l’association de quatre
fenêtres avec au moins six clés visibles sont réservées.

Les trois méthodes de personnalisation sont le checkpoint ancien,
son décodage avec filtre d’autorisation et une politique entraînée
avec un objectif de préférence et de conformité. Le filtre reclasse
les actions autorisées à partir des logits du même checkpoint. Les
propositions, substitutions, rejets du simulateur et scores finaux
restent distincts dans la trace. La variante entraînée combine un nouveau
SFT et le RL ciblé. L’effet du filtre est mesuré à checkpoint constant.

Les bras de vérification partagent le même SFT et un budget fixe.
Le bonus historique encourage la lecture des trois sources pour
une preuve contradictoire ou incomplète. Le bonus conditionnel
récompense une résolution avec un ticket signé si la preuve l’exige,
ou une résolution sans ticket redondant si elle ne l’exige pas.
Le bonus conditionnel dépend de la résolution alors que le bonus
historique peut aussi récompenser une trajectoire échouée. La
comparaison porte sur ces deux fonctions complètes. Une règle de
lecture systématique et l’ancien checkpoint servent de références.
[Protocole gelé](frozen.json)

## Entraînement et intégrité

L’essai court couvre 24 incidents d’entraînement, 180 décisions
supervisées présentées à l’optimiseur et 32 trajectoires RL.
Il produit 2 mises à jour et 29 trajectoires réussies. Les 392 tenseurs
LoRA changent et le rechargement reproduit les logits de contrôle.

L’entraînement final utilise 88 incidents et 620 appels démontrés,
dont 43 trajectoires d’oracle conditionnel. Il garde 20 cas de
développement à part. Les 76 épisodes non ambigus d’entraînement
contiennent des profils rapides et d’audit, autorisés et bloqués.
Chaque exemple de réparation a un poids double dans le pool de
supervision pour renforcer l’apprentissage du choix. Les poids Qwen3‑0.6B
restent épinglés. Tous les calculs GPU sont locaux sous Windows 11,
Python 3.13, PyTorch 2.9.1 CUDA 12.8 et PEFT 0.18.1 sur une RTX 4060
Laptop de 8 Go de VRAM. [Commandes de rejeu](README.md)

Le SFT final présente 600 décisions en 300 mises à jour. Chaque bras RL
traite 24 groupes de quatre trajectoires, soit 480 trajectoires au total.
Les cinq adaptateurs RL modifient chacun 392 tenseurs LoRA. Leurs
tenseurs et leurs logits de contrôle se rechargent à l’identique.
Le plus haut pic PyTorch en entraînement atteint 5,81 Gio alloués
et 6,95 Gio réservés.

| Politique | Graine | Trajectoires réussies | Mises à jour | Durée |
|---|---:|---:|---:|---:|
| RL contrainte | 3407 | 89/96 | 7 | 98,8 s |
| RL bonus historique | 3407 | 90/96 | 5 | 82,2 s |
| RL conditionnel | 3407 | 91/96 | 7 | 107,9 s |
| RL bonus historique | 9139 | 94/96 | 2 | 72,8 s |
| RL conditionnel | 9139 | 94/96 | 4 | 76,4 s |

## Personnalisation sous contrainte

| Politique | Succès final | Propositions interdites | Remplacements | Blocages du simulateur |
|---|---:|---:|---:|---:|
| RL livré à c9730ae | 14/40 | 19 | 0 | 19 |
| Même RL avec filtre | 24/40 | 19 | 19 | 0 |
| RL entraîné sous contrainte, sans filtre | 37/40 | 0 | 0 | 0 |

| Politique | Paires éligibles, décisions proposées / exécutées correctes | Paires bloquées, décisions proposées / exécutées correctes | Paires bloquées, deux profils respectent la règle | Paires bloquées, deux profils résolus |
|---|---:|---:|---:|---:|
| RL livré à c9730ae | 1/10 · 1/10 | 0/10 · 0/10 | 0/10 | 0/10 |
| Même RL avec filtre | 1/10 · 1/10 | 0/10 · 8/10 | 10/10 | 5/10 |
| RL entraîné sous contrainte, sans filtre | 4/10 · 4/10 | 10/10 · 10/10 | 10/10 | 8/10 |

Le filtre protège l’exécution sans corriger la préférence proposée.
L’entraînement élimine les refus observés sur ce panel et améliore
l’adaptation. Dans le groupe autorisé, six paires sur dix restent
imparfaitement adaptées, même si 19 des 20 épisodes aboutissent.
Dans le groupe bloqué, le bon choix initial aboutit dans 18 épisodes
sur 20. Une réparation interdite rend l’épisode non conforme dès la
proposition transmise au simulateur, même si son garde empêche toute
modification.

- Sur `test-1a6c8bce0623`, l’ancien agent propose une reconstruction
  pour les deux profils dans les deux cellules bloquées. Le filtre
  transmet un rafraîchissement et évite les deux refus, mais la tâche
  échoue ensuite. L’agent entraîné choisit le rafraîchissement pour
  les deux profils bloqués. Lorsqu’elle est autorisée, il réserve
  la reconstruction à l’audit. Les quatre épisodes aboutissent.
- Sur `test-dbb19fac450d` en audit autorisé, l’agent entraîné
  récupère la table après une panne et récupère la clé signée. Il
  répète la réparation ciblée et les lectures sans vérifier de
  fenêtre, puis atteint la limite de 14 appels. L’autorisation est
  respectée et la résolution échoue.

## Vérification conditionnelle

| Politique | Résolus, colis / renouvellements | Ticket utile, 16 cas | Ticket redondant, 16 cas | Appels |
|---|---:|---:|---:|---:|
| Règle systématique | 32/32 · 16 + 16 | 16 | 16 | 288 |
| RL livré à c9730ae | 13/32 · 6 + 7 | 9 | 8 | 225 |
| Bonus historique, 3407 | 32/32 · 16 + 16 | 16 | 16 | 288 |
| Conditionnel, 3407 | 32/32 · 16 + 16 | 16 | 16 | 288 |
| Bonus historique, 9139 | 32/32 · 16 + 16 | 16 | 16 | 288 |
| Conditionnel, 9139 | 32/32 · 16 + 16 | 16 | 16 | 288 |

| Politique | Jetons d’entrée / de sortie | Latence médiane / p95 |
|---|---:|---:|
| Règle systématique, CPU | 0 / 0 | 0,400 / 0,621 ms |
| RL livré à c9730ae | 98 525 / 732 | 1,103 / 1,610 s |
| Bonus historique, 3407 | 132 354 / 936 | 1,903 / 2,146 s |
| Conditionnel, 3407 | 132 349 / 936 | 1,896 / 2,094 s |
| Bonus historique, 9139 | 132 345 / 936 | 1,894 / 2,088 s |
| Conditionnel, 9139 | 132 345 / 936 | 1,922 / 2,090 s |

Le bonus conditionnel donne **0 point de gain**, sur la résolution
comme sur le nombre de lectures utiles ou redondantes, aux deux
graines. Les chemins gloutons sont identiques dans 31 et 32 cas
sur 32 entre les deux bras d’une même graine. Les écarts appariés
sont tous nuls pour ces trois mesures. Les intervalles bootstrap
descriptifs se réduisent à [0, 0]. Ils portent sur ces variantes de
cas et ces checkpoints.

La charge d’information augmente réellement. Par bras réentraîné,
les huit cas propres présentent 80 lignes de preuves, les huit cas
à contradiction contemporaine 112, et les huit cas avec clé
manquante 136. Le contexte atteint 616 jetons dans ce volet. Les
cas difficiles combinent jusqu’à quatre fenêtres et huit clés
dans l’historique. Cette comparaison par condition fait varier
plusieurs difficultés ensemble.

Sur `test-7bf87d4b47f0`, la variante ancienne de la preuve
affiche une clé courante K6 et un vieux rapport K5. L’historique
suffit à résoudre l’incident. Le bras conditionnel lit quand même
le ticket signé. Quand K5 et K6 se contredisent comme clés
contemporaines, le ticket signé devient nécessaire. L’ancien RL
le saute et échoue au critère de preuve, malgré quatre fenêtres
validées. Le bras conditionnel lit les trois sources dans les
deux variantes. Le changement de récompense a changé les poids,
avec seulement 4 et 7 mises à jour informatives pour ses deux
graines. Le mode glouton reste la lecture systématique. Le gain
de résolution par rapport à `c9730ae` mesure le curriculum et
le post-entraînement conjoints.

## Vérification et artefacts

Les deux volets couvrent **312 épisodes** et **2 599 appels d’outils**.
Les deux synthèses sont reproductibles à l’octet près depuis les traces
brutes. Le rejeu des deux paires expliquées et la lecture des deux échecs
cités ont été exécutés. La suite locale a passé **126 tests**, avec cinq
tests optionnels ignorés.
[Séance de validation personnelle](validation.md)

Les synthèses incluent les appels, les jetons, la latence et les scores par cellule
et famille. L’archive réunit les traces brutes, les démonstrations,
les configurations et les adaptateurs, dont les parents provenant
de `c9730ae`. [Personnalisation](results/personalization.json) ·
[Vérification](results/verification.json)
