-- =====================================================================================
-- MikroZone AI V2 — schéma cible de référence (PostgreSQL 16)
-- =====================================================================================
-- Statut : PROPOSITION soumise à validation. Ce fichier n'est pas une migration : il décrit
-- l'état final visé. Les migrations Alembic seront écrites module par module à partir de lui
-- (voir ../04-plan-migrations.md). Il est exécutable et vérifié par tests/schema_checks.sql.
--
-- Conventions
--   * Identifiants : UUID v7 générés par l'application (pas de valeur par défaut en base).
--   * Montants : bigint en unité mineure de la devise (XOF : 0 décimale). Jamais de flottant.
--   * Toute table métier porte organization_id ; les références entre tables métier passent
--     par des clés étrangères composites (organization_id, x_id) : une ligne ne peut pas
--     désigner une ligne d'une autre organisation, même par erreur de code.
--   * Row-Level Security sur toutes les tables portant organization_id (section 12).
--   * Tables marquées « existante » : Organization, Member, Router du projet initial ; les
--     colonnes ajoutées en V2 sont signalées « V2 ». Leur forme réelle reste à confronter au
--     code existant (voir ../01-audit.md).
-- =====================================================================================

CREATE EXTENSION IF NOT EXISTS btree_gist;   -- contraintes d'exclusion sur périodes de validité

-- Valeur « tous » dans les contraintes d'exclusion (colonnes nullables = règle générique).
CREATE FUNCTION mz_any() RETURNS uuid LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT '00000000-0000-0000-0000-000000000000'::uuid $$;

-- Empêche toute modification ou suppression (journaux en ajout seul).
CREATE FUNCTION mz_forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% est en ajout seul (opération % refusée)', TG_TABLE_NAME, TG_OP
    USING ERRCODE = 'insufficient_privilege';
END $$;

-- =====================================================================================
-- 1. Organisations, membres, droits
-- =====================================================================================

CREATE TABLE organizations (                                   -- existante
  id            uuid PRIMARY KEY,
  name          text NOT NULL,
  slug          text NOT NULL UNIQUE,
  status        text NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'suspended', 'closed')),          -- V2
  country_code  char(2) NOT NULL DEFAULT 'NE',                                -- V2
  currency      char(3) NOT NULL DEFAULT 'XOF',                               -- V2
  timezone      text NOT NULL DEFAULT 'Africa/Niamey',                        -- V2
  settings      jsonb NOT NULL DEFAULT '{}'::jsonb,                           -- V2 (schéma Pydantic)
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE members (                                         -- existante
  id                uuid PRIMARY KEY,
  organization_id   uuid NOT NULL REFERENCES organizations (id),
  telegram_user_id  bigint,              -- NULL tant que l'invitation n'est pas acceptée
  display_name      text NOT NULL,
  role              text NOT NULL
                    CHECK (role IN ('owner', 'manager', 'seller', 'reseller', 'support')),
  status            text NOT NULL DEFAULT 'active'
                    CHECK (status IN ('invited', 'active', 'suspended', 'removed')),  -- V2
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),                                               -- V2 (FK composites)
  UNIQUE (organization_id, telegram_user_id)                                  -- V2
);
CREATE INDEX ix_members_telegram_user_id ON members (telegram_user_id);
-- Un seul propriétaire actif par organisation ; le transfert est une procédure auditée.
CREATE UNIQUE INDEX uq_members_one_owner ON members (organization_id)
  WHERE role = 'owner' AND status <> 'removed';

-- Permissions accordées en plus du rôle (ex. un manager autorisé à valider les rechargements).
CREATE TABLE member_permissions (
  organization_id  uuid NOT NULL,
  member_id        uuid NOT NULL,
  permission       text NOT NULL,
  granted_by       uuid NOT NULL,
  granted_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (member_id, permission),
  FOREIGN KEY (organization_id, member_id)  REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, granted_by) REFERENCES members (organization_id, id)
);

-- Lien d'invitation Telegram (t.me/<bot>?start=<jeton>) : seule l'empreinte est stockée.
CREATE TABLE member_invitations (
  id                        uuid PRIMARY KEY,
  organization_id           uuid NOT NULL,
  member_id                 uuid NOT NULL,
  token_sha256              bytea NOT NULL UNIQUE,
  expires_at                timestamptz NOT NULL,
  used_at                   timestamptz,
  used_by_telegram_user_id  bigint,
  created_by                uuid NOT NULL,
  created_at                timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, member_id)  REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, created_by) REFERENCES members (organization_id, id)
);

-- Secrets chiffrés (chiffrement enveloppe AES-256-GCM côté application).
-- Données associées (AAD) = id || organization_id || purpose : un chiffré copié vers une autre
-- ligne ou une autre organisation devient indéchiffrable.
CREATE TABLE secrets (
  id               uuid PRIMARY KEY,
  organization_id  uuid REFERENCES organizations (id),   -- NULL = secret de la plateforme
  purpose          text NOT NULL CHECK (purpose IN (
                     'router_api_password', 'router_backup_password',
                     'payment_credentials', 'payment_webhook_secret')),
  key_id           text NOT NULL,          -- version de la clé maîtresse (rotation)
  nonce            bytea NOT NULL,
  ciphertext       bytea NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  rotated_at       timestamptz,
  UNIQUE (organization_id, id)
);

-- Confirmation explicite d'une action sensible (récapitulatif puis « Confirmer »).
CREATE TABLE action_confirmations (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL REFERENCES organizations (id),
  actor_member_id  uuid NOT NULL,
  action           text NOT NULL,
  payload          jsonb NOT NULL,
  payload_sha256   bytea NOT NULL,         -- l'action exécutée doit correspondre à l'empreinte
  status           text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'confirmed', 'cancelled', 'expired')),
  expires_at       timestamptz NOT NULL,
  decided_at       timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  FOREIGN KEY (organization_id, actor_member_id) REFERENCES members (organization_id, id)
);

-- Double validation (quatre yeux) au-delà d'un seuil : ajustements, remboursements, rechargements.
CREATE TABLE approval_requests (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL REFERENCES organizations (id),
  action           text NOT NULL,
  subject_type     text NOT NULL,
  subject_id       uuid NOT NULL,
  amount_minor     bigint,
  reason           text NOT NULL,
  requested_by     uuid NOT NULL,
  decided_by       uuid,
  status           text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
  expires_at       timestamptz NOT NULL,
  decided_at       timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  FOREIGN KEY (organization_id, requested_by) REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, decided_by)   REFERENCES members (organization_id, id),
  CHECK (decided_by IS NULL OR decided_by <> requested_by)
);

-- Personnel MikroZone (hors organisations). Accès à un tenant seulement par autorisation datée.
CREATE TABLE platform_staff (
  id                uuid PRIMARY KEY,
  telegram_user_id  bigint NOT NULL UNIQUE,
  role              text NOT NULL CHECK (role IN ('platform_admin', 'platform_support')),
  status            text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
  created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE support_access_grants (
  id                    uuid PRIMARY KEY,
  organization_id       uuid NOT NULL REFERENCES organizations (id),
  staff_id              uuid NOT NULL REFERENCES platform_staff (id),
  granted_by_member_id  uuid NOT NULL,
  scope                 text NOT NULL CHECK (scope IN ('read_only', 'network_operations')),
  expires_at            timestamptz NOT NULL,
  revoked_at            timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, granted_by_member_id) REFERENCES members (organization_id, id)
);

CREATE TABLE audit_logs (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  organization_id  uuid REFERENCES organizations (id),   -- NULL : action de plateforme
  actor_type       text NOT NULL
                   CHECK (actor_type IN ('member', 'platform_staff', 'system', 'router', 'provider')),
  actor_member_id  uuid,
  actor_ref        text,                   -- identifiant du personnel, nom de la tâche système…
  channel          text NOT NULL CHECK (channel IN ('telegram', 'api', 'worker', 'webhook', 'cli')),
  action           text NOT NULL,          -- ex. reseller.suspend, ledger.adjustment, portal.publish
  resource_type    text NOT NULL,
  resource_id      text,
  metadata         jsonb NOT NULL DEFAULT '{}'::jsonb,   -- jamais de secret ni de code de ticket
  request_id       text,
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_audit_logs_org_created ON audit_logs (organization_id, created_at DESC);
CREATE INDEX ix_audit_logs_resource ON audit_logs (organization_id, resource_type, resource_id);
CREATE TRIGGER trg_audit_logs_append_only BEFORE UPDATE OR DELETE ON audit_logs
  FOR EACH ROW EXECUTE FUNCTION mz_forbid_mutation();

-- =====================================================================================
-- 2. Réseau : routeurs, tunnel WireGuard, Wi-Fi Zones, opérations
-- =====================================================================================

CREATE TABLE routers (                                         -- existante
  id                        uuid PRIMARY KEY,
  organization_id           uuid NOT NULL REFERENCES organizations (id),
  name                      text NOT NULL,
  -- V2 : plus d'adresse publique ni de mot de passe en clair. Le routeur n'est joint que par
  -- son adresse de tunnel (wireguard_peers.tunnel_ip) ; les identifiants API sont dans secrets.
  status                    text NOT NULL DEFAULT 'pending_enrollment'
                            CHECK (status IN ('pending_enrollment', 'enrolled', 'active',
                                              'disabled', 'decommissioned')),               -- V2
  health                    text NOT NULL DEFAULT 'unknown'
                            CHECK (health IN ('unknown', 'online', 'degraded', 'offline')), -- V2
  connection_approved_at    timestamptz,     -- garde-fou : aucune action réseau avant validation
  connection_approved_by    uuid,
  api_username              text,
  api_credential_secret_id  uuid,
  api_port                  integer NOT NULL DEFAULT 8729,            -- API-SSL
  tls_cert_sha256           bytea,           -- certificat API-SSL épinglé à l'enrôlement
  board_name                text,
  serial_number             text,
  architecture              text,
  routeros_version          text,
  storage_prefix            text,            -- '' ou 'flash/' selon le modèle
  last_seen_at              timestamptz,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, name),
  FOREIGN KEY (organization_id, connection_approved_by)  REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, api_credential_secret_id) REFERENCES secrets (organization_id, id),
  CHECK (status <> 'active' OR connection_approved_at IS NOT NULL)
);

