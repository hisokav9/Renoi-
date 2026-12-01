# Lot 1 — Grand livre et revendeurs : rapport de livraison

Date : 30 novembre 2026 · Statut : **livré, en attente de validation** · Code :
`mikrozone/backend/src/mikrozone/modules/ledger/` et `.../modules/resellers/`

## En bref

Le « coffre-fort » de MikroZone est en place : chaque franc qui entre dans le portefeuille d'un
revendeur ou qui en sort est enregistré dans un registre comptable impossible à modifier. Un
revendeur ne peut jamais dépenser deux fois le même argent, même s'il appuie deux fois très vite.

Vos décisions sont appliquées :

| Votre réponse | Ce que fait MikroZone |
|---|---|
| Prêt autorisé | Chaque revendeur peut recevoir un plafond de crédit (0 par défaut). Il achète des tickets jusqu'à ce plafond sans avoir payé ; sa dette s'affiche ; chaque rechargement la rembourse d'abord |
| Commissions ajoutées au solde | Réglage de l'organisation en place ; le calcul des commissions arrive avec les tickets |
| Seuil laissé à l'équipe | 50 000 FCFA. Au-delà, une deuxième personne autorisée doit valider. Si vous êtes seul à gérer, vous confirmez vous-même, avec un motif, et c'est noté dans le journal |

Rien n'est encore visible sur un téléphone : le bot Telegram est le prochain lot.

## 1. Contenu

| Élément | Rôle |
|---|---|
| Grand livre (`modules/ledger/`) | Comptes, transactions équilibrées en double entrée, annulation par écriture inverse, relevé avec solde après chaque opération, contrôle des écarts |
| Revendeurs (`modules/resellers/`) | Création avec lien d'invitation Telegram, activation automatique au rattachement, zones attribuées, limites (taille de lot, plafond d'achat journalier), suspension, réactivation, fermeture |
| Portefeuille | Solde, montant bloqué par un achat en cours, plafond de crédit, dette, montant dépensable |
| Rechargements manuels | Déclaration (par le revendeur ou un gestionnaire) avec référence de paiement, validation avec récapitulatif et confirmation, double validation au-delà du seuil, refus, annulation par écriture inverse |
| Corrections | Ajustement positif ou négatif, motif obligatoire, confirmé, double validation au-delà du seuil |
| Achats de lots (préparation du lot 3) | Réservation du montant, capture définitive ou libération si le lot échoue ; capture et libération s'excluent |
| Paramètres d'organisation | Seuil de double validation, prêt autorisé, mode de règlement des commissions |
| Migrations | `0004_grand_livre`, `0005_revendeurs` (réversibles) |
| Tâche horaire | Vérifie que chaque solde est égal à son recalcul depuis les écritures ; alerte sinon |

Écritures du grand livre utilisées :

| Opération | Débit | Crédit |
|---|---|---|
| Rechargement manuel validé | encaissements | portefeuille du revendeur |
| Réservation d'un achat | portefeuille | réserve du revendeur |
| Capture (lot livré) | réserve | chiffre d'affaires |
| Libération (lot échoué) | réserve | portefeuille |
| Ajustement + / − | ajustements / portefeuille | portefeuille / ajustements |
| Annulation | écriture inverse de l'originale, une seule fois | |

## 2. Critères d'acceptation de la spécification (§6, revendeurs)

| Critère | État | Preuve (tests) |
|---|---|---|
| Un revendeur ne voit que ses données | ✔ | Un autre revendeur et le support reçoivent « introuvable » pour le portefeuille et le relevé |
| Un propriétaire ne voit que les revendeurs de son organisation | ✔ | Organisation B → « introuvable » ; comptes d'une autre organisation inutilisables |
| Un achat concurrent ne peut pas dépenser deux fois le même solde | ✔ | 20 achats simultanés de 100 sur 1 000 : exactement 10 passent ; deux achats simultanés de 800 par le même revendeur : un seul passe |
| Les soldes se recalculent à partir du ledger | ✔ | Aucun écart après tous les scénarios ; tâche horaire |
| Un lot échoué libère la réservation | ✔ | Libération : solde intact ; capture ensuite refusée |
| Une commission n'est créditée qu'une fois | Lot 3 | Avec les ventes ; contrainte unique déjà prévue dans le schéma de référence |
| Une annulation produit une écriture inverse | ✔ | Annulation de rechargement, une seule fois ; refusée si l'argent a déjà été dépensé |
| Un revendeur suspendu ne peut plus acheter | ✔ | Réservation refusée, de nouveau possible après réactivation |

