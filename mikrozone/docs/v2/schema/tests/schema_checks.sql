-- Vérifications du schéma cible (exécutées par run_schema_checks.sh après schema_v2.sql).
-- Chaque contrôle affiche « OK » ou arrête le script (ON_ERROR_STOP).
\set ON_ERROR_STOP on
\set QUIET on
SET client_min_messages = notice;

-- Rôle applicatif soumis à RLS, sans droit de modifier les journaux.
CREATE ROLE mz_app NOLOGIN;
GRANT USAGE ON SCHEMA public TO mz_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO mz_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO mz_app;
REVOKE UPDATE, DELETE, TRUNCATE ON ledger_transactions, ledger_entries, audit_logs, voucher_events,
  payment_events, router_operation_events FROM mz_app;

-- Attend une erreur précise. Les contraintes différées sont vérifiées immédiatement.
CREATE FUNCTION pg_temp.expect_error(p_label text, p_sql text, p_state text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  BEGIN
    EXECUTE 'SET CONSTRAINTS ALL IMMEDIATE';
    EXECUTE p_sql;
  EXCEPTION WHEN OTHERS THEN
    IF SQLSTATE = p_state THEN
      RAISE NOTICE 'OK   %  [% %]', p_label, SQLSTATE, SQLERRM;
      RETURN;
    END IF;
    RAISE EXCEPTION 'ÉCHEC % : erreur inattendue % %', p_label, SQLSTATE, SQLERRM;
  END;
  RAISE EXCEPTION 'ÉCHEC % : aucune erreur levée', p_label;
END $$;

CREATE FUNCTION pg_temp.expect_eq(p_label text, p_actual anyelement, p_expected anyelement) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  IF p_actual IS DISTINCT FROM p_expected THEN
    RAISE EXCEPTION 'ÉCHEC % : obtenu %, attendu %', p_label, p_actual, p_expected;
  END IF;
  RAISE NOTICE 'OK   %  [%]', p_label, p_actual;
END $$;

-- ---------------------------------------------------------------- Jeu de données (hors RLS)
-- Organisation A : a1 (owner), a2 (revendeur, Telegram 2002). Organisation B : b1 (owner),
-- b2 (manager, même compte Telegram 2002 que a2).
INSERT INTO organizations (id, name, slug) VALUES
  ('a0000000-0000-0000-0000-000000000000', 'Zone Wifi A', 'zone-a'),
  ('b0000000-0000-0000-0000-000000000000', 'Zone Wifi B', 'zone-b');
INSERT INTO members (id, organization_id, telegram_user_id, display_name, role) VALUES
  ('a0000000-0000-0000-0000-0000000000a1', 'a0000000-0000-0000-0000-000000000000', 1001, 'Propriétaire A', 'owner'),
  ('a0000000-0000-0000-0000-0000000000a2', 'a0000000-0000-0000-0000-000000000000', 2002, 'Revendeur A', 'reseller'),
  ('b0000000-0000-0000-0000-0000000000b1', 'b0000000-0000-0000-0000-000000000000', 3003, 'Propriétaire B', 'owner'),
  ('b0000000-0000-0000-0000-0000000000b2', 'b0000000-0000-0000-0000-000000000000', 2002, 'Manager B', 'manager');
INSERT INTO resellers (id, organization_id, member_id, code, display_name, status, created_by) VALUES
  ('a0000000-0000-0000-0000-0000000000f1', 'a0000000-0000-0000-0000-000000000000',
   'a0000000-0000-0000-0000-0000000000a2', 'R-0001', 'Boutique Kalley', 'active',
   'a0000000-0000-0000-0000-0000000000a1');

-- Comptes du grand livre de A. Identifiants croissants = ordre de verrouillage.
INSERT INTO ledger_accounts (id, organization_id, kind, owner_type, owner_id, currency, normal_side) VALUES
  ('a0000000-0000-0000-0000-000000000011', 'a0000000-0000-0000-0000-000000000000', 'reseller_wallet',
   'reseller', 'a0000000-0000-0000-0000-0000000000f1', 'XOF', 'credit'),
  ('a0000000-0000-0000-0000-000000000012', 'a0000000-0000-0000-0000-000000000000', 'reseller_reserved',
   'reseller', 'a0000000-0000-0000-0000-0000000000f1', 'XOF', 'credit'),
  ('a0000000-0000-0000-0000-000000000013', 'a0000000-0000-0000-0000-000000000000', 'cash_clearing',
   NULL, NULL, 'XOF', 'debit'),
  ('a0000000-0000-0000-0000-000000000014', 'a0000000-0000-0000-0000-000000000000', 'sales_revenue',
   NULL, NULL, 'XOF', 'credit');
INSERT INTO ledger_account_balances (account_id, organization_id, floor_minor) VALUES
  ('a0000000-0000-0000-0000-000000000011', 'a0000000-0000-0000-0000-000000000000', 0),
  ('a0000000-0000-0000-0000-000000000012', 'a0000000-0000-0000-0000-000000000000', 0),
  ('a0000000-0000-0000-0000-000000000013', 'a0000000-0000-0000-0000-000000000000', NULL),
  ('a0000000-0000-0000-0000-000000000014', 'a0000000-0000-0000-0000-000000000000', NULL);

\echo '== Grand livre'
-- Rechargement manuel validé : 1 000 XOF (débit encaissements, crédit portefeuille).
BEGIN;
INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type, reference_type, actor_member_id)
VALUES ('a0000000-0000-0000-0000-0000000000c1', 'a0000000-0000-0000-0000-000000000000', 'topup:1', 'topup',
        'topup_request', 'a0000000-0000-0000-0000-0000000000a1');