CREATE TABLE router_enrollment_tokens (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL,
  router_id        uuid NOT NULL,
  token_sha256     bytea NOT NULL UNIQUE,
  expires_at       timestamptz NOT NULL,
  used_at          timestamptz,
  created_by       uuid NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, router_id)  REFERENCES routers (organization_id, id),
  FOREIGN KEY (organization_id, created_by) REFERENCES members (organization_id, id)
);

-- La clé privée WireGuard est générée et reste sur le routeur ; seule la clé publique est ici.
CREATE TABLE wireguard_peers (
  id                 uuid PRIMARY KEY,
  organization_id    uuid NOT NULL,
  router_id          uuid NOT NULL,
  public_key         text NOT NULL UNIQUE,
  tunnel_ip          inet NOT NULL UNIQUE,
  status             text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'revoked')),
  last_handshake_at  timestamptz,
  created_at         timestamptz NOT NULL DEFAULT now(),
  revoked_at         timestamptz,
  FOREIGN KEY (organization_id, router_id) REFERENCES routers (organization_id, id)
);
CREATE UNIQUE INDEX uq_wireguard_peers_router_live ON wireguard_peers (router_id)
  WHERE status <> 'revoked';

-- Wi-Fi Zone = un serveur Hotspot RouterOS (/ip hotspot) sur un routeur.
CREATE TABLE hotspots (
  id                     uuid PRIMARY KEY,
  organization_id        uuid NOT NULL,
  router_id              uuid NOT NULL,
  name                   text NOT NULL,              -- nom commercial
  ros_server_name        text NOT NULL,              -- /ip hotspot name
  ros_profile_name       text NOT NULL,              -- /ip hotspot profile name
  active_html_directory  text,                       -- répertoire du portail actuellement servi
  fallback_portal_url    text,                       -- URL locale de secours (ex. http://wifi.lan/login)
  checkout_public_id     text UNIQUE,                -- identifiant non secret embarqué dans le portail
                                                     -- pour l'API d'achat ; NULL = vente en ligne fermée
  status                 text NOT NULL DEFAULT 'draft'
                         CHECK (status IN ('draft', 'active', 'suspended', 'archived')),
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (router_id, ros_server_name),
  FOREIGN KEY (organization_id, router_id) REFERENCES routers (organization_id, id)
);

-- Restriction d'un membre (manager, vendeur, support) à certaines zones.
CREATE TABLE member_hotspot_scopes (
  organization_id  uuid NOT NULL,
  member_id        uuid NOT NULL,
  hotspot_id       uuid NOT NULL,
  PRIMARY KEY (member_id, hotspot_id),
  FOREIGN KEY (organization_id, member_id)  REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, hotspot_id) REFERENCES hotspots (organization_id, id)
);

-- Toute action sur un routeur est une opération typée, validée, journalisée, rejouable sans effet.
CREATE TABLE router_operations (
  id                      uuid PRIMARY KEY,
  organization_id         uuid NOT NULL,
  router_id               uuid NOT NULL,
  action                  text NOT NULL,       -- catalogue fermé, ex. hotspot.user.upsert
  action_version          smallint NOT NULL DEFAULT 1,
  mutating                boolean NOT NULL,    -- modifie la configuration du routeur
  params                  jsonb NOT NULL,      -- validé par le schéma de l'action ; aucun secret
  idempotency_key         text NOT NULL,
  status                  text NOT NULL CHECK (status IN (
                            'pending_confirmation', 'queued', 'running', 'verifying', 'succeeded',
                            'failed', 'compensating', 'rolled_back', 'cancelled')),
  confirmation_id         uuid,
  requested_by_member_id  uuid,
  requested_by_system     text,                -- ex. payments.auto_activation
  attempts                smallint NOT NULL DEFAULT 0,
  max_attempts            smallint NOT NULL DEFAULT 5,
  lease_owner             text,
  lease_expires_at        timestamptz,
  not_before              timestamptz,
  result                  jsonb,
  error_code              text,
  error_detail            text,
  parent_operation_id     uuid,
  created_at              timestamptz NOT NULL DEFAULT now(),
  started_at              timestamptz,
  finished_at             timestamptz,
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, idempotency_key),
  FOREIGN KEY (organization_id, router_id)              REFERENCES routers (organization_id, id),
  FOREIGN KEY (organization_id, confirmation_id)        REFERENCES action_confirmations (organization_id, id),
  FOREIGN KEY (organization_id, requested_by_member_id) REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, parent_operation_id)    REFERENCES router_operations (organization_id, id),
  CHECK (requested_by_member_id IS NOT NULL OR requested_by_system IS NOT NULL)
);
CREATE INDEX ix_router_operations_queue ON router_operations (router_id, status, created_at);
-- Un seul changement de configuration à la fois par routeur (les lectures restent parallèles).
CREATE UNIQUE INDEX uq_router_operations_one_mutation ON router_operations (router_id)
  WHERE mutating AND status IN ('running', 'verifying', 'compensating');

CREATE TABLE router_operation_events (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  organization_id  uuid NOT NULL,
  operation_id     uuid NOT NULL,
  kind             text NOT NULL,     -- queued, started, step_done, retry, verified, failed…
  data             jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, operation_id) REFERENCES router_operations (organization_id, id)
);
CREATE INDEX ix_router_operation_events_op ON router_operation_events (operation_id, id);
CREATE TRIGGER trg_router_operation_events_append_only BEFORE UPDATE OR DELETE
  ON router_operation_events FOR EACH ROW EXECUTE FUNCTION mz_forbid_mutation();

CREATE TABLE router_backups (
  id                  uuid PRIMARY KEY,
  organization_id     uuid NOT NULL,
  router_id           uuid NOT NULL,
  kind                text NOT NULL CHECK (kind IN ('binary', 'export', 'hotspot_directory')),
  reason              text NOT NULL CHECK (reason IN ('pre_change', 'scheduled', 'manual')),
  operation_id        uuid,
  storage_key         text NOT NULL,
  sha256              bytea NOT NULL,
  size_bytes          bigint NOT NULL CHECK (size_bytes >= 0),
  encryption          text NOT NULL CHECK (encryption IN ('routeros_aes', 'envelope')),
  password_secret_id  uuid,
  routeros_version    text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  expires_at          timestamptz,
  FOREIGN KEY (organization_id, router_id)          REFERENCES routers (organization_id, id),
  FOREIGN KEY (organization_id, operation_id)       REFERENCES router_operations (organization_id, id),
  FOREIGN KEY (organization_id, password_secret_id) REFERENCES secrets (organization_id, id)
);
CREATE INDEX ix_router_backups_router ON router_backups (router_id, created_at DESC);

CREATE TABLE router_health_snapshots (
  organization_id   uuid NOT NULL,
  router_id         uuid NOT NULL,
  observed_at       timestamptz NOT NULL,
  reachable         boolean NOT NULL,
  cpu_load_pct      smallint,
  free_memory       bigint,
  free_storage      bigint,
  uptime_s          bigint,
  active_sessions   integer,
  details           jsonb NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (router_id, observed_at),
  FOREIGN KEY (organization_id, router_id) REFERENCES routers (organization_id, id)
);

-- =====================================================================================
-- 3. Gestion Hotspot (équivalent fonctionnel de Mikhmon)
-- =====================================================================================

-- Profils utilisateur RouterOS (/ip hotspot user profile) : propres à un routeur.
CREATE TABLE hotspot_user_profiles (
  id                       uuid PRIMARY KEY,
  organization_id          uuid NOT NULL,
  router_id                uuid NOT NULL,
  ros_name                 text NOT NULL,
  ros_id                   text,              -- .id RouterOS, peut changer après restauration
  rate_limit               text,              -- syntaxe RouterOS (ex. 2M/2M) validée côté application
  shared_users             smallint NOT NULL DEFAULT 1 CHECK (shared_users >= 1),
  session_timeout_s        integer,
  idle_timeout_s           integer,
  keepalive_timeout_s      integer,
  address_pool             text,
  on_login_script_version  text,              -- script MikroZone versionné ; jamais de script libre
  ownership                text NOT NULL DEFAULT 'mikrozone'
                           CHECK (ownership IN ('mikrozone', 'mikhmon', 'external')),
  sync_status              text NOT NULL DEFAULT 'pending'
                           CHECK (sync_status IN ('pending', 'synced', 'drifted', 'error', 'missing_on_router')),
  synced_at                timestamptz,
  created_at               timestamptz NOT NULL DEFAULT now(),
  updated_at               timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (router_id, ros_name),
  FOREIGN KEY (organization_id, router_id) REFERENCES routers (organization_id, id)
);

