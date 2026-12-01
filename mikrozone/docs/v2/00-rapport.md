# MikroZone AI V2 — Rapport de première livraison

**Objet** : audit, architecture technique V2, schéma de données, plan de migrations, interfaces
entre modules, risques. **Aucune fonctionnalité nouvelle n'est implémentée** : cette livraison
attend validation.
**Date** : 30 novembre 2026 · **Statut** : proposition à valider · **Références** : cahier des
charges V2 (modules 1 à 5) et spécifications fonctionnelles V2.1.

## 1. Synthèse

1. **Le code MikroZone existant n'est pas dans le dépôt audité** (`hisokav9/Renoi-` contient un
   portfolio, un jeu et une plateforme EdTech). L'architecture s'appuie donc sur les fondations
   décrites (FastAPI, Aiogram 3, PostgreSQL, Redis, Docker Compose, Organization, Member, Router).
   Les hypothèses sont listées et devront être vérifiées sur le code réel avant toute migration.
2. **Monolithe modulaire** de 15 modules à dépendances acycliques vérifiées en CI, quatre files
   Celery, un concentrateur WireGuard. Pas de microservice.
3. **Isolation multi-tenant en trois barrières** : contexte obligatoire, clés étrangères
   composites, Row-Level Security PostgreSQL.
4. **Routeurs joints uniquement par un tunnel WireGuard ouvert par le routeur** ; aucune
   interface d'administration exposée ; toute modification est une opération typée, confirmée,
   sauvegardée, vérifiée et réversible. Aucune connexion réelle sans validation explicite.
5. **Grand livre en double entrée** : la base refuse elle-même un découvert, même avec deux
   achats simultanés ; les soldes se recalculent depuis les écritures.
6. **Paiement confirmé = statut vérifié par interrogation du prestataire**, jamais un webhook seul.
   Le compte Hotspot n'est créé qu'ensuite. Un ticket généré n'est jamais une vente.
7. **Portail captif servi par le routeur**, publié dans un répertoire neuf puis activé par
   bascule ; retour arrière instantané.
8. **Schéma exécutable vérifié** : 61 tables, 59 politiques RLS, 46 contrôles automatiques passés
   sur PostgreSQL 16.

## 2. Audit de l'existant

Détail : [01-audit.md](01-audit.md).

- Dépôt audité : aucune trace de MikroZone (ni FastAPI, ni Aiogram, ni RouterOS). Quatre autres
  dépôts du compte n'étaient pas attachés à la session ; leurs noms désignent des sites web.
- La PR #2 (plateforme EdTech, même auteur) fournit des conventions éprouvées à reprendre : base
  asynchrone, Alembic, grand livre idempotent, permissions, audit, webhook Telegram, Celery avec
  état en base, tests sur PostgreSQL réel.
- Huit hypothèses sur l'existant (H1–H8) conditionnent le plan de migrations ; la plus sensible :
  les mots de passe des routeurs sont peut-être stockés en clair (H4).

## 3. Architecture cible

Détail : [02-architecture.md](02-architecture.md).

| Module du cahier des charges | Modules techniques |
|---|---|
| 1. Captive Portal Builder | `captive_portal` (thèmes, rendu Jinja2 en bac à sable, validation, aperçus, publication), `checkout` (achat depuis le portail) |
| 2. Gestionnaire Hotspot (type Mikhmon) | `hotspot` (profils, forfaits, comptes, sessions, expiration), `vouchers` (lots, cycle de vie, impression), `mikhmon_compat` (détection, import, coexistence) |
| 3. Payment Manager | `payments` (prestataires, intentions, webhooks, vérification, remboursements, rapprochement) |
| 4. Gestion commerciale | `sales`, `resellers` (portefeuilles, lots, commissions), `reports`, `billing` (abonnements SaaS) |
| 5. Sécurité | transverse : `tenancy`, `organizations` (rôles, permissions, confirmations, double validation), `audit`, coffre de secrets, `network` + `mikrotik` (WireGuard, opérations, sauvegardes) |

## 4. Données et migrations

Détails : [03-schema-base-de-donnees.md](03-schema-base-de-donnees.md),
[04-plan-migrations.md](04-plan-migrations.md), [schema/schema_v2.sql](schema/schema_v2.sql).

- 3 tables existantes étendues (`organizations`, `members`, `routers`), 58 tables nouvelles.
- Toutes les tables de la spécification V2.1 sont couvertes ; les écarts (ventes unifiées,
  portefeuille en vue, zones multiples par revendeur, forfait distinct du profil RouterOS) sont
  justifiés.
- 18 révisions (M00–M17), livrées avec leur module, en expansion puis contraction : le code
  existant ne casse jamais ; le mot de passe en clair des routeurs n'est retiré qu'après
  migration vérifiée vers les secrets chiffrés.

## 5. Interfaces entre modules