Autres garanties vérifiées : l'application ne peut ni créer ni modifier un solde (seul le
plancher de crédit est modifiable) ; une même clé ne crédite qu'une fois ; une même référence de
paiement ne peut pas être déclarée deux fois ; une validation ne couvre qu'une opération (montant
et objet identiques) et ne sert qu'une fois ; le revendeur ne valide pas son propre rechargement ;
la dette ne peut pas dépasser le nouveau plafond ; un revendeur ne se ferme qu'avec un
portefeuille soldé ; transferts croisés simultanés sans interblocage.

## 3. Résultats

- **120 tests** (43 unitaires, 77 d'intégration sur PostgreSQL et Redis réels), tous passés ;
  dont 11 pour le grand livre et 21 pour les revendeurs.
- Couverture : 90 % au total ; grand livre 89 %, revendeurs 92 %, double validation 91 %.
- ruff, mypy strict, 3 contrats de dépendances (les nouveaux modules y sont ajoutés) : verts.
- Colonnes des nouvelles tables identiques au schéma de référence ; ses 46 contrôles SQL passent
  toujours (schéma mis à jour avec la protection renforcée des soldes).

## 4. Défauts trouvés et corrigés pendant le lot

| Défaut | Détecté par | Correction |
|---|---|---|
| Une seconde annulation répondait « solde insuffisant » au lieu de « déjà annulée » | Test | Vérification de l'annulation existante avant tout contrôle de solde |
| Trois noms de contraintes dépassaient 63 caractères | Contrôle des noms | Noms explicites + test permanent sur toutes les tables |
| Le garde-fou d'audit a refusé une métadonnée nommée `code` | Garde-fou du lot 0 | Renommée `reseller_code` (le garde-fou a fonctionné comme prévu) |

## 5. Choix faits dans ce lot

- **Le prêt est une ligne de crédit sur le portefeuille**, plutôt qu'un dépôt-vente avec
  créance séparée : même parcours d'achat, dette visible, remboursement par simple rechargement.
- **Organisation à un seul validateur** : la double validation est impossible ; l'opération
  reste confirmée et motivée, et la dispense est écrite dans le journal d'audit. Dès qu'un
  manager reçoit la permission correspondante, la double validation s'applique automatiquement.
- **Un manager peut recevoir la permission d'ajustement** (auparavant réservée au propriétaire),
  pour permettre une seconde validation des corrections.
- **Activation par événement** : le revendeur devient actif quand le worker traite
  `member.joined` ; l'opération est rejouable sans effet.

## 6. Non fait dans ce lot

- Interface : aucune commande Telegram ni route d'API (le bot est le lot 2).
- Rechargement par Mobile Money : avec les paiements (lot 9).
- Versements en espèces au revendeur (`reseller_payouts`) : table prête, parcours plus tard ;
  en attendant, un ajustement négatif motivé.

## 7. Prochaine étape : lot 2 — bot Telegram

Commandes de la spécification §1.8 pour le propriétaire et le revendeur (`/start`, `/balance`,
`/resellers`, `/reseller_add`, `/reseller_topup`, `/reseller_suspend`, `/reseller_wallet`…), avec
récapitulatif et bouton « Confirmer », testées sur un faux Telegram. Pour l'essayer sur votre
téléphone, il faudra ensuite un serveur de test et le jeton de votre bot, à placer dans les
réglages secrets du serveur, jamais dans la conversation.
