# MikroZone AI

SaaS de gestion des Wi-Fi Zones (MikroTik RouterOS Hotspot) : portails captifs locaux, tickets,
revendeurs, paiements, administration par Telegram. Marché initial : Niger.

## État

| Étape | Statut | Document |
|---|---|---|
| Architecture V2 | Validée | [docs/v2/00-rapport.md](docs/v2/00-rapport.md) |
| Lot 0 — Fondations | Livré | [docs/v2/lots/lot-0.md](docs/v2/lots/lot-0.md) |
| Lot 1 — Grand livre et revendeurs | Livré | [docs/v2/lots/lot-1.md](docs/v2/lots/lot-1.md) |
| Lot 2 — Bot Telegram (@Mikrozonebot) | Livré, en démonstration | [docs/v2/lots/lot-2.md](docs/v2/lots/lot-2.md) |
| Lot 3 — Tickets, ventes, commissions | Livré, en démonstration | [docs/v2/lots/lot-3.md](docs/v2/lots/lot-3.md) |
| Lot 4 — Connexion des routeurs | Prochain (après accord écrit) | — |

## Architecture V2

| Document | Contenu |
|---|---|
| [00-rapport.md](docs/v2/00-rapport.md) | Synthèse, fichiers concernés, décisions à valider, prochaines étapes |
| [01-audit.md](docs/v2/01-audit.md) | Audit de l'existant et hypothèses à vérifier |
| [02-architecture.md](docs/v2/02-architecture.md) | Architecture technique cible |
| [03-schema-base-de-donnees.md](docs/v2/03-schema-base-de-donnees.md) | Modèle de données commenté |
| [04-plan-migrations.md](docs/v2/04-plan-migrations.md) | Séquence de migrations |
| [05-interfaces-modules.md](docs/v2/05-interfaces-modules.md) | Contrats entre modules, événements, API, commandes Telegram |
| [06-decisions.md](docs/v2/06-decisions.md) | Décisions techniques et questions métier |
| [07-risques.md](docs/v2/07-risques.md) | Registre des risques |
| [schema/schema_v2.sql](docs/v2/schema/schema_v2.sql) | Schéma cible exécutable (PostgreSQL 16) |

## Vérifier le schéma

Prérequis : PostgreSQL 16 (`initdb`, `pg_ctl`, `psql`). Le script crée une instance jetable,
charge le schéma, exécute les 46 contrôles puis supprime l'instance.

```bash
mikrozone/docs/v2/schema/tests/run_schema_checks.sh
```

## Backend

Code : [`backend/`](backend). Prérequis : Python 3.12+, [uv](https://docs.astral.sh/uv/),
PostgreSQL 16 et Redis (ou Docker).

```bash
cd mikrozone/backend
uv sync
scripts/test-services.sh start && source .test-services.env   # services jetables sans Docker
uv run pytest
uv run ruff check src tests migrations && uv run mypy && uv run lint-imports
scripts/test-services.sh stop
```

Pile complète avec Docker : `docker compose up --build` depuis `mikrozone/`. Aucun routeur réel
n'est contacté : faux routeur par défaut, et `MZ_ROUTER_NETWORK_ENABLED=false`.

Worker (opérations routeur, notifications) : `uv run celery -A mikrozone.worker.main worker -B
-Q default --concurrency 1`. Avec le routeur simulé, gardez un seul processus de travail : son
état vit en mémoire.

### Bot Telegram

```bash
# Développement ou petit serveur sans HTTPS (le jeton vient du gestionnaire de secrets) :
MZ_TELEGRAM_BOT_TOKEN=… uv run mikrozone bot-polling
# Production : webhook HTTPS protégé par un secret.
MZ_PUBLIC_BASE_URL=https://… MZ_TELEGRAM_WEBHOOK_SECRET=… uv run mikrozone bot-set-webhook
# Nouvelle organisation : lien de prise de possession pour le propriétaire.
uv run mikrozone bootstrap-org --name "Ma Wi-Fi Zone" --slug ma-zone --owner-name "Propriétaire"
```

Après un redémarrage de la machine de développement : `scripts/test-services.sh resume`.