-- Forfaits (offres commerciales). Spécification : « profile_id » → offer_id.
CREATE TABLE offers (
  id                uuid PRIMARY KEY,
  organization_id   uuid NOT NULL,
  hotspot_id        uuid NOT NULL,
  user_profile_id   uuid NOT NULL,
  code              text NOT NULL,             -- court, ex. J1
  name              text NOT NULL,             -- ex. Pass 24 h
  price_minor       bigint NOT NULL CHECK (price_minor >= 0),   -- prix public
  currency          char(3) NOT NULL DEFAULT 'XOF',
  validity_s        integer CHECK (validity_s > 0),         -- durée calendaire après 1re connexion
  uptime_limit_s    integer CHECK (uptime_limit_s > 0),     -- temps cumulé (limit-uptime)
  data_limit_bytes  bigint CHECK (data_limit_bytes > 0),    -- volume (limit-bytes-total)
  visible_on_portal boolean NOT NULL DEFAULT true,
  sellable_online   boolean NOT NULL DEFAULT false,
  status            text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
  sort_order        smallint NOT NULL DEFAULT 0,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (hotspot_id, code),
  FOREIGN KEY (organization_id, hotspot_id)      REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, user_profile_id) REFERENCES hotspot_user_profiles (organization_id, id),
  CHECK (validity_s IS NOT NULL OR uptime_limit_s IS NOT NULL OR data_limit_bytes IS NOT NULL)
);

-- =====================================================================================
-- 4. Grand livre (double entrée, ajout seul)
-- =====================================================================================

CREATE TABLE ledger_accounts (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL REFERENCES organizations (id),
  kind             text NOT NULL CHECK (kind IN (
                     'reseller_wallet',        -- passif : crédit utilisable du revendeur
                     'reseller_reserved',      -- passif : crédit bloqué pendant un achat de lot
                     'reseller_receivable',    -- actif : dû par un revendeur en dépôt-vente
                     'commission_payable',     -- passif : commissions dues au bénéficiaire
                     'sales_revenue',          -- produit
                     'commission_expense',     -- charge
                     'cash_clearing',          -- actif : encaissements manuels à rapprocher
                     'provider_clearing',      -- actif : fonds chez le prestataire de paiement
                     'adjustments')),          -- contrepartie des corrections exceptionnelles
  owner_type       text CHECK (owner_type IN ('reseller', 'member', 'provider_account')),
  owner_id         uuid,
  currency         char(3) NOT NULL,
  normal_side      text NOT NULL CHECK (normal_side IN ('debit', 'credit')),
  status           text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'frozen', 'closed')),
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE NULLS NOT DISTINCT (organization_id, kind, owner_type, owner_id, currency),
  CHECK ((owner_type IS NULL) = (owner_id IS NULL))
);

-- Solde matérialisé, tenu à jour par déclencheur à chaque écriture ; recalculable (section 4bis).
CREATE TABLE ledger_account_balances (
  account_id       uuid PRIMARY KEY,
  organization_id  uuid NOT NULL,
  balance_minor    bigint NOT NULL DEFAULT 0,  -- dans le sens normal du compte
  floor_minor      bigint DEFAULT 0,           -- 0, -plafond si crédit autorisé, NULL = sans plancher
  version          bigint NOT NULL DEFAULT 0,
  updated_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, account_id) REFERENCES ledger_accounts (organization_id, id),
  CHECK (floor_minor IS NULL OR balance_minor >= floor_minor)
);

CREATE TABLE ledger_transactions (
  id                       uuid PRIMARY KEY,
  organization_id          uuid NOT NULL REFERENCES organizations (id),
  idempotency_key          text NOT NULL,
  type                     text NOT NULL CHECK (type IN (
                             'topup', 'reserve', 'capture', 'release', 'commission_accrual',
                             'commission_reversal', 'refund', 'adjustment', 'sale',
                             'settlement', 'payout', 'reversal')),
  reference_type           text,            -- voucher_batch, sale, topup_request, payment_intent…
  reference_id             uuid,
  reverses_transaction_id  uuid,
  memo                     text,
  actor_member_id          uuid,
  approval_request_id      uuid,
  created_at               timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, idempotency_key),
  FOREIGN KEY (organization_id, reverses_transaction_id) REFERENCES ledger_transactions (organization_id, id),
  FOREIGN KEY (organization_id, actor_member_id)         REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, approval_request_id)     REFERENCES approval_requests (organization_id, id),
  CHECK (type <> 'adjustment' OR memo IS NOT NULL),
  CHECK ((type = 'reversal') = (reverses_transaction_id IS NOT NULL))
);
CREATE INDEX ix_ledger_transactions_reference ON ledger_transactions (organization_id, reference_type, reference_id);
-- Une écriture ne peut être annulée qu'une seule fois.
CREATE UNIQUE INDEX uq_ledger_transactions_single_reversal ON ledger_transactions (reverses_transaction_id)
  WHERE reverses_transaction_id IS NOT NULL;
-- Une double validation ne couvre qu'une seule transaction.
CREATE UNIQUE INDEX uq_ledger_transactions_approval ON ledger_transactions (approval_request_id)
  WHERE approval_request_id IS NOT NULL;

CREATE TABLE ledger_entries (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  organization_id  uuid NOT NULL,
  transaction_id   uuid NOT NULL,
  account_id       uuid NOT NULL,
  direction        text NOT NULL CHECK (direction IN ('debit', 'credit')),
  amount_minor     bigint NOT NULL CHECK (amount_minor > 0),
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, transaction_id) REFERENCES ledger_transactions (organization_id, id),
  FOREIGN KEY (organization_id, account_id)     REFERENCES ledger_accounts (organization_id, id)
);
CREATE INDEX ix_ledger_entries_account ON ledger_entries (account_id, id);
CREATE INDEX ix_ledger_entries_transaction ON ledger_entries (transaction_id);

-- Équilibre : débits = crédits, au moins deux écritures, une seule devise. Vérifié à la fin de
-- la transaction SQL (contrainte différée), donc après l'insertion de toutes les lignes.
CREATE FUNCTION ledger_check_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  tx uuid; d bigint; c bigint; n int; cur int;
BEGIN
  -- Les deux branches ne peuvent pas figurer dans une même expression : NEW n'a pas les mêmes
  -- colonnes selon la table qui déclenche.
  IF TG_TABLE_NAME = 'ledger_entries' THEN tx := NEW.transaction_id; ELSE tx := NEW.id; END IF;
  SELECT coalesce(sum(e.amount_minor) FILTER (WHERE e.direction = 'debit'), 0),
         coalesce(sum(e.amount_minor) FILTER (WHERE e.direction = 'credit'), 0),
         count(*), count(DISTINCT a.currency)
    INTO d, c, n, cur
    FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id
   WHERE e.transaction_id = tx;
  IF n < 2 OR d <> c OR cur <> 1 THEN
    RAISE EXCEPTION 'transaction % déséquilibrée (débit %, crédit %, % écritures, % devises)',
      tx, d, c, n, cur USING ERRCODE = 'check_violation';
  END IF;
  RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER trg_ledger_entries_balanced AFTER INSERT ON ledger_entries
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ledger_check_balanced();
CREATE CONSTRAINT TRIGGER trg_ledger_transactions_balanced AFTER INSERT ON ledger_transactions
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ledger_check_balanced();

-- Mise à jour du solde à chaque écriture. Le verrou de ligne posé par l'UPDATE sérialise les
-- opérations concurrentes sur un même compte ; le CHECK floor_minor refuse tout découvert, même
-- si deux achats arrivent en même temps. L'application insère les écritures dans l'ordre des
-- account_id pour éviter les interblocages.
-- SECURITY DEFINER : l'application n'a aucun droit sur balance_minor (lot 1) ; seule cette
-- fonction, déclenchée par une écriture validée, le modifie.
CREATE FUNCTION ledger_apply_entry() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  side text; acct_status text;
BEGIN
  SELECT normal_side, status INTO side, acct_status FROM ledger_accounts WHERE id = NEW.account_id;
  IF acct_status <> 'open' THEN
    RAISE EXCEPTION 'compte % non ouvert (%)', NEW.account_id, acct_status USING ERRCODE = 'check_violation';
  END IF;
  UPDATE ledger_account_balances
     SET balance_minor = balance_minor
                         + CASE WHEN NEW.direction = side THEN NEW.amount_minor ELSE -NEW.amount_minor END,
         version = version + 1,
         updated_at = now()
   WHERE account_id = NEW.account_id;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'solde absent pour le compte %', NEW.account_id USING ERRCODE = 'foreign_key_violation';
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER trg_ledger_entries_apply AFTER INSERT ON ledger_entries
  FOR EACH ROW EXECUTE FUNCTION ledger_apply_entry();

-- Chaque compte reçoit son solde à la création (plancher 0 pour les comptes revendeur) ;
-- l'application ne peut ni créer ni modifier un solde, seulement son plancher (lot 1).
CREATE FUNCTION ledger_open_balance() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  INSERT INTO ledger_account_balances (account_id, organization_id, balance_minor, floor_minor)
  VALUES (NEW.id, NEW.organization_id, 0,
          CASE WHEN NEW.kind IN ('reseller_wallet', 'reseller_reserved', 'commission_payable')
               THEN 0 ELSE NULL END);
  RETURN NULL;
END $$;
CREATE TRIGGER trg_ledger_accounts_open_balance AFTER INSERT ON ledger_accounts
  FOR EACH ROW EXECUTE FUNCTION ledger_open_balance();

CREATE TRIGGER trg_ledger_entries_append_only BEFORE UPDATE OR DELETE ON ledger_entries
  FOR EACH ROW EXECUTE FUNCTION mz_forbid_mutation();
CREATE TRIGGER trg_ledger_transactions_append_only BEFORE UPDATE OR DELETE ON ledger_transactions
  FOR EACH ROW EXECUTE FUNCTION mz_forbid_mutation();
