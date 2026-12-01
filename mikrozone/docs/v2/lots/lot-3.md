# Lot 3 — Tickets, ventes, commissions : rapport de livraison

Date : 1er décembre 2026 · Statut : **livré, en démonstration** · Bot : **@Mikrozonebot** ·
Code : `mikrozone/backend/src/mikrozone/modules/{hotspot,vouchers,sales}/`,
`.../modules/resellers/{prices,commissions}.py`, `.../modules/network/operations.py`,
`.../bot/handlers/tickets.py`

## En bref

MikroZone fabrique maintenant les tickets Wi-Fi. Le propriétaire crée ses zones et ses forfaits,
génère des tickets pour son comptoir et les vend ; le revendeur achète un lot avec son solde,
reçoit un PDF à imprimer et déclare ses ventes ; sa commission s'ajoute à son solde.

Tant que votre vrai routeur n'est pas relié (lot 4), les tickets sont installés sur un **routeur
simulé** : tout le parcours fonctionne, mais aucun client ne peut encore se connecter avec.

## Mode d'emploi

### Propriétaire ou gestionnaire

| Commande | Ce qu'elle fait |
|---|---|
| `/zone_add` | Crée une zone (un point d'accès Wi-Fi) |
| `/offer_add` | Crée un forfait : nom, prix client, temps de connexion (30min, 1h, 24h, 7j…), débit, prix revendeur |
| `/zones` | Zones et forfaits |
| `/vouchers` | Stock de tickets, derniers lots, **➕ Générer un lot**, boutons 📄 PDF (A4 ou rouleau 58 mm) |
| `/sell` | Vente au comptoir : choisir le forfait, confirmer → le code à remettre au client s'affiche |
| `/commission_rules` | Commissions : pour tous les revendeurs ou pour un seul ; « 50 » = 50 FCFA par ticket, « 10% » = 10 % du prix |

### Revendeur

| Commande | Ce qu'elle fait |
|---|---|
| `/packages` | Forfaits disponibles, prix payé et prix de revente conseillé |
| `/buy_lot` | Acheter un lot : forfait, quantité → récapitulatif → Confirmer |
| `/my_vouchers` | Mes tickets disponibles et le PDF de mes lots |
| `/my_sales` | Déclarer un ticket vendu (saisir son code) ; commissions reçues |
| `/my_report` | Mon bilan : tickets disponibles et vendus, ventes, commissions, solde |

### Ce qui se passe quand un revendeur achète un lot

1. Il confirme le récapitulatif : le montant est **bloqué** sur son solde (pas encore débité)
   et les tickets sont créés.
2. Le système installe les tickets sur le routeur et vérifie qu'ils y sont tous.
3. Si tout est bon : le montant est **débité**, les tickets lui sont attribués et il reçoit le
   PDF. Si le routeur ne répond pas (5 essais en 8 minutes environ) ou refuse : les tickets sont
   **annulés**, ce qui avait été installé est retiré et le montant **revient sur son solde**.

Chaque étape peut être rejouée après une panne sans jamais débiter deux fois.

## Règles respectées

| Règle | Comment |
|---|---|
| « Un ticket généré n'est pas une vente » | Les ventes sont dans une table séparée ; un ticket ne devient vendu qu'au comptoir ou par la déclaration du revendeur. Une seule vente par ticket (garanti par la base) |
| « Pas d'accès Internet avant paiement » | Les tickets d'un revendeur ne sont installés qu'une fois le montant bloqué ; ceux du comptoir ne sont remis qu'après encaissement confirmé |
| « Pas de routeur réel sans validation » | Les trois verrous du lot 0 restent en place ; toute action passe par une file d'opérations typées (jamais de commande brute) |
| Codes protégés | Jamais stockés en clair : empreinte pour la recherche, chiffré lié à la ligne pour l'impression. Absents des journaux, de la file d'opérations et des confirmations (vérifié par un test). Chaque lecture de codes est tracée |
| PDF protégé | Envoyé par Telegram en contenu protégé (ni transfert ni enregistrement), jamais écrit sur disque |
| Un changement à la fois par routeur | Garanti par la base : une seconde installation attend la fin de la première |
| Séparation des organisations | Mêmes trois barrières qu'aux lots précédents ; tests d'accès croisé sur les lots, les tickets et la recherche par code |

## Décisions prises pour ce lot

Vous m'aviez laissé la main ; voici ce que j'ai choisi (modifiable) :

| Sujet | Choix |
|---|---|
| Commission (question Q1) | À la **vente déclarée** par le revendeur ; le déclenchement « à la première connexion » est prêt et servira quand le vrai routeur sera relié |
| Zones d'un revendeur | Sans zone attribuée, il peut acheter dans toutes vos zones ; dès qu'une liste existe, elle s'applique |
| Prix revendeur | Un forfait n'est vendu aux revendeurs que si vous avez fixé son prix revendeur (prix de gros) ; le prix conseillé est le prix client. Un prix propre à un revendeur est possible (service prêt, commande à venir) |
| Tickets | 8 caractères sans lettres ambiguës (ni 0/O, ni 1/I/L) ; le code sert d'identifiant et de mot de passe |
| Durée | « 1h » = 1 heure de **connexion**, décomptée par le routeur. Une validité calendaire (« valable 24 h après la première connexion ») viendra avec la lecture des sessions (lot 4/5) |
| Échec d'installation | Remboursement automatique après 5 essais (environ 8 minutes) |
| Annulation d'une vente | Service prêt (écriture inverse, commission reprise, ticket désactivé). Refusée si le revendeur a déjà dépensé la commission, plutôt que de le mettre en dette. Commande Telegram à venir |
| Tailles de lot | Comptoir : 500 tickets au plus ; revendeur : sa limite (200 par défaut) |

## Résultats

- **194 tests** passés (148 avant ce lot) sur PostgreSQL et Redis réels, dont :
  - achat de lot de bout en bout, échec avec retrait des comptes et remboursement, routeur
    injoignable puis revenu, worker arrêté en pleine opération (reprise), événement livré deux
    fois (aucun double débit), deux achats simultanés avec un solde pour un seul ;
  - ventes au comptoir simultanées (jamais le même ticket), commission la plus spécifique,
    commission à l'activation, annulation, codes jamais en clair ;
  - 2 conversations Telegram complètes (propriétaire : zone → forfait → lot → PDF → vente ;
    revendeur : catalogue → achat → PDF → commission → vente déclarée → bilan).
- Couverture 89 % ; ruff, mypy strict et 4 contrats de dépendances : verts.
- **Essai du vrai worker** (Celery + boîte d'envoi) : lot de 10 tickets installé et payé en
  2 secondes.
- Défaut trouvé par les tests et corrigé : deux achats simultanés du même revendeur pouvaient
  se bloquer mutuellement ; le montant est désormais bloqué avant l'écriture du lot.

## Démonstration

La base de démonstration est passée au lot 3 et le bot a redémarré. Pour essayer :

1. ouvrez le lien de prise de possession (déjà transmis), puis `/zone_add` et `/offer_add` ;
2. `/vouchers` → « Générer un lot » : le PDF arrive quelques secondes plus tard ;
3. `/reseller_add` pour un revendeur (un second compte Telegram), `/reseller_topup` pour
   l'approvisionner, puis côté revendeur `/buy_lot`.

Le routeur simulé vit dans la mémoire du worker : si la machine de démonstration redémarre, les
tickets déjà installés y disparaissent (pas les données en base).

## Ce qui reste pour la suite

1. **Lot 4 — connexion du vrai routeur** : tunnel WireGuard, enrôlement, adaptateur API-SSL ;
   d'abord sur un routeur de test isolé, **après votre accord écrit**. J'aurai besoin du modèle
   et de la version RouterOS (question Q7).
2. Ensuite (lot 5) : lecture des sessions, activation et expiration des tickets, commission à
   l'activation.
3. Petites commandes à ajouter : annuler une vente, prix propre à un revendeur, révoquer un
   ticket du stock.
