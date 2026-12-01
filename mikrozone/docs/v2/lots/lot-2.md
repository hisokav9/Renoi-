# Lot 2 — Bot Telegram d'administration : rapport de livraison

Date : 1er décembre 2026 · Statut : **livré, en démonstration** · Bot : **@Mikrozonebot** ·
Code : `mikrozone/backend/src/mikrozone/bot/`

## En bref

MikroZone se pilote maintenant depuis Telegram. Le propriétaire ajoute ses revendeurs, enregistre
leurs paiements, leur accorde un prêt ou les suspend ; le revendeur consulte son solde et déclare
ses paiements. Chaque action importante affiche un récapitulatif et attend « ✅ Confirmer ».

## Mode d'emploi

### Propriétaire ou gestionnaire

| Commande | Ce qu'elle fait |
|---|---|
| `/reseller_add` | Crée un revendeur et donne un lien personnel à lui envoyer (72 h, une seule utilisation) |
| `/resellers` | Liste des revendeurs, leur statut et leur solde |
| `/reseller_wallet` | Portefeuille d'un revendeur et ses dernières opérations |
| `/reseller_topup` | Enregistrer un paiement reçu (espèces, Mobile Money…) → récapitulatif → Confirmer |
| `/topups` | Paiements déclarés par les revendeurs : ✅ Valider ou ✖ Refuser |
| `/reseller_credit` | Fixer le prêt d'un revendeur (0 pour le retirer) |
| `/reseller_suspend`, `/reseller_reactivate` | Suspendre ou réactiver un revendeur |
| `/approvals` | Opérations de plus de 50 000 FCFA qui attendent votre validation |
| `/help`, `/cancel`, `/org` | Aide, annuler l'opération en cours, changer d'organisation |

### Revendeur

| Commande | Ce qu'elle fait |
|---|---|
| `/balance` | Solde, prêt utilisé, montant disponible pour acheter |
| `/pay` | Déclarer un paiement fait au gestionnaire (montant + référence) |
| `/history` | Dernières opérations |

Les commandes liées aux tickets (`/packages`, `/buy_lot`, `/my_vouchers`, `/my_sales`,
`/my_report`, `/commission_rules`) répondent qu'elles arrivent avec la gestion des tickets.

### Notifications automatiques

- paiement déclaré par un revendeur → les personnes habilitées reçoivent le détail avec les
  boutons Valider / Refuser ;
- paiement validé → le revendeur reçoit le montant crédité et son nouveau solde ;
- déclaration refusée → le revendeur est prévenu ;
- validation de plus de 50 000 FCFA demandée → la seconde personne reçoit Approuver / Refuser ;
- revendeur rattaché, suspendu, réactivé → message à la personne concernée.

## Sécurité

| Mesure | Détail |
|---|---|
| Contrôle des droits côté serveur | Masquer une commande ne protège rien : chaque action passe par les services, qui vérifient les permissions. Un revendeur qui tape `/topups` est refusé |
| Confirmation liée à son auteur | Le bouton ne porte qu'un identifiant ; la confirmation est relue en base, vérifiée (auteur, expiration 5 min, contenu identique au récapitulatif) puis consommée une fois |
| Identification relue à chaque message | Une suspension prend effet au message suivant |
| Doublons et abus | Une mise à jour Telegram n'est traitée qu'une fois ; au-delà de 30 messages par minute, un avertissement puis silence |
| Webhook (production) | Jeton secret exigé dans l'en-tête, corps limité à 1 Mo, réponse 200 même en cas d'erreur de traitement |
| Jeton du bot | Jamais dans le dépôt ni dans les journaux ; les erreurs réseau n'incluent pas l'URL (qui le contient) — vérifié par un test |

**À faire par vous** : la clé du bot a été collée dans la conversation. Quand MikroZone sera
installé sur son serveur définitif, générez-en une nouvelle avec @BotFather (`/revoke`), et
placez-la uniquement dans les réglages secrets du serveur.

## Résultats

- **148 tests** passés : 58 unitaires et 90 d'intégration sur PostgreSQL et Redis réels, dont 13
  conversations complètes avec un faux Telegram qui enregistre chaque message du bot :
  rattachement du propriétaire, ajout d'un revendeur, déclaration puis validation d'un
  paiement, saisie annulée, prêt, suspension, refus des commandes non autorisées, bouton de
  confirmation volé, double validation à deux personnes, doublons, limitation de débit,
  choix d'organisation, webhook et son secret, notifications.
- Couverture : 88 % ; ruff, mypy strict et 4 contrats de dépendances (dont « le bot n'accède
  jamais directement aux tables ») : verts.
- **Essai réel** : le bot tourne depuis ce conteneur en mode polling avec le vrai Telegram
  (`getMe` → @Mikrozonebot), avec le worker qui envoie les notifications.

## Défauts trouvés et corrigés pendant le lot

| Défaut | Détecté par | Correction |
|---|---|---|
| Un routeur Aiogram ne peut appartenir qu'à un dispatcher : webhook, polling et tests ne pouvaient pas coexister | Tests | Table de routes : chaque dispatcher reçoit des routeurs neufs |
| La session HTTP d'Aiogram (aiohttp) ignore le proxy et les certificats du système | Analyse avant l'essai réel | Session httpx dédiée, testée sans réseau |
| Le solde d'un revendeur suspendu n'affichait pas son statut | Tests | Ligne « Statut » ajoutée |
| « FCFA » pouvait passer seul à la ligne | Tests | Espace insécable |

## Démonstration en cours

| Élément | État |
|---|---|
| Organisation | « Ma Wi-Fi Zone (démo) », base de démonstration séparée |
| Propriétaire | Lien de prise de possession transmis dans la conversation (usage unique, 7 jours) |
| Durée | Tant que la machine de cette session reste allumée. Après un arrêt, les données de démo sont conservées tant que la machine n'est pas recréée ; il suffit de relancer les services (`scripts/test-services.sh resume`) puis le bot |
| Limite | Ce n'est pas un hébergement : pour un usage réel, un serveur permanent est nécessaire |

Environnement : l'hôte `api.telegram.org` a été autorisé dans l'environnement « Mikrozone »
(nécessaire pour joindre Telegram) ; les registres de paquets l'avaient été au lot 0.

## Prochaines étapes possibles

1. **Serveur permanent** (VPS) : le bot en webhook HTTPS, le worker, la base sauvegardée ; nouvelle
   clé du bot ; c'est aussi le futur concentrateur WireGuard des routeurs (architecture DT-13).
2. **Lot 3 — tickets, ventes, commissions** : forfaits, achat de lots par les revendeurs
   (`/buy_lot`), PDF à imprimer, ventes, commissions ajoutées au solde.
