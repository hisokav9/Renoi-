# 04 — Plan de migrations

Les migrations sont écrites **module par module, au moment où le module est développé**, jamais
en bloc. Le schéma cible [`schema/schema_v2.sql`](schema/schema_v2.sql) sert d'oracle : en CI, la
base obtenue par `alembic upgrade head` est comparée à ce schéma.

## 1. Principes

1. **Expansion puis contraction.** Une modification de table existante se fait en deux temps :
   ajout compatible avec l'ancien code (colonnes nullables ou avec valeur par défaut, contraintes
   `NOT VALID` puis `VALIDATE`), déploiement du code, puis retrait de l'ancien dans une révision
   ultérieure. Le code existant ne casse jamais entre deux déploiements.
2. **Pas de donnée chiffrée dans Alembic.** Une migration qui a besoin de la clé maîtresse (mots
   de passe des routeurs) est une commande applicative idempotente, encadrée par deux révisions.
3. **Chaque révision active la RLS sur ses propres tables** (fonction utilitaire
   `enable_tenant_rls(table)`), au lieu d'une activation globale à la fin.
4. **Sécurité d'exécution** : `SET lock_timeout = '5s'` et `statement_timeout` dans chaque
   révision ; index créés `CONCURRENTLY` sur les tables existantes volumineuses ; contrôles
   préalables qui échouent avec un message clair (doublons, valeurs de rôle inconnues).
5. **Réversibilité** : toute révision d'expansion a un `downgrade` ; une révision de contraction
   est précédée d'une sauvegarde et documentée comme non réversible.
6. **Rôles PostgreSQL** (`mz_migrator`, `mz_app`, `mz_system`) : créés par l'infrastructure, pas
   par Alembic (objets de niveau cluster). Les révisions posent les droits
   (`ALTER DEFAULT PRIVILEGES`, `REVOKE UPDATE, DELETE` sur les journaux).

## 2. Séquence

| Rév. | Lot | Contenu | Nature | Réversible |
|---|---|---|---|---|
| M00 | 0 | Référence de l'existant : `alembic stamp` si Alembic est déjà en place, sinon révision initiale reproduisant le schéma actuel à l'identique | Référence | — |
| M01 | 0 | Socle : extension `btree_gist`, fonctions `mz_forbid_mutation`, `mz_any`, `app_current_org` ; tables `secrets`, `outbox_events`, `idempotency_records`, `audit_logs` (ou évolution de l'existante) ; droits par défaut | Expansion | Oui |
| M02 | 0 | `organizations` : `status`, `country_code`, `currency`, `timezone`, `settings` (valeurs par défaut Niger). `members` : `status`, correspondance des rôles existants vers `owner/manager/seller/reseller/support`, `UNIQUE (organization_id, id)`, `UNIQUE (organization_id, telegram_user_id)`, un propriétaire actif. RLS sur les deux tables | Expansion + données | Oui |
| M03 | 0 | `member_permissions`, `member_invitations`, `action_confirmations`, `approval_requests`, `platform_staff`, `support_access_grants` ; fonction `iam_memberships_for_telegram` | Expansion | Oui |
| M04 | 0 | `routers` : `status` (existants → `pending_enrollment`), `health`, `connection_approved_*`, `api_credential_secret_id`, `tls_cert_sha256`, informations matérielles ; **anciennes colonnes conservées**. Table `hotspots` (zones) + `member_hotspot_scopes`. Puis commande `mikrozone secrets migrate-router-credentials` | Expansion + commande | Oui |
| M05 | 1 | Grand livre : `ledger_accounts`, `ledger_account_balances`, `ledger_transactions`, `ledger_entries`, déclencheurs d'équilibre, de solde et d'ajout seul, vue `ledger_balance_drift` | Expansion | Oui |
| M06 | 1 | Revendeurs : `resellers`, `reseller_hotspots`, `topup_requests` (sans la clé vers les paiements), `reseller_payouts`, vue `reseller_wallets` | Expansion | Oui |
| M07 | 2 | Opérations routeur : `router_operations`, `router_operation_events`, `router_backups` | Expansion | Oui |
| M08 | 2 | Hotspot : `hotspot_user_profiles`, `offers`, `hotspot_users`, `hotspot_sessions` | Expansion | Oui |
| M09 | 2 | Tickets : `voucher_batches`, `vouchers`, `voucher_assignments`, `voucher_events`, `voucher_print_jobs` | Expansion | Oui |
| M10 | 2 | Ventes et commissions : `sales` (sans la clé vers les paiements), `reseller_prices`, `commission_rules`, `commission_accruals` | Expansion | Oui |
| M11 | 3 | Schéma `reporting` : vues d'indicateurs (entonnoir créés/attribués/vendus/activés par jour, performance revendeur, chiffre d'affaires par canal) | Expansion | Oui |
| M12 | 4 | Tunnel et santé : `wireguard_peers`, `router_enrollment_tokens`, `router_health_snapshots` ; fonction `routers_resolve_enrollment` | Expansion | Oui |
| M13 | 4 | **Contraction** `routers` : suppression de l'adresse publique et du mot de passe en clair, après vérification que tous les routeurs ont un secret chiffré ou ont été réenrôlés | Contraction | Non (sauvegarde préalable) |
| M14 | 6 | Mikhmon : `mikhmon_detections`, `import_jobs`, `import_items` | Expansion | Oui |
| M15 | 7 | Portail : `portal_themes`, `portal_theme_versions`, `portal_assets`, `portal_builds`, `portal_deployments` ; `hotspots.checkout_public_id` ; fonction `checkout_resolve_hotspot` | Expansion | Oui |
| M16 | 9 | Paiements : `payment_provider_accounts`, `payment_intents`, `payment_events`, `webhook_receipts`, `refunds`, `reconciliation_*` ; clés vers les paiements ajoutées à `topup_requests` et `sales` ; fonction `payments_resolve_provider_account` | Expansion | Oui |
| M17 | 10 | Abonnements : `saas_plans` (offres initiales), `subscriptions`, `subscription_invoices`, `usage_counters` ; organisations existantes → abonnement « fondateur » sans échéance ; clé `payment_intents.subscription_invoice_id` | Expansion + données | Oui |

