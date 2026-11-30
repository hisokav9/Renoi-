# Lot 0 — Fondations : rapport de livraison

Date : 30 novembre 2026 · Statut : **livré, en attente de validation** · Code :
`mikrozone/backend/`

## 1. Résumé

Le socle commun à tous les modules est en place et testé sur PostgreSQL 16 et Redis réels :
isolation multi-tenant (RLS + clés composites + contexte obligatoire), rôles et permissions,
invitations Telegram, confirmations et double validation, journal d'audit en ajout seul, coffre de
secrets chiffrés, boîte d'envoi transactionnelle et son relais Celery, passerelle RouterOS typée
avec faux routeur et garde-fous de connexion, API de santé, trois migrations réversibles.

**Écart avec le plan.** Le code MikroZone existant n'étant toujours pas accessible, le lot 0 a
été réalisé comme un **socle autonome**, fidèle à l'architecture validée. Les entités
`Organization`, `Member` et `Router` y sont créées directement sous leur forme V2. Le
raccordement au code existant reste à faire dès qu'il sera fourni (§8).

## 2. Contenu

| Élément | Fichiers | Rôle |
|---|---|---|
| Configuration | `settings.py` | Variables `MZ_*` ; refuse en production les clés de développement et le faux routeur |
| Socle | `core/` | UUID v7, montants entiers, erreurs, journaux expurgés, JSON canonique |
| Base de données | `infra/db.py` | Trois rôles (`mz_app`, `mz_system`, `mz_migrator`) ; chaque transaction applicative porte `app.org_id` (écouteur `after_begin`) ; l'API refuse de démarrer si son rôle contourne la RLS |
| Contexte et droits | `tenancy/` | `ActorContext`, matrice rôles × permissions de l'architecture §6.2, permissions accordables, rangs |
| Organisations | `modules/organizations/` | Création, invitations Telegram à usage unique, statut des membres, permissions accordées, périmètre par zone, confirmations, double validation |
| Audit | `modules/audit/` | Écrit dans la transaction de l'action ; refuse toute métadonnée sensible |
| Secrets | `infra/secrets.py` | AES-256-GCM, données associées (ligne + organisation + usage), rotation de clé, empreintes HMAC par organisation et par domaine |
| Outbox | `infra/outbox.py`, `worker/` | Événements écrits dans la transaction métier ; relais `FOR UPDATE SKIP LOCKED` déclenché par beat ; envoi à Celery de l'identifiant seul |
| Réseau | `modules/network/` | Routeurs (identifiants API chiffrés uniquement), Wi-Fi Zones, cible déchiffrée réservée aux opérations réseau |
| Passerelle RouterOS | `mikrotik/` | Contrat typé (aucune commande brute), faux routeur fidèle aux règles RouterOS utiles, triple verrou de connexion |
| API | `main.py`, `api/` | `/health/live`, `/health/ready`, erreurs RFC 9457, identifiant de requête |
| Migrations | `migrations/versions/` | `0001_socle`, `0002_acces`, `0003_reseau` ; RLS forcée sur chaque table d'organisation ; journaux en ajout seul ; fonctions d'entrée `SECURITY DEFINER` |
| Exploitation | `cli.py`, `deploy/postgres/`, `Dockerfile`, `../docker-compose.yml`, `scripts/test-services.sh` | Création d'organisation, rotation des secrets, rôles PostgreSQL, image, pile locale, services de test sans Docker |
| CI | `.github/workflows/mikrozone-backend.yml` | ruff, mypy strict, import-linter, tests (couverture ≥ 85 %), contrôles SQL du schéma, construction et démarrage de l'image |

Correspondance avec le plan de migrations : M00 sans objet (aucun schéma existant dans ce
dépôt) ; M01 → `0001_socle` ; M02 + M03 → `0002_acces` ; M04 → `0003_reseau` (sans colonnes
héritées à contracter). Deux ajouts anticipés : `hotspots.checkout_public_id` (prévu en M15, créé
avec la table pour éviter une migration de plus) et la fonction `iam_resolve_invitation`
(ajoutée aussi au schéma de référence).

## 3. Garanties vérifiées