CREATE TRIGGER trg_ledger_entries_no_truncate BEFORE TRUNCATE ON ledger_entries
  FOR EACH STATEMENT EXECUTE FUNCTION mz_forbid_mutation();
CREATE TRIGGER trg_ledger_transactions_no_truncate BEFORE TRUNCATE ON ledger_transactions
  FOR EACH STATEMENT EXECUTE FUNCTION mz_forbid_mutation();

-- 4bis. Contrôle : écart entre solde matérialisé et solde recalculé depuis les écritures.
CREATE VIEW ledger_balance_drift WITH (security_invoker = true) AS
SELECT a.organization_id, a.id AS account_id, a.kind, b.balance_minor AS stored_minor,
       coalesce(sum(CASE WHEN e.direction = a.normal_side THEN e.amount_minor
                         ELSE -e.amount_minor END), 0) AS recomputed_minor
  FROM ledger_accounts a
  JOIN ledger_account_balances b ON b.account_id = a.id
  LEFT JOIN ledger_entries e ON e.account_id = a.id
 GROUP BY a.organization_id, a.id, a.kind, b.balance_minor
HAVING b.balance_minor <> coalesce(sum(CASE WHEN e.direction = a.normal_side THEN e.amount_minor
                                            ELSE -e.amount_minor END), 0);

-- =====================================================================================
-- 5. Revendeurs (le portefeuille est une vue sur le grand livre)
-- =====================================================================================

CREATE TABLE resellers (
  id                          uuid PRIMARY KEY,
  organization_id             uuid NOT NULL,
  member_id                   uuid NOT NULL,
  code                        text NOT NULL,          -- identifiant court affiché, ex. R-0042
  display_name                text NOT NULL,
  status                      text NOT NULL DEFAULT 'pending'
                              CHECK (status IN ('pending', 'active', 'suspended', 'closed')),
  commercial_model            text NOT NULL DEFAULT 'prepaid_wholesale'
                              CHECK (commercial_model IN ('prepaid_wholesale', 'consignment')),
  credit_limit_minor          bigint NOT NULL DEFAULT 0 CHECK (credit_limit_minor >= 0),
  max_lot_quantity            integer NOT NULL DEFAULT 200 CHECK (max_lot_quantity > 0),
  daily_purchase_limit_minor  bigint CHECK (daily_purchase_limit_minor > 0),
  status_reason               text,
  suspended_at                timestamptz,
  closed_at                   timestamptz,
  created_by                  uuid NOT NULL,
  created_at                  timestamptz NOT NULL DEFAULT now(),
  updated_at                  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, code),
  UNIQUE (organization_id, member_id),
  FOREIGN KEY (organization_id, member_id)  REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, created_by) REFERENCES members (organization_id, id),
  CHECK (status <> 'suspended' OR suspended_at IS NOT NULL),
  CHECK (status <> 'closed' OR closed_at IS NOT NULL)
);

-- Spécification : resellers.assigned_hotspot_id → relation N-N (un revendeur, plusieurs zones).
CREATE TABLE reseller_hotspots (
  organization_id  uuid NOT NULL,
  reseller_id      uuid NOT NULL,
  hotspot_id       uuid NOT NULL,
  PRIMARY KEY (reseller_id, hotspot_id),
  FOREIGN KEY (organization_id, reseller_id) REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, hotspot_id)  REFERENCES hotspots (organization_id, id)
);

-- Prix de gros et prix de détail conseillé, par forfait et éventuellement par revendeur.
CREATE TABLE reseller_prices (
  id                     uuid PRIMARY KEY,
  organization_id        uuid NOT NULL,
  offer_id               uuid NOT NULL,
  reseller_id            uuid,                 -- NULL = tous les revendeurs
  wholesale_price_minor  bigint NOT NULL CHECK (wholesale_price_minor >= 0),
  retail_price_minor     bigint NOT NULL,
  valid_during           tstzrange NOT NULL,
  created_by             uuid NOT NULL,
  created_at             timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, offer_id)    REFERENCES offers (organization_id, id),
  FOREIGN KEY (organization_id, reseller_id) REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, created_by)  REFERENCES members (organization_id, id),
  CHECK (retail_price_minor >= wholesale_price_minor),
  EXCLUDE USING gist (organization_id WITH =, offer_id WITH =,
                      (coalesce(reseller_id, mz_any())) WITH =, valid_during WITH &&)
);

-- Portefeuille revendeur (spécification : wallet_accounts) = vue sur les comptes du grand livre.
CREATE VIEW reseller_wallets WITH (security_invoker = true) AS
SELECT r.organization_id, r.id AS reseller_id, w.currency,
       wb.balance_minor AS available_minor,
       coalesce(rb.balance_minor, 0) AS reserved_minor,
       coalesce(cb.balance_minor, 0) AS commission_payable_minor,
       wb.floor_minor
  FROM resellers r
  JOIN ledger_accounts w ON w.organization_id = r.organization_id AND w.owner_type = 'reseller'
                        AND w.owner_id = r.id AND w.kind = 'reseller_wallet'
  JOIN ledger_account_balances wb ON wb.account_id = w.id
  LEFT JOIN ledger_accounts ra ON ra.organization_id = r.organization_id AND ra.owner_type = 'reseller'
                              AND ra.owner_id = r.id AND ra.kind = 'reseller_reserved'
                              AND ra.currency = w.currency
  LEFT JOIN ledger_account_balances rb ON rb.account_id = ra.id
  LEFT JOIN ledger_accounts ca ON ca.organization_id = r.organization_id AND ca.owner_type = 'reseller'
                              AND ca.owner_id = r.id AND ca.kind = 'commission_payable'
                              AND ca.currency = w.currency
  LEFT JOIN ledger_account_balances cb ON cb.account_id = ca.id;

CREATE TABLE topup_requests (
  id                     uuid PRIMARY KEY,
  organization_id        uuid NOT NULL,
  reseller_id            uuid NOT NULL,
  amount_minor           bigint NOT NULL CHECK (amount_minor > 0),
  currency               char(3) NOT NULL,
  method                 text NOT NULL CHECK (method IN ('manual_cash', 'manual_transfer', 'mobile_money')),
  external_reference     text,
  proof_storage_key      text,
  status                 text NOT NULL DEFAULT 'pending'
                         CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
  requested_by           uuid NOT NULL,
  decided_by             uuid,
  decided_at             timestamptz,
  rejection_reason       text,
  approval_request_id    uuid,
  payment_intent_id      uuid,          -- FK ajoutée après la section paiements
  ledger_transaction_id  uuid,
  idempotency_key        text NOT NULL,
  created_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, idempotency_key),
  FOREIGN KEY (organization_id, reseller_id)           REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, requested_by)          REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, decided_by)            REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, approval_request_id)   REFERENCES approval_requests (organization_id, id),
  FOREIGN KEY (organization_id, ledger_transaction_id) REFERENCES ledger_transactions (organization_id, id),
  CHECK (status <> 'approved' OR ledger_transaction_id IS NOT NULL),
  CHECK (method = 'mobile_money' OR external_reference IS NOT NULL)
);
-- Une même référence de paiement ne peut pas créditer deux fois.
CREATE UNIQUE INDEX uq_topup_requests_reference ON topup_requests (organization_id, method, external_reference)
  WHERE external_reference IS NOT NULL AND status IN ('pending', 'approved');

CREATE TABLE reseller_payouts (
  id                     uuid PRIMARY KEY,
  organization_id        uuid NOT NULL,
  reseller_id            uuid NOT NULL,
  kind                   text NOT NULL CHECK (kind IN ('commission', 'wallet_withdrawal', 'consignment_settlement')),
  amount_minor           bigint NOT NULL CHECK (amount_minor > 0),
  status                 text NOT NULL DEFAULT 'pending'
                         CHECK (status IN ('pending', 'approved', 'paid', 'rejected')),
  reference              text,
  approved_by            uuid,
  ledger_transaction_id  uuid,
  idempotency_key        text NOT NULL,
  created_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, idempotency_key),
  FOREIGN KEY (organization_id, reseller_id)           REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, approved_by)           REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, ledger_transaction_id) REFERENCES ledger_transactions (organization_id, id),
  CHECK (status <> 'paid' OR ledger_transaction_id IS NOT NULL)
);

-- =====================================================================================
-- 6. Tickets (vouchers) et lots
-- =====================================================================================

CREATE TABLE voucher_batches (
  id                     uuid PRIMARY KEY,
  organization_id        uuid NOT NULL,
  hotspot_id             uuid NOT NULL,
  offer_id               uuid NOT NULL,
  reseller_id            uuid,                  -- NULL : stock de l'organisation
  purpose                text NOT NULL CHECK (purpose IN ('stock', 'reseller_lot', 'online_sale', 'import')),
  quantity               integer NOT NULL CHECK (quantity BETWEEN 1 AND 5000),
  unit_price_minor       bigint NOT NULL CHECK (unit_price_minor >= 0),   -- prix de gros pour un lot revendeur
  total_amount_minor     bigint NOT NULL,
  currency               char(3) NOT NULL,
  status                 text NOT NULL DEFAULT 'draft' CHECK (status IN (
                           'draft', 'reserved', 'generating', 'assigned', 'partially_used',
                           'completed', 'cancelled', 'failed')),
  code_policy            jsonb NOT NULL,        -- longueur, alphabet, identifiant = mot de passe ou non
  router_sync_status     text NOT NULL DEFAULT 'pending'
                         CHECK (router_sync_status IN ('pending', 'partial', 'synced', 'failed', 'not_required')),
  reserve_tx_id          uuid,
  capture_tx_id          uuid,
  release_tx_id          uuid,
  failure_reason         text,
  idempotency_key        text NOT NULL,
  created_by             uuid NOT NULL,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, idempotency_key),
  FOREIGN KEY (organization_id, hotspot_id)    REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, offer_id)      REFERENCES offers (organization_id, id),
  FOREIGN KEY (organization_id, reseller_id)   REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, created_by)    REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, reserve_tx_id) REFERENCES ledger_transactions (organization_id, id),
  FOREIGN KEY (organization_id, capture_tx_id) REFERENCES ledger_transactions (organization_id, id),
  FOREIGN KEY (organization_id, release_tx_id) REFERENCES ledger_transactions (organization_id, id),
  CHECK (total_amount_minor = quantity * unit_price_minor),
  CHECK ((purpose = 'reseller_lot') = (reseller_id IS NOT NULL)),
  CHECK (capture_tx_id IS NULL OR release_tx_id IS NULL)      -- capture et libération s'excluent
);
CREATE INDEX ix_voucher_batches_reseller ON voucher_batches (organization_id, reseller_id, created_at DESC);
CREATE INDEX ix_voucher_batches_status ON voucher_batches (organization_id, status);