Détail : [05-interfaces-modules.md](05-interfaces-modules.md). Ports `RouterGateway` (faux
routeur par défaut, API-SSL en production), `PaymentProvider` (capacités déclarées),
`SecretVault`, `EventOutbox`, `AuditLog` ; services par module prenant tous un `ActorContext` ;
18 événements ; routes d'API internes et 4 surfaces publiques ; matrice des commandes Telegram par
rôle et permission.

## 6. Décisions à valider

Détail : [06-decisions.md](06-decisions.md).

| # | Décision proposée |
|---|---|
| DT-01 | Monolithe modulaire, dépendances vérifiées en CI |
| DT-02 | Isolation : contexte + clés composites + RLS |
| DT-03 | Grand livre en double entrée, soldes tenus par la base |
| DT-04 | Tunnel WireGuard ouvert par le routeur, API-SSL sur le tunnel, opérations typées |
| DT-05 | Tickets = comptes locaux du routeur (fonctionnent sans lien) ; RADIUS reporté |
| DT-06 | Portail en paquet versionné, bascule de répertoire ; achat par API étroite + walled garden |
| DT-07 | Boîte d'envoi transactionnelle + Celery, état en PostgreSQL |
| DT-08 | Secrets chiffrés par l'application ; clé WireGuard privée jamais transmise |
| DT-09 | Paiements vérifiés par interrogation ; chaque organisation encaisse sur son compte |
| DT-10 | Mikhmon : lecture des objets du routeur, aucune reprise de code |
| DT-11 | Aiogram 3 en webhook dans le processus API |
| DT-12 | Modèles de portail sûrs (bac à sable, pas de SVG, rien d'externe) |
| DT-13 | Hébergement initial sur VPS (pas de PaaS pour le concentrateur) |
| DT-14 | UUID v7, montants entiers |

Questions métier à trancher (Q1–Q10), dont : commission sur vente ou activation, vente à crédit,
seuils de double validation, modèle et version des routeurs du pilote, prestataires Mobile Money
accessibles.

## 7. Risques principaux

Détail : [07-risques.md](07-risques.md) (24 risques).

| ID | Risque | Réponse |
|---|---|---|
| R-01 | Code existant non audité | Audit réel au lot 0, avant toute migration |
| R-02 | RouterOS 6 sans WireGuard, différences entre versions | Inventaire, versions prises en charge, tests par version sur CHR |
| R-05 | Walled garden ouvrant Internet avant paiement | Hôte dédié, liste exacte vérifiée, test au pilote |
| R-06 | Prestataires de paiement sans API exploitable | Vérification préalable, mode manuel, adaptateur de test |
| R-07 | Réglementation paiement et données personnelles | Compte marchand de l'organisation, minimisation, avis juridique |
| R-12 | Compte Telegram du propriétaire compromis | Confirmations, double validation, alertes, contenus protégés |
| R-14 | Concentrateur WireGuard, point unique de défaillance | VPS supervisé, reprise testée ; les tickets continuent de fonctionner |
| R-22 | Périmètre trop large | Lots séquentiels avec critères de sortie |

## 8. Fichiers concernés

**Ajoutés par cette livraison** (documentation seulement, aucun fichier existant modifié) :

| Fichier | Contenu |
|---|---|
| `mikrozone/README.md` | Point d'entrée |
| `mikrozone/docs/v2/00-rapport.md` à `07-risques.md` | Ce rapport et ses sept annexes |
| `mikrozone/docs/v2/schema/schema_v2.sql` | Schéma cible exécutable |
| `mikrozone/docs/v2/schema/tests/run_schema_checks.sh` | Lance une base PostgreSQL jetable et exécute les contrôles |
| `mikrozone/docs/v2/schema/tests/schema_checks.sql`, `schema_checks_isolation.sql`, `concurrent_reserve.sql` | Contrôles : grand livre, double dépense, isolation, règles métier |

**À modifier dans le code existant** (chemins à confirmer à l'audit) :

| Fichier existant (supposé) | Modification |
|---|---|
| Modèles `Organization`, `Member`, `Router` | Colonnes V2 (révisions M02, M04), clés composites, puis retrait du mot de passe en clair (M13) |
| `settings.py` | Clé maîtresse, `MZ_ROUTER_NETWORK_ENABLED`, `MZ_ROUTER_GATEWAY`, files Celery, paramètres de paiement |
| Initialisation de la base | Positionnement de `app.org_id` à chaque transaction, rôle `mz_app` |
| Initialisation d'Aiogram | Webhook dans FastAPI, middlewares, FSM Redis, routeurs par module |
| `docker-compose.yml` | Processus `worker-*`, `beat`, `wg-hub`, stockage objet ; rôles PostgreSQL |
| `alembic/env.py` | Connexion `mz_migrator`, utilitaire `enable_tenant_rls` |

**À créer** : les dossiers de modules listés dans [02-architecture.md §4](02-architecture.md#4-organisation-du-code),
`mikrotik/`, `bot/routers/`, `worker/`, et pour chaque module ses tests et sa documentation.

## 9. Vérifications réalisées

Le schéma cible a été chargé dans une instance PostgreSQL 16.15 jetable et soumis à 46 contrôles
automatiques (`mikrozone/docs/v2/schema/tests/run_schema_checks.sh`), tous passés :

- **grand livre** (10) : équilibre, transaction vide, découvert, idempotence, ajout seul
  (UPDATE, DELETE, TRUNCATE), écriture inverse unique ;
- **double dépense** (5) : deux sessions réservent 800 XOF en même temps sur un portefeuille de
  1 000 XOF ; la seconde attend le verrou puis est refusée ; soldes finaux 200 / 800, égaux au
  recalcul ;
- **isolation** (13) : clé composite inter-organisations, lecture, écriture, mise à jour et
  suppression croisées sous RLS, vues, droits du rôle applicatif, point d'entrée du bot ;
- **règles métier et points d'entrée** (18) : routeur actif sans validation, lot incohérent, code
  en double, ticket « vendu » sans vente, vente unique par ticket, vente en ligne sans paiement,
  paiement réussi sans vérification serveur, ticket remis avant confirmation, résolution des zones
  du portail et des comptes prestataires sans contexte, règles de commission en chevauchement,
  double validation par soi-même, propriétaire unique.

Ces contrôles ont révélé et permis de corriger un défaut dans la fonction d'équilibre du grand
livre. Le script échoue bien si une garantie est retirée (essai fait en supprimant le plancher
des soldes).

## 10. Prochaines étapes

Chaque lot est livrable et testable seul ; le suivant ne démarre qu'après validation du
précédent.

> **Ordre révisé (décision du client, 30 novembre 2026)** : le bot Telegram passe juste après
> le lot 1 et devient le lot 2 ; les tickets, ventes et commissions deviennent le lot 3. Les
> lots 0 à 3 sont livrés : [lots/lot-0.md](lots/lot-0.md), [lots/lot-1.md](lots/lot-1.md),
> [lots/lot-2.md](lots/lot-2.md), [lots/lot-3.md](lots/lot-3.md).

| Lot | Contenu | Critère de sortie |
|---|---|---|
| **0 — Fondations** | Accès au code et audit réel ; mise à jour des hypothèses ; révisions M00–M04 ; contexte tenant et RLS ; permissions ; confirmations ; audit ; coffre de secrets ; outbox ; faux routeur ; CI (ruff, mypy, import-linter) | Code existant inchangé fonctionnellement ; tests d'accès croisé verts ; secrets des routeurs chiffrés |
| 1 — Grand livre et revendeurs | M05–M06 ; comptes revendeurs, rechargements manuels validés | Critères d'acceptation « revendeurs » de la spécification §6, tests de concurrence par l'API |
| 2 — Tickets, ventes, commissions | M07–M10 ; forfaits, lots, attribution, impression PDF, ventes, commissions (faux routeur) | Saga d'achat de lot avec échec et libération ; commission unique ; rapports séparant créés/attribués/vendus/activés |
| 3 — Bot et rapports | Commandes de la spécification §1.8 ; M11 | Conversations complètes par rôle sur faux serveur Telegram |
| 4 — Connexion des routeurs | M12–M13 ; WireGuard, enrôlement, API-SSL, opérations, sauvegardes, santé | Sur CHR, puis **sur un routeur de test isolé après validation écrite** |
| 5 — Synchronisation Hotspot | Comptes, sessions, activation, expiration | Rapprochement sans écart sur le routeur de test, coupure de lien simulée |
| 6 — Compatibilité Mikhmon | M14 ; détection, import simulé puis appliqué | Routeur de test avec Mikhmon : simulation exacte, aucun objet Mikhmon modifié |
| 7–8 — Portail captif | M15 ; trois modèles, constructeur, validation, aperçus ; publication et retour arrière | Critères « portail local » de la spécification §6 sur appareils Android et iOS |
| 9 — Paiements | M16 ; adaptateur `sandbox`, puis premier prestataire réel ; achat depuis le portail | Aucun accès avant statut vérifié ; webhooks rejoués sans effet ; avis juridique obtenu |
| 10 — Abonnements SaaS | M17 ; offres, droits d'usage, facturation | Limites appliquées sans jamais couper les clients finaux |
| 11 — Pilote | Une organisation, un routeur de test isolé puis un site réel | Questions Q1–Q10 tranchées, retours intégrés |

**Pour démarrer le lot 0 :**

1. Donner accès au dépôt MikroZone (l'attacher à la session suffit).
2. Valider ou amender les décisions DT-01 à DT-14.
3. Répondre aux questions Q1 à Q10, au moins Q7 (modèle et version RouterOS du pilote) et Q10
   (format des identifiants).
