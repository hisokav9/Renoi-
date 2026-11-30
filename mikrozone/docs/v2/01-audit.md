# 01 — Audit de la structure actuelle

Date : 30 novembre 2026 · Périmètre : tout ce qui est accessible depuis cette session.

## 1. Constat principal : le code MikroZone n'est pas dans le dépôt audité

Le cahier des charges indique que le projet initial existe (FastAPI, Aiogram 3, PostgreSQL, Redis,
Docker Compose, entités `Organization`, `Member` et `Router`). **Aucun de ces éléments n'a été
trouvé.**

| Emplacement examiné | Contenu réel | Lien avec MikroZone |
|---|---|---|
| `hisokav9/Renoi-`, branche `main` (et `ccr-c09f55f5-y28tik`, identique) | Portfolio React/Vite/Three.js (`src/`), jeu « Fada Royale » (`fada-royale/`) | Aucun |
| Branche `claude/new-session-v5020g` (PR #1, fermée) | Évolutions de Fada Royale | Aucun |
| Branche `ccr-56ffb0a6-iub1tu` (PR #2, ouverte) | Plateforme EdTech IA : FastAPI, Celery, PostgreSQL, Redis, bot Telegram, grand livre de crédits | **Pas MikroZone**, mais même auteur, même pile et mêmes conventions : référence utile (§3) |
| Recherche de code GitHub (`aiogram`, `fastapi`, `MikroZone`, `routeros`) | Aucun résultat | — |
| Dépôts `Renoi-site`, `Site-web-renoi-`, `renoi.studi0`, `renoi.studio` | Non attachés à cette session ; leurs noms désignent des sites web | Non examinés |

**Conséquence.** Cette livraison est construite sur les fondations *décrites* et non sur du code
lu. Toutes les hypothèses sur l'existant sont listées au §4 ; chacune doit être confrontée au code
réel avant la première migration (lot 0, voir [04-plan-migrations.md](04-plan-migrations.md)).
Aucun fichier existant n'a été modifié par cette livraison.

## 2. Ce qui a été ajouté par cette livraison

```
mikrozone/
├── README.md
└── docs/v2/
    ├── 00-rapport.md                 synthèse pour validation
    ├── 01-audit.md                   ce document
    ├── 02-architecture.md            architecture technique cible
    ├── 03-schema-base-de-donnees.md  modèle de données commenté
    ├── 04-plan-migrations.md         séquence de migrations
    ├── 05-interfaces-modules.md      contrats entre modules, événements, API, bot
    ├── 06-decisions.md               décisions techniques (format ADR)
    ├── 07-risques.md                 registre des risques
    └── schema/
        ├── schema_v2.sql             schéma cible exécutable (PostgreSQL 16)
        └── tests/                    46 vérifications automatiques du schéma
```

## 3. Éléments réutilisables du backend EdTech (PR #2)

Le backend EdTech applique déjà plusieurs exigences de MikroZone. Les reprendre (en copiant le
code, pas en partageant un paquet entre les deux produits) réduit le risque et le délai.

| Élément EdTech | Fichier | Réutilisation proposée pour MikroZone |
|---|---|---|
| SQLAlchemy 2 asynchrone, conventions de nommage des contraintes, UUID v7 | `infra/db.py`, `core/ids.py` | Identique |
| Alembic avec révisions datées | `migrations/` | Identique |
| Grand livre de crédits : verrou de ligne, clé d'idempotence, jamais de découvert, testé en concurrence | `modules/credits/` | Principes repris ; **modèle étendu en double entrée** (exigé par la spécification §1.4) |
| Permissions plutôt que noms de rôles ; rôle relu à chaque requête ; 404 sur la ressource d'autrui | `modules/auth/permissions.py` | Repris, complété par la portée organisation et zones |
| Journal d'audit | `modules/audit/` | Repris, enrichi (canal, type d'acteur, identifiant de requête) et protégé en ajout seul |
| Vérification des signatures Telegram, jetons JWT courts, rafraîchissement tournant | `modules/auth/` | Pour la future interface web privée |
| Webhook Telegram protégé par jeton secret, déduplication par `update_id` dans Redis | `modules/telegram/`, `api/routes/telegram.py` | Repris **avec Aiogram 3** (imposé ici ; EdTech utilise un client maison) |
| Celery sur Redis, état en PostgreSQL, bail et battement de cœur, tâche de récupération | `modules/jobs/`, `worker/` | Modèle repris pour les opérations routeur (`router_operations`) |
| Erreurs RFC 9457, journaux structurés expurgés, métriques Prometheus, Sentry sans données personnelles | `core/` | Identique |
| Tests d'intégration sur une vraie base PostgreSQL, faux serveur Telegram | `tests/` | Identique ; ajout d'un faux routeur RouterOS |
| ruff, mypy strict, pytest, uv | `pyproject.toml` | Identique |

Différence importante : EdTech se déploie sur Render (conteneurs managés). **MikroZone a besoin
d'une machine virtuelle** pour le concentrateur WireGuard (UDP entrant, `NET_ADMIN`), ce que ce
type d'hébergement ne permet pas (risque R-14).

## 4. Hypothèses sur l'existant à vérifier

| # | Hypothèse | Si elle est fausse |
|---|---|---|
| H1 | SQLAlchemy 2 (asynchrone, asyncpg) et Alembic sont en place | Lot 0 : introduire Alembic par une révision de référence (`alembic stamp`) avant toute évolution |
| H2 | `Organization(id, name, …)` avec identifiant UUID | Si entier : garder l'entier ou migrer vers UUID avant les nouvelles tables (décision à prendre au lot 0) |
| H3 | `Member(id, organization_id, telegram_user_id, role, …)` = appartenance d'un compte Telegram à une organisation | Si `Member` est global (une personne, plusieurs organisations) : ajouter une table d'appartenance, `members` devient l'identité |
| H4 | `Router` stocke une adresse, un port, un identifiant et **un mot de passe**, peut-être en clair | Migration en deux temps vers `secrets` chiffrés (révision M03) puis suppression de la colonne |
| H5 | Aiogram 3 en mode *polling* ou *webhook* ; pas de stockage FSM persistant | Passage au webhook derrière FastAPI et stockage FSM dans Redis |
| H6 | Pas encore de Celery | Ajout des processus `worker` et `beat` à Docker Compose |
| H7 | Aucune connexion RouterOS active en production | Si des routeurs sont déjà joints par adresse publique : plan de bascule vers le tunnel, routeur par routeur, avec validation |
| H8 | Pas de données de production | S'il en existe : sauvegarde complète et migrations testées sur une copie avant application |

## 5. Écart entre l'existant supposé et la cible

| Domaine | Existant supposé | Cible V2 | Écart |
|---|---|---|---|
| Organisations et membres | Entités de base | Rôles, permissions, portée par zone, invitations, confirmations, double validation | Important |
| Routeurs | Fiche et identifiants | Tunnel WireGuard, enrôlement, opérations typées, sauvegardes, santé | Très important |
| Hotspot, tickets, impression | — | Module complet | À créer |
| Revendeurs, grand livre, commissions | — | Module complet | À créer |
| Paiements | — | Module complet + API d'achat appelée depuis le portail | À créer |
| Portail captif | — | Constructeur, paquet versionné, publication sûre | À créer |
| Compatibilité Mikhmon | — | Détection, import, coexistence | À créer |
| Abonnements SaaS | — | Offres, droits, facturation | À créer |
| Sécurité transverse | Inconnue | RLS, secrets chiffrés, audit en ajout seul, VPN | À créer ou à renforcer |

## 6. Ce qu'il faut pour compléter l'audit

1. L'accès au dépôt MikroZone (ou une archive du code) : attacher le dépôt à la session suffit.
2. La liste des routeurs déjà connectés, s'il y en a, avec modèle et version RouterOS.
3. Le fichier `docker-compose.yml` et la configuration de déploiement actuels.

Une fois le code disponible, l'audit sera repris fichier par fichier avec : inventaire des modèles
et des migrations, couverture de tests, gestion des secrets, contrôle d'accès dans les
gestionnaires Aiogram, dépendances et versions, puis mise à jour des hypothèses ci-dessus et du
plan de migrations.
