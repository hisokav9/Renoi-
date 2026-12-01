# 03 — Schéma de base de données actualisé

La référence exacte est le fichier exécutable [`schema/schema_v2.sql`](schema/schema_v2.sql)
(PostgreSQL 16, 61 tables, 59 politiques RLS). Ce document en donne la lecture : domaines,
relations, écarts avec la spécification V2.1 et garanties apportées par la base elle-même.

## 1. Conventions

| Sujet | Règle |
|---|---|
| Identifiants | UUID v7 générés par l'application (triés dans le temps, non devinables). Journaux à fort volume : `bigint` auto-incrémenté |
| Tenant | `organization_id NOT NULL` sur toute table métier ; `UNIQUE (organization_id, id)` sur chaque table référencée ; clés étrangères composites `(organization_id, x_id)` |
| Montants | `bigint` en unité mineure (`*_minor`), devise `char(3)` ; pourcentages en points de base |
| Dates | `timestamptz` ; périodes de validité en `tstzrange` |
| États | `text` + `CHECK (… IN (…))` (évolutif sans type énuméré à migrer) |
| Journaux | Ajout seul garanti par déclencheur (`mz_forbid_mutation`) et par les droits du rôle applicatif |
| Données sensibles | Codes de tickets, numéros de téléphone, adresses MAC des acheteurs : empreinte HMAC (+ chiffré si une relecture est nécessaire) |
| Nommage | Conventions de contraintes SQLAlchemy reprises d'EdTech (`pk_`, `fk_`, `uq_`, `ck_`, `ix_`) dans les migrations |

## 2. Vue par domaine

### 2.1 Organisations, accès, réseau

```mermaid
erDiagram
    organizations ||--o{ members : "emploie"
    members ||--o{ member_permissions : "reçoit"
    members ||--o{ member_hotspot_scopes : "limité à"
    members ||--o{ member_invitations : "invité par lien"
    organizations ||--o{ routers : "possède"
    routers ||--o| wireguard_peers : "tunnel"
    routers ||--o{ router_enrollment_tokens : "enrôlement"
    routers ||--o{ hotspots : "héberge (Wi-Fi Zone)"
    routers ||--o{ router_operations : "reçoit"
    router_operations ||--o{ router_operation_events : "journal"
    routers ||--o{ router_backups : "sauvegardes"
    routers ||--o{ router_health_snapshots : "santé"
    organizations ||--o{ secrets : "chiffrés"
    organizations ||--o{ action_confirmations : ""
    organizations ||--o{ approval_requests : ""
    organizations ||--o{ audit_logs : ""
```

### 2.2 Hotspot, tickets, ventes

```mermaid
erDiagram
    routers ||--o{ hotspot_user_profiles : "profils RouterOS"
    hotspots ||--o{ offers : "forfaits"
    hotspot_user_profiles ||--o{ offers : "applique"
    offers ||--o{ voucher_batches : "lots"
    voucher_batches ||--o{ vouchers : "contient"
    vouchers ||--o{ voucher_events : "historique"
    vouchers ||--o| hotspot_users : "compte sur le routeur"
    hotspot_users ||--o{ hotspot_sessions : "sessions"
    vouchers ||--o{ voucher_assignments : "attributions"
    vouchers ||--o| sales : "vente confirmée (0 ou 1)"
    voucher_batches ||--o{ voucher_print_jobs : "impressions"
```

### 2.3 Revendeurs et grand livre

```mermaid
erDiagram
    members ||--o| resellers : "est"
    resellers ||--o{ reseller_hotspots : "zones"
    resellers ||--o{ reseller_prices : "prix de gros"
    resellers ||--o{ voucher_batches : "achète"
    resellers ||--o{ topup_requests : "rechargements"
    resellers ||--o{ reseller_payouts : "versements"
    resellers ||--o{ ledger_accounts : "portefeuille, réserve, commissions"
    ledger_accounts ||--|| ledger_account_balances : "solde"
    ledger_transactions ||--|{ ledger_entries : "≥ 2 écritures équilibrées"
    ledger_accounts ||--o{ ledger_entries : ""
    commission_rules ||--o{ commission_accruals : "appliquée"
    sales ||--o{ commission_accruals : "génère"
```

### 2.4 Paiements, portail, Mikhmon, abonnements