CREATE TABLE vouchers (
  id                  uuid PRIMARY KEY,
  organization_id     uuid NOT NULL,
  hotspot_id          uuid NOT NULL,
  router_id           uuid NOT NULL,
  batch_id            uuid NOT NULL,
  offer_id            uuid NOT NULL,
  code_hmac           bytea NOT NULL,        -- recherche et unicité sans code en clair
  code_ciphertext     bytea NOT NULL,        -- réimpression par une personne autorisée
  code_hint           text NOT NULL,         -- deux derniers caractères, pour le support
  status              text NOT NULL DEFAULT 'created'
                      CHECK (status IN ('created', 'assigned', 'sold', 'activated', 'expired', 'revoked')),
  reseller_id         uuid,                  -- détenteur actuel
  price_minor         bigint NOT NULL CHECK (price_minor >= 0),   -- prix public figé à la création
  router_sync_status  text NOT NULL DEFAULT 'pending'
                      CHECK (router_sync_status IN ('pending', 'synced', 'failed', 'removed')),
  created_at          timestamptz NOT NULL DEFAULT now(),
  assigned_at         timestamptz,
  sold_at             timestamptz,
  activated_at        timestamptz,
  expires_at          timestamptz,
  revoked_at          timestamptz,
  revoke_reason       text,
  version             integer NOT NULL DEFAULT 0,
  UNIQUE (organization_id, id),
  UNIQUE (router_id, code_hmac),             -- les noms d'utilisateur RouterOS sont uniques par routeur
  FOREIGN KEY (organization_id, hotspot_id)  REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, router_id)   REFERENCES routers (organization_id, id),
  FOREIGN KEY (organization_id, batch_id)    REFERENCES voucher_batches (organization_id, id),
  FOREIGN KEY (organization_id, offer_id)    REFERENCES offers (organization_id, id),
  FOREIGN KEY (organization_id, reseller_id) REFERENCES resellers (organization_id, id),
  CHECK (status <> 'revoked' OR (revoked_at IS NOT NULL AND revoke_reason IS NOT NULL)),
  CHECK (status <> 'sold' OR sold_at IS NOT NULL),
  CHECK (status <> 'activated' OR activated_at IS NOT NULL)
);
CREATE INDEX ix_vouchers_batch ON vouchers (batch_id);
CREATE INDEX ix_vouchers_org_status ON vouchers (organization_id, status, created_at);
CREATE INDEX ix_vouchers_reseller_status ON vouchers (organization_id, reseller_id, status)
  WHERE reseller_id IS NOT NULL;

CREATE TABLE voucher_assignments (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL,
  voucher_id       uuid NOT NULL,
  reseller_id      uuid NOT NULL,
  batch_id         uuid NOT NULL,
  assigned_by      uuid NOT NULL,
  assigned_at      timestamptz NOT NULL DEFAULT now(),
  unassigned_at    timestamptz,
  reason           text,
  FOREIGN KEY (organization_id, voucher_id)  REFERENCES vouchers (organization_id, id),
  FOREIGN KEY (organization_id, reseller_id) REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, batch_id)    REFERENCES voucher_batches (organization_id, id),
  FOREIGN KEY (organization_id, assigned_by) REFERENCES members (organization_id, id)
);
CREATE UNIQUE INDEX uq_voucher_assignments_current ON voucher_assignments (voucher_id)
  WHERE unassigned_at IS NULL;
CREATE INDEX ix_voucher_assignments_reseller ON voucher_assignments (organization_id, reseller_id, assigned_at DESC);

-- Traçabilité de chaque ticket : toute transition d'état est journalisée ici.
CREATE TABLE voucher_events (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  organization_id  uuid NOT NULL,
  voucher_id       uuid NOT NULL,
  from_status      text,
  to_status        text NOT NULL,
  actor_type       text NOT NULL CHECK (actor_type IN ('member', 'system', 'router', 'provider')),
  actor_member_id  uuid,
  reference_type   text,
  reference_id     uuid,
  data             jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, voucher_id) REFERENCES vouchers (organization_id, id)
);
CREATE INDEX ix_voucher_events_voucher ON voucher_events (voucher_id, id);
CREATE TRIGGER trg_voucher_events_append_only BEFORE UPDATE OR DELETE ON voucher_events
  FOR EACH ROW EXECUTE FUNCTION mz_forbid_mutation();

-- Fichiers d'impression : contiennent des codes, donc chiffrés et à durée de vie courte.
CREATE TABLE voucher_print_jobs (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL,
  batch_id         uuid NOT NULL,
  requested_by     uuid NOT NULL,
  format           text NOT NULL CHECK (format IN ('pdf_a4', 'pdf_thermal_58', 'pdf_thermal_80')),
  template         text NOT NULL,
  status           text NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued', 'rendering', 'ready', 'failed', 'expired')),
  storage_key      text,
  expires_at       timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, batch_id)     REFERENCES voucher_batches (organization_id, id),
  FOREIGN KEY (organization_id, requested_by) REFERENCES members (organization_id, id)
);

-- Miroir des comptes Hotspot du routeur (/ip hotspot user). Pour un compte issu d'un ticket,
-- le nom d'utilisateur EST le code : il n'est conservé qu'en empreinte (username IS NULL).
CREATE TABLE hotspot_users (
  id                 uuid PRIMARY KEY,
  organization_id    uuid NOT NULL,
  router_id          uuid NOT NULL,
  hotspot_id         uuid,                   -- NULL si le compte vaut pour tous les serveurs
  username_hmac      bytea NOT NULL,
  username           text,                   -- en clair seulement si ce n'est pas un code de ticket
  voucher_id         uuid UNIQUE,
  user_profile_id    uuid,
  ros_id             text,
  ownership          text NOT NULL DEFAULT 'mikrozone'
                     CHECK (ownership IN ('mikrozone', 'mikhmon', 'external')),
  disabled           boolean NOT NULL DEFAULT false,
  limit_uptime_s     integer,
  limit_bytes_total  bigint,
  uptime_used_s      bigint,
  bytes_in           bigint,
  bytes_out          bigint,
  first_login_at     timestamptz,
  expires_at         timestamptz,
  sync_status        text NOT NULL DEFAULT 'pending'
                     CHECK (sync_status IN ('pending', 'synced', 'drifted', 'error', 'missing_on_router')),
  synced_at          timestamptz,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (router_id, username_hmac),
  FOREIGN KEY (organization_id, router_id)       REFERENCES routers (organization_id, id),
  FOREIGN KEY (organization_id, hotspot_id)      REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, voucher_id)      REFERENCES vouchers (organization_id, id),
  FOREIGN KEY (organization_id, user_profile_id) REFERENCES hotspot_user_profiles (organization_id, id),
  CHECK (voucher_id IS NULL OR username IS NULL)
);
CREATE INDEX ix_hotspot_users_expiry ON hotspot_users (router_id, expires_at) WHERE expires_at IS NOT NULL;

-- Sessions observées (/ip hotspot active). Données personnelles (MAC, IP) : durée de conservation
-- limitée ; partitionnement mensuel quand le volume le justifiera.
CREATE TABLE hotspot_sessions (
  id                uuid PRIMARY KEY,
  organization_id   uuid NOT NULL,
  router_id         uuid NOT NULL,
  hotspot_id        uuid,
  hotspot_user_id   uuid,
  ros_session_id    text,
  mac_address       macaddr,
  ip_address        inet,
  started_at        timestamptz NOT NULL,
  last_seen_at      timestamptz NOT NULL,
  ended_at          timestamptz,
  uptime_s          bigint,
  bytes_in          bigint,
  bytes_out         bigint,
  end_reason        text,
  FOREIGN KEY (organization_id, router_id)       REFERENCES routers (organization_id, id),
  FOREIGN KEY (organization_id, hotspot_id)      REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, hotspot_user_id) REFERENCES hotspot_users (organization_id, id),
  UNIQUE (router_id, ros_session_id, started_at)
);
CREATE INDEX ix_hotspot_sessions_org_started ON hotspot_sessions (organization_id, started_at DESC);
CREATE INDEX ix_hotspot_sessions_user ON hotspot_sessions (hotspot_user_id, started_at DESC);
CREATE INDEX ix_hotspot_sessions_open ON hotspot_sessions (router_id) WHERE ended_at IS NULL;

-- =====================================================================================
-- 7. Paiements
-- =====================================================================================

