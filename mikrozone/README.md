# MikroZone AI

SaaS de gestion des Wi-Fi Zones (MikroTik RouterOS Hotspot) : portails captifs locaux, tickets,
revendeurs, paiements, administration par Telegram. Marché initial : Niger.

## Architecture V2 (proposition en attente de validation)

Commencer par le rapport : **[docs/v2/00-rapport.md](docs/v2/00-rapport.md)**.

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