INSERT INTO ledger_entries (organization_id, transaction_id, account_id, direction, amount_minor) VALUES
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000c1', 'a0000000-0000-0000-0000-000000000011', 'credit', 1000),
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000c1', 'a0000000-0000-0000-0000-000000000013', 'debit', 1000);
COMMIT;
SELECT pg_temp.expect_eq('rechargement équilibré accepté, solde 1000',
  (SELECT balance_minor FROM ledger_account_balances WHERE account_id = 'a0000000-0000-0000-0000-000000000011'), 1000::bigint);

SELECT pg_temp.expect_error('transaction déséquilibrée refusée', $q$
  WITH t AS (INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type)
             VALUES ('a0000000-0000-0000-0000-0000000000c2', 'a0000000-0000-0000-0000-000000000000', 'bad:1', 'topup') RETURNING id)
  INSERT INTO ledger_entries (organization_id, transaction_id, account_id, direction, amount_minor)
  SELECT 'a0000000-0000-0000-0000-000000000000', t.id, v.acc, v.dir, v.amt FROM t,
    (VALUES ('a0000000-0000-0000-0000-000000000011'::uuid, 'credit', 500),
            ('a0000000-0000-0000-0000-000000000013'::uuid, 'debit', 400)) AS v(acc, dir, amt) $q$, '23514');

SELECT pg_temp.expect_error('transaction sans écriture refusée', $q$
  INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type)
  VALUES ('a0000000-0000-0000-0000-0000000000c3', 'a0000000-0000-0000-0000-000000000000', 'empty:1', 'topup') $q$, '23514');

SELECT pg_temp.expect_error('réservation supérieure au solde refusée (pas de découvert)', $q$
  WITH t AS (INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type)
             VALUES ('a0000000-0000-0000-0000-0000000000c4', 'a0000000-0000-0000-0000-000000000000', 'reserve:big', 'reserve') RETURNING id)
  INSERT INTO ledger_entries (organization_id, transaction_id, account_id, direction, amount_minor)
  SELECT 'a0000000-0000-0000-0000-000000000000', t.id, v.acc, v.dir, 1500 FROM t,
    (VALUES ('a0000000-0000-0000-0000-000000000011'::uuid, 'debit'),
            ('a0000000-0000-0000-0000-000000000012'::uuid, 'credit')) AS v(acc, dir) $q$, '23514');

SELECT pg_temp.expect_error('clé d''idempotence rejouée refusée', $q$
  INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type)
  VALUES ('a0000000-0000-0000-0000-0000000000c5', 'a0000000-0000-0000-0000-000000000000', 'topup:1', 'topup') $q$, '23505');

SELECT pg_temp.expect_error('modification d''une écriture refusée', $q$
  UPDATE ledger_entries SET amount_minor = 999999 $q$, '42501');
SELECT pg_temp.expect_error('suppression d''une transaction refusée', $q$
  DELETE FROM ledger_transactions $q$, '42501');
SELECT pg_temp.expect_error('vidage (TRUNCATE) du journal refusé', $q$
  TRUNCATE ledger_entries $q$, '42501');

-- Annulation par écriture inverse, une seule fois.
BEGIN;
INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type, reverses_transaction_id, memo)
VALUES ('a0000000-0000-0000-0000-0000000000c6', 'a0000000-0000-0000-0000-000000000000', 'topup:2', 'topup', NULL, NULL);
INSERT INTO ledger_entries (organization_id, transaction_id, account_id, direction, amount_minor) VALUES
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000c6', 'a0000000-0000-0000-0000-000000000011', 'credit', 100),
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000c6', 'a0000000-0000-0000-0000-000000000013', 'debit', 100);
INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type, reverses_transaction_id, memo)
VALUES ('a0000000-0000-0000-0000-0000000000c7', 'a0000000-0000-0000-0000-000000000000', 'reversal:topup:2', 'reversal',
        'a0000000-0000-0000-0000-0000000000c6', 'Saisie en double');
INSERT INTO ledger_entries (organization_id, transaction_id, account_id, direction, amount_minor) VALUES
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000c7', 'a0000000-0000-0000-0000-000000000011', 'debit', 100),
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000c7', 'a0000000-0000-0000-0000-000000000013', 'credit', 100);
COMMIT;
SELECT pg_temp.expect_eq('écriture inverse : solde revenu à 1000',
  (SELECT balance_minor FROM ledger_account_balances WHERE account_id = 'a0000000-0000-0000-0000-000000000011'), 1000::bigint);
SELECT pg_temp.expect_error('seconde annulation de la même écriture refusée', $q$
  INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type, reverses_transaction_id, memo)
  VALUES ('a0000000-0000-0000-0000-0000000000c8', 'a0000000-0000-0000-0000-000000000000', 'reversal:topup:2:bis', 'reversal',
          'a0000000-0000-0000-0000-0000000000c6', 'Encore') $q$, '23505');