CREATE TABLE payment_provider_accounts (
  id                     uuid PRIMARY KEY,
  organization_id        uuid REFERENCES organizations (id),  -- NULL : compte de la plateforme (abonnements)
  provider_code          text NOT NULL,          -- adaptateur : manual, sandbox, puis prestataires retenus
  public_id              text NOT NULL UNIQUE,   -- dans l'URL du webhook ; non secret, non devinable
  environment            text NOT NULL CHECK (environment IN ('sandbox', 'live')),
  status                 text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'disabled')),
  credentials_secret_id  uuid,
  webhook_secret_id      uuid,
  settings               jsonb NOT NULL DEFAULT '{}'::jsonb,   -- non secret : numéro marchand, délais…
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  FOREIGN KEY (organization_id, credentials_secret_id) REFERENCES secrets (organization_id, id),
  FOREIGN KEY (organization_id, webhook_secret_id)     REFERENCES secrets (organization_id, id)
);

CREATE TABLE payment_intents (
  id                       uuid PRIMARY KEY,
  organization_id          uuid NOT NULL REFERENCES organizations (id),
  provider_account_id      uuid NOT NULL REFERENCES payment_provider_accounts (id),
  purpose                  text NOT NULL CHECK (purpose IN ('voucher_purchase', 'reseller_topup', 'saas_invoice')),
  hotspot_id               uuid,
  offer_id                 uuid,
  reseller_id              uuid,
  subscription_invoice_id  uuid,               -- FK ajoutée après la section abonnements
  amount_minor             bigint NOT NULL CHECK (amount_minor > 0),
  currency                 char(3) NOT NULL,
  payer_msisdn_hmac        bytea,
  payer_msisdn_last4       text,
  client_mac_hmac          bytea,              -- appareil du portail : le ticket lui est remis
  status                   text NOT NULL DEFAULT 'created' CHECK (status IN (
                             'created', 'pending', 'succeeded', 'failed', 'expired', 'cancelled',
                             'refund_pending', 'partially_refunded', 'refunded')),
  provider_reference       text,
  provider_status_raw      text,
  verified_by              text CHECK (verified_by IN ('status_query', 'webhook_and_status_query', 'manual_review')),
  checkout_token_sha256    bytea UNIQUE,       -- jeton de suivi remis au portail
  idempotency_key          text NOT NULL,
  voucher_id               uuid,
  expires_at               timestamptz NOT NULL,
  succeeded_at             timestamptz,
  created_at               timestamptz NOT NULL DEFAULT now(),
  updated_at               timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, idempotency_key),
  UNIQUE (provider_account_id, provider_reference),
  FOREIGN KEY (organization_id, hotspot_id)  REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, offer_id)    REFERENCES offers (organization_id, id),
  FOREIGN KEY (organization_id, reseller_id) REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, voucher_id)  REFERENCES vouchers (organization_id, id),
  -- Aucun accès sans confirmation vérifiée côté serveur.
  CHECK (status NOT IN ('succeeded', 'refund_pending', 'partially_refunded', 'refunded')
         OR (verified_by IS NOT NULL AND succeeded_at IS NOT NULL)),
  CHECK (voucher_id IS NULL OR status IN ('succeeded', 'refund_pending', 'partially_refunded', 'refunded')),
  CHECK (purpose <> 'voucher_purchase' OR (hotspot_id IS NOT NULL AND offer_id IS NOT NULL)),
  CHECK (purpose <> 'reseller_topup' OR reseller_id IS NOT NULL),
  CHECK (purpose <> 'saas_invoice' OR subscription_invoice_id IS NOT NULL)
);
CREATE UNIQUE INDEX uq_payment_intents_voucher ON payment_intents (voucher_id) WHERE voucher_id IS NOT NULL;
CREATE INDEX ix_payment_intents_pending ON payment_intents (status, expires_at)
  WHERE status IN ('created', 'pending');

CREATE TABLE payment_events (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  organization_id    uuid NOT NULL,
  payment_intent_id  uuid NOT NULL,
  source             text NOT NULL CHECK (source IN ('api', 'webhook', 'status_query', 'reconciliation', 'manual')),
  from_status        text,
  to_status          text NOT NULL,
  provider_status    text,
  data               jsonb NOT NULL DEFAULT '{}'::jsonb,     -- expurgé
  created_at         timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, payment_intent_id) REFERENCES payment_intents (organization_id, id)
);
CREATE INDEX ix_payment_events_intent ON payment_events (payment_intent_id, id);
CREATE TRIGGER trg_payment_events_append_only BEFORE UPDATE OR DELETE ON payment_events
  FOR EACH ROW EXECUTE FUNCTION mz_forbid_mutation();

-- Boîte de réception des webhooks : enregistrée avant tout traitement, dédupliquée.
CREATE TABLE webhook_receipts (
  id                   uuid PRIMARY KEY,
  provider_account_id  uuid NOT NULL REFERENCES payment_provider_accounts (id),
  organization_id      uuid REFERENCES organizations (id),
  dedup_key            text NOT NULL,       -- identifiant d'événement du prestataire, sinon empreinte du corps
  signature_valid      boolean NOT NULL,
  body_sha256          bytea NOT NULL,
  body_ciphertext      bytea,
  headers              jsonb NOT NULL DEFAULT '{}'::jsonb,   -- filtrés
  processing_status    text NOT NULL DEFAULT 'pending'
                       CHECK (processing_status IN ('pending', 'processed', 'ignored', 'failed')),
  error                text,
  received_at          timestamptz NOT NULL DEFAULT now(),
  processed_at         timestamptz,
  UNIQUE (provider_account_id, dedup_key)
);

CREATE TABLE refunds (
  id                         uuid PRIMARY KEY,
  organization_id            uuid NOT NULL,
  payment_intent_id          uuid NOT NULL,
  amount_minor               bigint NOT NULL CHECK (amount_minor > 0),
  reason                     text NOT NULL,
  status                     text NOT NULL DEFAULT 'pending_approval' CHECK (status IN (
                               'pending_approval', 'requested', 'succeeded', 'failed', 'manual_required')),
  provider_refund_reference  text,
  requested_by               uuid NOT NULL,
  approval_request_id        uuid,
  ledger_transaction_id      uuid,
  idempotency_key            text NOT NULL,
  created_at                 timestamptz NOT NULL DEFAULT now(),
  completed_at               timestamptz,
  UNIQUE (organization_id, idempotency_key),
  FOREIGN KEY (organization_id, payment_intent_id)     REFERENCES payment_intents (organization_id, id),
  FOREIGN KEY (organization_id, requested_by)          REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, approval_request_id)   REFERENCES approval_requests (organization_id, id),
  FOREIGN KEY (organization_id, ledger_transaction_id) REFERENCES ledger_transactions (organization_id, id)
);

CREATE TABLE reconciliation_runs (
  id                   uuid PRIMARY KEY,
  organization_id      uuid NOT NULL,
  provider_account_id  uuid NOT NULL,
  period               tstzrange NOT NULL,
  status               text NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
  stats                jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at           timestamptz NOT NULL DEFAULT now(),
  finished_at          timestamptz,
  UNIQUE (organization_id, id),
  FOREIGN KEY (organization_id, provider_account_id) REFERENCES payment_provider_accounts (organization_id, id)
);

CREATE TABLE reconciliation_items (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  organization_id     uuid NOT NULL,
  run_id              uuid NOT NULL,
  payment_intent_id   uuid,
  provider_reference  text,
  kind                text NOT NULL CHECK (kind IN ('matched', 'missing_internal', 'missing_provider',
                                                    'amount_mismatch', 'status_mismatch')),
  detail              jsonb NOT NULL DEFAULT '{}'::jsonb,
  resolved_at         timestamptz,
  resolved_by         uuid,
  FOREIGN KEY (organization_id, run_id)            REFERENCES reconciliation_runs (organization_id, id),
  FOREIGN KEY (organization_id, payment_intent_id) REFERENCES payment_intents (organization_id, id),
  FOREIGN KEY (organization_id, resolved_by)       REFERENCES members (organization_id, id)
);

ALTER TABLE topup_requests ADD FOREIGN KEY (organization_id, payment_intent_id)
  REFERENCES payment_intents (organization_id, id);

-- =====================================================================================
-- 8. Ventes et commissions
-- =====================================================================================

-- Spécification : reseller_sales → sales (toutes les ventes, quel que soit le canal).
-- Un ticket généré n'est JAMAIS une vente : une vente est une ligne de cette table.
CREATE TABLE sales (
  id                     uuid PRIMARY KEY,
  organization_id        uuid NOT NULL,
  hotspot_id             uuid NOT NULL,
  voucher_id             uuid NOT NULL,
  offer_id               uuid NOT NULL,
  channel                text NOT NULL CHECK (channel IN ('online', 'counter', 'reseller', 'import')),
  seller_member_id       uuid,
  reseller_id            uuid,
  payment_intent_id      uuid,
  amount_minor           bigint NOT NULL CHECK (amount_minor >= 0),   -- montant réellement encaissé
  currency               char(3) NOT NULL,
  status                 text NOT NULL DEFAULT 'confirmed'
                         CHECK (status IN ('confirmed', 'cancelled', 'refunded')),
  sold_at                timestamptz NOT NULL,
  declared_by            uuid,
  ledger_transaction_id  uuid,
  cancelled_at           timestamptz,
  cancel_reason          text,
  idempotency_key        text NOT NULL,
  created_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, idempotency_key),
  FOREIGN KEY (organization_id, hotspot_id)            REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, voucher_id)            REFERENCES vouchers (organization_id, id),
  FOREIGN KEY (organization_id, offer_id)              REFERENCES offers (organization_id, id),
  FOREIGN KEY (organization_id, seller_member_id)      REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, reseller_id)           REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, payment_intent_id)     REFERENCES payment_intents (organization_id, id),
  FOREIGN KEY (organization_id, declared_by)           REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, ledger_transaction_id) REFERENCES ledger_transactions (organization_id, id),
  CHECK (channel <> 'online'   OR payment_intent_id IS NOT NULL),
  CHECK (channel <> 'reseller' OR reseller_id IS NOT NULL),
  CHECK (channel <> 'counter'  OR seller_member_id IS NOT NULL),
  CHECK (status = 'confirmed' OR (cancelled_at IS NOT NULL AND cancel_reason IS NOT NULL))
);
CREATE UNIQUE INDEX uq_sales_voucher_confirmed ON sales (voucher_id) WHERE status = 'confirmed';
CREATE INDEX ix_sales_org_sold ON sales (organization_id, sold_at DESC);
CREATE INDEX ix_sales_reseller ON sales (organization_id, reseller_id, sold_at DESC) WHERE reseller_id IS NOT NULL;