```mermaid
erDiagram
    payment_provider_accounts ||--o{ payment_intents : ""
    payment_provider_accounts ||--o{ webhook_receipts : "boîte de réception"
    payment_intents ||--o{ payment_events : "historique"
    payment_intents ||--o| vouchers : "ticket émis"
    payment_intents ||--o{ refunds : ""
    reconciliation_runs ||--o{ reconciliation_items : ""
    portal_themes ||--o{ portal_theme_versions : "versions figées"
    portal_themes ||--o{ portal_assets : "images"
    portal_theme_versions ||--o{ portal_builds : "paquets"
    portal_builds ||--o{ portal_deployments : "publications"
    routers ||--o{ mikhmon_detections : ""
    import_jobs ||--o{ import_items : "plan"
    saas_plans ||--o{ subscriptions : ""
    subscriptions ||--o{ subscription_invoices : ""
```

## 3. Inventaire des tables

| Module | Tables | Nouvelles / modifiées |
|---|---|---|
| organizations | `organizations`, `members`, `member_permissions`, `member_hotspot_scopes`, `member_invitations`, `action_confirmations`, `approval_requests`, `platform_staff`, `support_access_grants` | 2 modifiées, 7 nouvelles |
| audit | `audit_logs` | nouvelle (ou modifiée si elle existe) |
| infra | `secrets`, `outbox_events`, `idempotency_records` | nouvelles |
| network | `routers`, `router_enrollment_tokens`, `wireguard_peers`, `hotspots`, `router_health_snapshots` | 1 modifiée, 4 nouvelles |
| mikrotik | `router_operations`, `router_operation_events`, `router_backups` | nouvelles |
| hotspot | `hotspot_user_profiles`, `offers`, `hotspot_users`, `hotspot_sessions` | nouvelles |
| ledger | `ledger_accounts`, `ledger_account_balances`, `ledger_transactions`, `ledger_entries` (+ vue `ledger_balance_drift`) | nouvelles |
| vouchers | `voucher_batches`, `vouchers`, `voucher_assignments`, `voucher_events`, `voucher_print_jobs` | nouvelles |
| sales | `sales` | nouvelle |
| resellers | `resellers`, `reseller_hotspots`, `reseller_prices`, `topup_requests`, `reseller_payouts`, `commission_rules`, `commission_accruals` (+ vue `reseller_wallets`) | nouvelles |
| payments | `payment_provider_accounts`, `payment_intents`, `payment_events`, `webhook_receipts`, `refunds`, `reconciliation_runs`, `reconciliation_items` | nouvelles |
| captive_portal | `portal_themes`, `portal_theme_versions`, `portal_assets`, `portal_builds`, `portal_deployments` | nouvelles |
| mikhmon_compat | `mikhmon_detections`, `import_jobs`, `import_items` | nouvelles |
| billing | `saas_plans`, `subscriptions`, `subscription_invoices`, `usage_counters` | nouvelles |

## 4. Écarts avec le modèle de la spécification V2.1 (§2)

Le modèle proposé couvre toutes les tables de la spécification ; certaines sont renommées ou
généralisées.

| Spécification | Proposition V2 | Raison |
|---|---|---|
| `resellers.assigned_hotspot_id` | Table `reseller_hotspots` | Un revendeur peut servir plusieurs zones (spécification §1.1) |
| `wallet_accounts` | Comptes `ledger_accounts` du revendeur + vue `reseller_wallets` | Un seul modèle de comptes pour tout le grand livre ; le portefeuille se lit, il ne se modifie pas |
| `ledger_transactions.status` | Supprimé | Une transaction est soit enregistrée, soit absente. Les états « en attente » vivent dans les objets métier (lot, rechargement) ; la réservation est une écriture |
| `ledger_entries(amount_minor, direction)` | Identique + `organization_id` ; montant strictement positif | Clé composite et contrôle d'équilibre |
| `commission_rules.profile_id` | `offer_id` | Le forfait commercial (prix, durée) est distinct du profil technique RouterOS |
| `commission_rules.rule_type/rule_value` | Identique + `trigger_event`, `beneficiary_role`, `valid_during` | Déclencheur explicite (spécification §1.5) ; règles datées sans chevauchement |
| `voucher_batches.profile_id` | `offer_id` + `purpose`, `unit_price_minor`, liens vers les écritures | Lots de stock, de revendeur, de vente en ligne et d'import |
| `reseller_sales` | `sales` (canal `reseller`, `counter`, `online`, `import`) | Une seule notion de vente pour les rapports et les commissions (vendeurs et revendeurs) |
| `audit_logs.actor_member_id` | + `actor_type`, `channel`, `request_id` | Actions système, routeur et prestataire tracées aussi |
| — | `vouchers` (table explicite) | La spécification la suppose sans la décrire |
| `hotspot_id` (Wi-Fi Zone) | `hotspots` = un serveur Hotspot RouterOS sur un routeur | Correspondance directe avec l'objet configuré ; une zone sur plusieurs routeurs viendra avec une table de regroupement si le besoin apparaît |