**86 tests pytest** (41 unitaires, 45 d'intégration sur PostgreSQL et Redis réels) et les
**46 contrôles SQL** du schéma de référence, tous passés. Couverture : 89 % (modules métier de
89 à 98 %). ruff, mypy strict et les 3 contrats import-linter passent.

| Exigence | Preuve |
|---|---|
| Isolation multi-tenant | Sans contexte, rien n'est visible ; une organisation ne lit, ne modifie ni ne supprime rien d'une autre ; une clé composite empêche de pointer vers le membre d'une autre organisation ; une session ne peut servir un acteur d'une autre organisation ; le rôle applicatif ne contourne pas la RLS (vérifié au démarrage) |
| Toute table d'organisation est protégée | Test qui liste les tables sans RLS forcée : seules `platform_staff` et `alembic_version` (sans organisation) |
| Migrations fiables | Montée, descente complète, remontée à chaque exécution ; modèles et migrations identiques (comparaison Alembic) ; colonnes, types et nullabilité identiques au schéma de référence validé |
| Contrôle d'accès côté serveur | Hiérarchie (un manager ne gère ni le propriétaire ni un autre manager), permissions non accordables refusées, support jamais sur les soldes ou les codes, suspension effective immédiatement, organisation suspendue bloquée |
| Liaison Telegram vérifiée | Jeton à usage unique, stocké en empreinte, expirant ; un compte Telegram ne prend pas deux identités dans une organisation ; un même compte dans deux organisations a deux contextes distincts |
| Confirmations | Usage unique, liées à leur auteur, expirantes, refusées si l'action ou son contenu diffère du récapitulatif |
| Double validation | Le demandeur ne valide pas sa propre demande (service et contrainte en base) ; le validateur doit avoir la permission de l'action |
| Secrets | Le mot de passe du routeur n'apparaît nulle part en clair (routeurs, secrets, audit, outbox) ; un chiffré recopié sur une autre ligne ne se déchiffre pas ; une autre organisation ne le lit pas ; rotation de clé |
| Outbox | Un événement n'existe que si la transaction est validée ; un échec de publication est retenté ; trois relais concurrents publient 60 événements exactement une fois |
| Garde-fous routeur | Faux routeur par défaut ; refus sans `MZ_ROUTER_NETWORK_ENABLED` ; refus sans routeur actif et validé ; la base refuse un routeur actif sans validation ; faux routeur interdit en production |

Essai de bout en bout avec les vrais processus : `mikrozone bootstrap-org` → événement dans
l'outbox → beat → relais → worker Celery → traitement ; API sous uvicorn → `/health/ready` 200.

## 4. Défauts trouvés et corrigés pendant le lot

| Défaut | Détecté par | Correction |
|---|---|---|
| Le worker ne chargeait pas toutes les tables : le relais échouait (`NoReferencedTableError`) alors que les tests passaient | Essai de bout en bout | Le conteneur enregistre tous les modèles ; test de non-régression qui importe chaque point d'entrée dans un processus vierge (échoue sans le correctif) |
| Une erreur de doublon convertie en `ConflictError` annulait toute la transaction, y compris les écritures précédentes | Test d'intégration | Points de sauvegarde (`SAVEPOINT`) autour des écritures pouvant échouer ; test qui le vérifie |
| Une métadonnée d'audit nommée `action` entrait en conflit avec un paramètre | Test d'intégration | Paramètres positionnels uniquement |
| Nom de clé étrangère de 69 caractères (PostgreSQL tronque à 63 en silence) | Contrôle des noms | Nom explicite |
| Plusieurs instructions SQL dans un seul appel refusées par asyncpg | Première migration | Une instruction par appel |

## 5. Non vérifié dans cet environnement

- **Construction de l'image Docker et `docker compose up`** : pas de démon Docker ici. La CI
  construit l'image, applique les migrations et interroge `/health/ready` sur le conteneur.
- **Exécution du workflow GitHub Actions** : écrit et validé syntaxiquement, pas encore exécuté.
- **Aucun routeur réel** : conformément aux contraintes, seul le faux routeur a été utilisé.

## 6. Utilisation

```bash
cd mikrozone/backend
uv sync                                   # dépendances
scripts/test-services.sh start            # PostgreSQL + Redis jetables (ou docker compose)
source .test-services.env
uv run pytest                             # 86 tests
uv run ruff check src tests migrations && uv run mypy && uv run lint-imports
scripts/test-services.sh stop
```

Pile complète : `docker compose up --build` depuis `mikrozone/` ; création d'une organisation :
`docker compose run --rm api mikrozone bootstrap-org --name … --slug … --owner-name …
--owner-telegram-id …`.

## 7. Critères de sortie du lot 0

| Critère (rapport d'architecture §10) | État |
|---|---|
| Code existant inchangé fonctionnellement | Sans objet : code existant non fourni (§8) |
| Tests d'accès croisé verts | ✔ |
| Secrets des routeurs chiffrés | ✔ (aucune colonne de mot de passe en clair ; vérifié) |
| CI (ruff, mypy, import-linter) | ✔ en local ; workflow prêt |

## 8. Raccordement au code existant (dès qu'il est fourni)

1. Audit du code réel ; mise à jour des hypothèses H1–H8.
2. Choix : intégrer ce socle dans le projet existant (recommandé : ses modules sont autonomes)
   ou migrer les fonctions existantes dans ce socle.
3. Révision de raccordement : `alembic stamp` sur le schéma existant, puis révisions
   d'expansion vers les tables de ce lot ; migration des mots de passe de routeurs vers le
   coffre ; contraction ultérieure.
4. Bot Aiogram existant : branchement sur `actor_for_telegram` et les services (lot 3).

## 9. Prochaine étape : lot 1 (grand livre et revendeurs)

Révisions M05–M06, comptes revendeurs, rechargements manuels avec confirmation et double
validation, tests de concurrence par l'API. Décisions utiles avant de commencer : Q2 (vente à
crédit), Q3 (commissions en solde utilisable ou à verser), Q5 (seuils de double validation).