CREATE TABLE commission_rules (
  id                uuid PRIMARY KEY,
  organization_id   uuid NOT NULL,
  hotspot_id        uuid,       -- NULL = toutes les zones
  offer_id          uuid,       -- NULL = tous les forfaits (spécification : profile_id)
  reseller_id       uuid,       -- NULL = tous les revendeurs
  beneficiary_role  text NOT NULL DEFAULT 'reseller' CHECK (beneficiary_role IN ('reseller', 'seller')),
  trigger_event     text NOT NULL CHECK (trigger_event IN ('sale_confirmed', 'activation')),
  rule_type         text NOT NULL CHECK (rule_type IN ('fixed_per_voucher', 'percent_of_collected')),
  rule_value        bigint NOT NULL CHECK (rule_value >= 0),   -- XOF, ou points de base (1/100 %)
  valid_during      tstzrange NOT NULL,
  status            text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
  created_by        uuid NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  FOREIGN KEY (organization_id, hotspot_id)  REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, offer_id)    REFERENCES offers (organization_id, id),
  FOREIGN KEY (organization_id, reseller_id) REFERENCES resellers (organization_id, id),
  FOREIGN KEY (organization_id, created_by)  REFERENCES members (organization_id, id),
  CHECK (rule_type <> 'percent_of_collected' OR rule_value <= 10000),
  -- Pas deux règles actives de même portée sur des périodes qui se chevauchent : la règle
  -- applicable est toujours unique (la plus spécifique gagne, voir 05-interfaces-modules.md).
  EXCLUDE USING gist (organization_id WITH =, (coalesce(hotspot_id, mz_any())) WITH =,
                      (coalesce(offer_id, mz_any())) WITH =, (coalesce(reseller_id, mz_any())) WITH =,
                      beneficiary_role WITH =, valid_during WITH &&) WHERE (status = 'active')
);

CREATE TABLE commission_accruals (
  id                 uuid PRIMARY KEY,
  organization_id    uuid NOT NULL,
  rule_id            uuid NOT NULL,
  voucher_id         uuid NOT NULL,
  sale_id            uuid,
  beneficiary_role   text NOT NULL CHECK (beneficiary_role IN ('reseller', 'seller')),
  beneficiary_id     uuid NOT NULL,      -- resellers.id ou members.id
  trigger_event      text NOT NULL,
  base_amount_minor  bigint NOT NULL,
  amount_minor       bigint NOT NULL CHECK (amount_minor >= 0),
  status             text NOT NULL DEFAULT 'accrued' CHECK (status IN ('accrued', 'reversed', 'settled')),
  accrual_tx_id      uuid NOT NULL,
  reversal_tx_id     uuid,
  reversal_reason    text,
  created_at         timestamptz NOT NULL DEFAULT now(),
  reversed_at        timestamptz,
  FOREIGN KEY (organization_id, rule_id)        REFERENCES commission_rules (organization_id, id),
  FOREIGN KEY (organization_id, voucher_id)     REFERENCES vouchers (organization_id, id),
  FOREIGN KEY (organization_id, sale_id)        REFERENCES sales (organization_id, id),
  FOREIGN KEY (organization_id, accrual_tx_id)  REFERENCES ledger_transactions (organization_id, id),
  FOREIGN KEY (organization_id, reversal_tx_id) REFERENCES ledger_transactions (organization_id, id),
  -- Une commission n'est créditée qu'une fois par ticket et par type de bénéficiaire.
  UNIQUE (voucher_id, beneficiary_role),
  CHECK (status <> 'reversed' OR (reversal_tx_id IS NOT NULL AND reversal_reason IS NOT NULL))
);

-- =====================================================================================
-- 9. Portail captif
-- =====================================================================================

CREATE TABLE portal_themes (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL REFERENCES organizations (id),
  name             text NOT NULL,
  template_key     text NOT NULL CHECK (template_key IN ('essential', 'premium', 'business')),
  status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (organization_id, name)
);

-- Une version figée n'est plus jamais modifiée : c'est elle qu'on reconstruit pour revenir en arrière.
CREATE TABLE portal_theme_versions (
  id                uuid PRIMARY KEY,
  organization_id   uuid NOT NULL,
  theme_id          uuid NOT NULL,
  version           integer NOT NULL CHECK (version >= 1),
  template_version  text NOT NULL,      -- version du modèle de base livré dans le code
  settings          jsonb NOT NULL,     -- couleurs, textes, sections : validé par le schéma du modèle
  status            text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'frozen')),
  created_by        uuid NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  UNIQUE (theme_id, version),
  FOREIGN KEY (organization_id, theme_id)   REFERENCES portal_themes (organization_id, id),
  FOREIGN KEY (organization_id, created_by) REFERENCES members (organization_id, id)
);

CREATE TABLE portal_assets (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL,
  theme_id         uuid NOT NULL,
  kind             text NOT NULL CHECK (kind IN ('logo', 'background', 'image', 'favicon')),
  storage_key      text NOT NULL,
  -- Images matricielles réencodées côté serveur ; pas de SVG (script embarquable).
  mime_type        text NOT NULL CHECK (mime_type IN ('image/png', 'image/jpeg', 'image/webp')),
  size_bytes       integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 524288),
  sha256           bytea NOT NULL,
  width            integer NOT NULL,
  height           integer NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, theme_id) REFERENCES portal_themes (organization_id, id)
);

CREATE TABLE portal_builds (
  id                     uuid PRIMARY KEY,
  organization_id        uuid NOT NULL,
  hotspot_id             uuid NOT NULL,
  theme_version_id       uuid NOT NULL,
  builder_version        text NOT NULL,
  offers_snapshot        jsonb NOT NULL,     -- forfaits et prix figés dans le paquet
  manifest               jsonb NOT NULL,     -- [{path, size, sha256}]
  package_sha256         bytea NOT NULL,
  package_storage_key    text NOT NULL,
  total_size_bytes       integer NOT NULL CHECK (total_size_bytes > 0),
  min_routeros_version   text,
  validation_status      text NOT NULL DEFAULT 'pending'
                         CHECK (validation_status IN ('pending', 'valid', 'invalid')),
  validation_report      jsonb,
  created_by             uuid NOT NULL,
  created_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  FOREIGN KEY (organization_id, hotspot_id)       REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, theme_version_id) REFERENCES portal_theme_versions (organization_id, id),
  FOREIGN KEY (organization_id, created_by)       REFERENCES members (organization_id, id)
);

CREATE TABLE portal_deployments (
  id                   uuid PRIMARY KEY,
  organization_id      uuid NOT NULL,
  hotspot_id           uuid NOT NULL,
  build_id             uuid NOT NULL,
  router_operation_id  uuid,
  target_directory     text NOT NULL,      -- répertoire versionné, ex. flash/mz/p-<build>
  previous_directory   text,               -- cible du retour arrière
  status               text NOT NULL DEFAULT 'pending_confirmation' CHECK (status IN (
                         'pending_confirmation', 'uploading', 'verifying', 'switching', 'testing',
                         'active', 'failed', 'rolled_back', 'superseded')),
  requested_by         uuid NOT NULL,
  confirmation_id      uuid,
  failure_reason       text,
  created_at           timestamptz NOT NULL DEFAULT now(),
  started_at           timestamptz,
  finished_at          timestamptz,
  FOREIGN KEY (organization_id, hotspot_id)          REFERENCES hotspots (organization_id, id),
  FOREIGN KEY (organization_id, build_id)            REFERENCES portal_builds (organization_id, id),
  FOREIGN KEY (organization_id, router_operation_id) REFERENCES router_operations (organization_id, id),
  FOREIGN KEY (organization_id, requested_by)        REFERENCES members (organization_id, id),
  FOREIGN KEY (organization_id, confirmation_id)     REFERENCES action_confirmations (organization_id, id)
);
CREATE UNIQUE INDEX uq_portal_deployments_active ON portal_deployments (hotspot_id) WHERE status = 'active';
CREATE UNIQUE INDEX uq_portal_deployments_in_progress ON portal_deployments (hotspot_id)
  WHERE status IN ('uploading', 'verifying', 'switching', 'testing');

-- =====================================================================================
-- 10. Compatibilité Mikhmon
-- =====================================================================================

CREATE TABLE mikhmon_detections (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL,
  router_id        uuid NOT NULL,
  verdict          text NOT NULL CHECK (verdict IN ('absent', 'possible', 'present')),
  evidence         jsonb NOT NULL,      -- indices observés (aucun secret)
  operation_id     uuid,
  detected_at      timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (organization_id, router_id)    REFERENCES routers (organization_id, id),
  FOREIGN KEY (organization_id, operation_id) REFERENCES router_operations (organization_id, id)
);