## 5. Garanties portées par la base

Ces règles ne dépendent pas de la discipline du code ; elles sont vérifiées par
[`schema/tests/run_schema_checks.sh`](schema/tests/run_schema_checks.sh) (46 contrôles, tous passés
sur PostgreSQL 16.15).

| Exigence | Mécanisme | Contrôle |
|---|---|---|
| Un achat concurrent ne peut pas dépenser deux fois le même solde | Solde mis à jour par déclencheur (verrou de ligne) + `CHECK balance_minor >= floor_minor` | Deux sessions simultanées de 800 sur 1 000 : la seconde est bloquée puis refusée |
| Les soldes se recalculent à partir du ledger | Vue `ledger_balance_drift` | Vide après tous les scénarios |
| Écritures jamais supprimées ni réécrites | Déclencheurs `UPDATE`/`DELETE`/`TRUNCATE` + droits | Trois tentatives refusées |
| Transactions équilibrées | Déclencheur de contrainte différé (débit = crédit, ≥ 2 lignes, une devise) | Déséquilibre et transaction vide refusés |
| Chaque opération a un identifiant idempotent | `UNIQUE (organization_id, idempotency_key)` | Rejeu refusé |
| Une annulation produit une écriture inverse, une seule | Type `reversal` + index unique sur `reverses_transaction_id` | Seconde annulation refusée |
| Un lot échoué libère la réservation (jamais capture et libération) | `CHECK (capture_tx_id IS NULL OR release_tx_id IS NULL)` | — |
| Une commission n'est créditée qu'une fois | `UNIQUE (voucher_id, beneficiary_role)` | — |
| Règle de commission applicable unique | Contrainte d'exclusion sur la portée et la période | Chevauchement refusé |
| Un ticket généré n'est pas une vente | Ventes dans `sales` uniquement ; une seule vente confirmée par ticket | Seconde vente refusée |
| Aucun accès avant confirmation du paiement | `succeeded` exige `verified_by` ; ticket seulement sur paiement confirmé | Deux tentatives refusées |
| Aucun routeur actif sans validation | `CHECK (status <> 'active' OR connection_approved_at IS NOT NULL)` | Refusé |
| Isolation entre organisations | Clés composites + RLS forcée + fonctions d'entrée minimales | 13 contrôles (lecture, écriture, mise à jour, suppression, vues, droits) + 3 sur les points d'entrée |
| Double validation | `decided_by <> requested_by` | Auto-validation refusée |
| Un propriétaire actif par organisation | Index unique partiel | Second propriétaire refusé |

## 6. Index principaux

Tous les index demandés par la spécification (`organization_id`, `reseller_id`, `status`,
`created_at`) sont présents, sous forme composite adaptée aux requêtes réelles :

- listes paginées par organisation : `(organization_id, created_at DESC)` ou
  `(organization_id, status, created_at)` ;
- vues revendeur : `(organization_id, reseller_id, status)` sur `vouchers`,
  `(organization_id, reseller_id, sold_at DESC)` sur `sales` ;
- files de travail : index partiels (`router_operations` en attente, `payment_intents` en cours,
  `outbox_events` non publiés, sessions ouvertes, comptes avec expiration).

## 7. Volumes et conservation

| Table | Croissance estimée (par zone active) | Politique |
|---|---|---|
| `hotspot_sessions` | Plusieurs centaines par jour | Partitionnement mensuel dès qu'une table dépasse ~10 millions de lignes ; MAC et IP purgées après la durée légale retenue (à valider, R-07) |
| `router_health_snapshots` | 1 440 par routeur et par jour | Agrégation horaire au-delà de 7 jours |
| `vouchers`, `voucher_events` | Milliers par mois | Conservés (traçabilité) ; codes chiffrés effaçables après expiration |
| `ledger_*`, `audit_logs` | Faible | Conservation longue (obligations comptables), jamais purgés par l'application |
| `webhook_receipts` | Faible | Corps chiffrés purgés après 12 mois |