### Réalisé

| Lot | Révisions appliquées | Écart |
|---|---|---|
| 0 | `0001_socle` (M01), `0002_acces` (M02 + M03), `0003_reseau` (M04) | M00 sans objet : aucun schéma existant dans ce dépôt, les tables sont créées sous leur forme V2. `hotspots.checkout_public_id` créé dès M04. Fonction `iam_resolve_invitation` ajoutée. Voir [lots/lot-0.md](lots/lot-0.md) |
| 1 | `0004_grand_livre` (M05), `0005_revendeurs` (M06) | Soldes encore mieux protégés que dans le schéma de référence initial : créés par la base (`ledger_open_balance`), modifiés seulement par le déclencheur `SECURITY DEFINER` ; l'application ne peut changer que le plancher (ligne de crédit). Index unique : une double validation ne couvre qu'une transaction. Schéma de référence mis à jour. Voir [lots/lot-1.md](lots/lot-1.md) |

## 3. Points d'attention sur les tables existantes

| Table | Risque | Traitement |
|---|---|---|
| `organizations` | Identifiant entier au lieu d'UUID (H2) | Décision au lot 0 : conserver l'entier dans toutes les nouvelles tables, ou migrer vers UUID **avant** M02 (révision dédiée, toutes les clés étrangères réécrites) |
| `members` | Rôles existants différents ; doublons Telegram dans une même organisation ; plusieurs propriétaires | Contrôle préalable listant les cas ; table de correspondance des rôles validée avant exécution ; la révision échoue plutôt que de deviner |
| `routers` | Mots de passe en clair ; routeurs joints par adresse publique | Commande de migration des secrets ; routeurs existants en `pending_enrollment` ; le code existant continue d'utiliser les anciennes colonnes jusqu'au lot 4 ; contraction M13 seulement quand aucun routeur n'en dépend |
| Bot existant | Gestionnaires qui lisent directement les tables | Ils continuent de fonctionner (expansion) ; ils sont réécrits sur les services au lot 3 |

## 4. Procédure par révision

1. Écriture de la révision et de son `downgrade`.
2. CI : base vide → `upgrade head` → comparaison avec `schema_v2.sql` (portion livrée) →
   `downgrade -1` → `upgrade head` ; vérifications de la révision (équivalent des
   [schema/tests](schema/tests)) ; tests d'intégration du module.
3. Génération du SQL (`alembic upgrade --sql`) relue par une seconde personne pour les révisions
   de données et de contraction.
4. Répétition sur une copie récente de la production (dès qu'il y en a une), avec mesure de durée.
5. Sauvegarde, application, vérifications post-migration (comptages, `ledger_balance_drift` vide,
   politiques RLS présentes sur toute table portant `organization_id`).

## 5. Contrôles automatiques permanents

- Toute table portant `organization_id` a la RLS activée et forcée avec une politique
  `tenant_isolation` (requête sur `pg_class` et `pg_policies`).
- Le rôle applicatif n'a ni `UPDATE` ni `DELETE` sur `ledger_*`, `audit_logs`, `*_events`.
- Toute clé étrangère entre tables métier est composite et inclut `organization_id`. Exceptions
  listées et justifiées : références à `organizations` elle-même et aux tables de plateforme
  (`saas_plans`, `platform_staff`, `payment_provider_accounts` dont les comptes de la plateforme
  n'ont pas d'organisation).
- Aucune colonne contenant un secret en clair : les noms `password`, `secret`, `token`, `api_key`
  n'apparaissent que sous forme de référence chiffrée (`*_secret_id` vers `secrets`) ou
  d'empreinte (`*_sha256`, `*_hmac`).