CREATE TABLE import_jobs (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL,
  router_id        uuid NOT NULL,
  source           text NOT NULL CHECK (source IN ('mikhmon_router', 'csv')),
  mode             text NOT NULL CHECK (mode IN ('dry_run', 'apply')),
  status           text NOT NULL CHECK (status IN ('planning', 'planned', 'awaiting_confirmation',
                                                   'applying', 'completed', 'failed', 'cancelled')),
  summary          jsonb NOT NULL DEFAULT '{}'::jsonb,
  confirmation_id  uuid,
  created_by       uuid NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  finished_at      timestamptz,
  UNIQUE (organization_id, id),
  FOREIGN KEY (organization_id, router_id)       REFERENCES routers (organization_id, id),
  FOREIGN KEY (organization_id, confirmation_id) REFERENCES action_confirmations (organization_id, id),
  FOREIGN KEY (organization_id, created_by)      REFERENCES members (organization_id, id)
);

CREATE TABLE import_items (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  organization_id  uuid NOT NULL,
  import_job_id    uuid NOT NULL,
  kind             text NOT NULL CHECK (kind IN ('user_profile', 'hotspot_user', 'sale_record')),
  source_key       text NOT NULL,
  action           text NOT NULL CHECK (action IN ('create', 'link', 'skip', 'conflict')),
  target_id        uuid,
  detail           jsonb NOT NULL DEFAULT '{}'::jsonb,
  UNIQUE (import_job_id, kind, source_key),
  FOREIGN KEY (organization_id, import_job_id) REFERENCES import_jobs (organization_id, id)
);

-- =====================================================================================
-- 11. Abonnements SaaS
-- =====================================================================================

CREATE TABLE saas_plans (            -- catalogue de la plateforme (pas de tenant)
  id                uuid PRIMARY KEY,
  code              text NOT NULL UNIQUE,
  name              text NOT NULL,
  price_minor       bigint NOT NULL CHECK (price_minor >= 0),
  currency          char(3) NOT NULL,
  billing_interval  text NOT NULL CHECK (billing_interval IN ('month', 'year')),
  limits            jsonb NOT NULL,   -- max_routers, max_hotspots, max_resellers, max_vouchers_month…
  features          text[] NOT NULL DEFAULT '{}',
  status            text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
  created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE subscriptions (
  id               uuid PRIMARY KEY,
  organization_id  uuid NOT NULL REFERENCES organizations (id),
  plan_id          uuid NOT NULL REFERENCES saas_plans (id),
  status           text NOT NULL CHECK (status IN ('trialing', 'active', 'past_due', 'suspended', 'cancelled')),
  current_period   tstzrange NOT NULL,
  trial_ends_at    timestamptz,
  cancel_at        timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id)
);
CREATE UNIQUE INDEX uq_subscriptions_current ON subscriptions (organization_id)
  WHERE status IN ('trialing', 'active', 'past_due', 'suspended');

CREATE TABLE subscription_invoices (
  id                 uuid PRIMARY KEY,
  organization_id    uuid NOT NULL,
  subscription_id    uuid NOT NULL,
  number             text NOT NULL UNIQUE,
  period             tstzrange NOT NULL,
  amount_minor       bigint NOT NULL CHECK (amount_minor >= 0),
  currency           char(3) NOT NULL,
  status             text NOT NULL CHECK (status IN ('draft', 'open', 'paid', 'void', 'uncollectible')),
  due_at             timestamptz NOT NULL,
  paid_at            timestamptz,
  payment_intent_id  uuid,
  created_at         timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, id),
  FOREIGN KEY (organization_id, subscription_id)   REFERENCES subscriptions (organization_id, id),
  FOREIGN KEY (organization_id, payment_intent_id) REFERENCES payment_intents (organization_id, id),
  CHECK (status <> 'paid' OR paid_at IS NOT NULL)
);

ALTER TABLE payment_intents ADD FOREIGN KEY (organization_id, subscription_invoice_id)
  REFERENCES subscription_invoices (organization_id, id);

CREATE TABLE usage_counters (
  organization_id  uuid NOT NULL REFERENCES organizations (id),
  metric           text NOT NULL,       -- vouchers_created, routers, resellers…
  period_start     date NOT NULL,
  value            bigint NOT NULL DEFAULT 0,
  PRIMARY KEY (organization_id, metric, period_start)
);

-- =====================================================================================
-- 12. Infrastructure transverse
-- =====================================================================================

-- Boîte d'envoi transactionnelle : un événement métier est écrit dans la même transaction que
-- le changement d'état, puis publié vers Celery. Rien n'est perdu si le courtier est indisponible.
CREATE TABLE outbox_events (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  organization_id  uuid REFERENCES organizations (id),
  topic            text NOT NULL,       -- ex. payment.succeeded, voucher.activated
  aggregate_type   text NOT NULL,
  aggregate_id     uuid NOT NULL,
  payload          jsonb NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  published_at     timestamptz,
  attempts         integer NOT NULL DEFAULT 0,
  last_error       text
);
CREATE INDEX ix_outbox_events_unpublished ON outbox_events (id) WHERE published_at IS NULL;

-- Idempotence des requêtes d'API (en-tête Idempotency-Key).
CREATE TABLE idempotency_records (
  organization_id  uuid NOT NULL REFERENCES organizations (id),
  scope            text NOT NULL,
  key              text NOT NULL,
  request_sha256   bytea NOT NULL,
  status_code      integer,
  response         jsonb,
  created_at       timestamptz NOT NULL DEFAULT now(),
  expires_at       timestamptz NOT NULL,
  PRIMARY KEY (organization_id, scope, key)
);

-- =====================================================================================
-- 13. Isolation multi-tenant (Row-Level Security)
-- =====================================================================================
-- Rôles (créés par l'infrastructure) :
--   mz_migrator : propriétaire des objets, exécute Alembic, BYPASSRLS.
--   mz_app      : API, bot, workers. Soumis à RLS. Pas de UPDATE/DELETE sur les journaux.
--   mz_system   : BYPASSRLS, réservé au relais de l'outbox, à la planification (beat) et au
--                 traitement des webhooks avant résolution du tenant. Code minimal et audité.
-- Chaque transaction applicative commence par :
--   SELECT set_config('app.org_id', '<uuid>', true);   -- portée : la transaction seulement
-- Sans contexte, app_current_org() vaut NULL et aucune ligne n'est visible.

CREATE FUNCTION app_current_org() RETURNS uuid LANGUAGE sql STABLE
AS $$ SELECT nullif(current_setting('app.org_id', true), '')::uuid $$;

DO $$
DECLARE t text;
BEGIN
  FOR t IN
    SELECT c.table_name FROM information_schema.columns c
      JOIN information_schema.tables tb ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema
     WHERE c.table_schema = 'public' AND c.column_name = 'organization_id' AND tb.table_type = 'BASE TABLE'
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (organization_id = app_current_org()) '
                   'WITH CHECK (organization_id = app_current_org())', t);
  END LOOP;
END $$;

ALTER TABLE organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE organizations FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON organizations
  USING (id = app_current_org()) WITH CHECK (id = app_current_org());

-- Points d'entrée « avant tenant » : fonctions SECURITY DEFINER minimales, seules capables de
-- lire hors du tenant courant, et qui ne renvoient que le strict nécessaire pour l'établir.

-- Bot : quelles organisations pour cet utilisateur Telegram ?
CREATE FUNCTION iam_memberships_for_telegram(p_telegram_user_id bigint)
RETURNS TABLE (organization_id uuid, member_id uuid, role text, member_status text, organization_name text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
  SELECT m.organization_id, m.id, m.role, m.status, o.name
    FROM members m JOIN organizations o ON o.id = m.organization_id
   WHERE m.telegram_user_id = p_telegram_user_id
     AND m.status IN ('active', 'suspended') AND o.status = 'active'
$$;

-- Invitation : à quelle organisation et à quel membre correspond ce jeton (empreinte) ?
CREATE FUNCTION iam_resolve_invitation(p_token_sha256 bytea)
RETURNS TABLE (organization_id uuid, member_id uuid, expires_at timestamptz, used_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
  SELECT i.organization_id, i.member_id, i.expires_at, i.used_at
    FROM member_invitations i JOIN organizations o ON o.id = i.organization_id
   WHERE i.token_sha256 = p_token_sha256 AND o.status = 'active'
$$;

-- Webhook : à quelle organisation appartient ce compte prestataire ?
CREATE FUNCTION payments_resolve_provider_account(p_public_id text)
RETURNS TABLE (provider_account_id uuid, organization_id uuid, provider_code text, status text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
  SELECT id, organization_id, provider_code, status FROM payment_provider_accounts WHERE public_id = p_public_id
$$;

-- API d'achat appelée depuis le portail local : quelle zone, quelle organisation ?
CREATE FUNCTION checkout_resolve_hotspot(p_checkout_public_id text)
RETURNS TABLE (organization_id uuid, hotspot_id uuid, router_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
  SELECT h.organization_id, h.id, h.router_id
    FROM hotspots h JOIN organizations o ON o.id = h.organization_id
   WHERE h.checkout_public_id = p_checkout_public_id AND h.status = 'active' AND o.status = 'active'
$$;

-- Enrôlement d'un routeur par jeton à usage unique.
CREATE FUNCTION routers_resolve_enrollment(p_token_sha256 bytea)
RETURNS TABLE (organization_id uuid, router_id uuid, expires_at timestamptz, used_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
  SELECT organization_id, router_id, expires_at, used_at FROM router_enrollment_tokens
   WHERE token_sha256 = p_token_sha256
$$;
