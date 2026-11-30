-- Suite des vérifications : résultat de la double dépense, isolation multi-tenant, règles métier.
\set ON_ERROR_STOP on
\set QUIET on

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

\echo '== Double dépense concurrente'
SELECT pg_temp.expect_eq('une seule des deux réservations concurrentes enregistrée',
  (SELECT count(*) FROM ledger_transactions WHERE type = 'reserve'), 1::bigint);
SELECT pg_temp.expect_eq('portefeuille : 1000 - 800 = 200',
  (SELECT balance_minor FROM ledger_account_balances WHERE account_id = 'a0000000-0000-0000-0000-000000000011'), 200::bigint);
SELECT pg_temp.expect_eq('réserve : 800',
  (SELECT balance_minor FROM ledger_account_balances WHERE account_id = 'a0000000-0000-0000-0000-000000000012'), 800::bigint);
SELECT pg_temp.expect_eq('soldes recalculables depuis les écritures (aucun écart)',
  (SELECT count(*) FROM ledger_balance_drift), 0::bigint);

\echo '== Isolation multi-tenant'
SELECT pg_temp.expect_error('revendeur rattaché au membre d''une autre organisation refusé', $q$
  INSERT INTO resellers (id, organization_id, member_id, code, display_name, created_by)
  VALUES ('a0000000-0000-0000-0000-0000000000f2', 'a0000000-0000-0000-0000-000000000000',
          'b0000000-0000-0000-0000-0000000000b2', 'R-0002', 'Intrus', 'a0000000-0000-0000-0000-0000000000a1') $q$, '23503');

SET ROLE mz_app;
SELECT set_config('app.org_id', '', false);
SELECT pg_temp.expect_eq('sans contexte d''organisation : aucun membre visible',
  (SELECT count(*) FROM members), 0::bigint);
SELECT set_config('app.org_id', 'a0000000-0000-0000-0000-000000000000', false);
SELECT pg_temp.expect_eq('contexte A : seuls les 2 membres de A visibles',
  (SELECT count(*) FROM members), 2::bigint);
SELECT pg_temp.expect_eq('contexte A : aucune ligne de B lisible même en la ciblant',
  (SELECT count(*) FROM members WHERE organization_id = 'b0000000-0000-0000-0000-000000000000'), 0::bigint);
SELECT pg_temp.expect_eq('contexte A : une seule organisation visible',
  (SELECT count(*) FROM organizations), 1::bigint);
SELECT pg_temp.expect_error('contexte A : écriture dans B refusée', $q$
  INSERT INTO members (id, organization_id, display_name, role)
  VALUES ('b0000000-0000-0000-0000-0000000000b9', 'b0000000-0000-0000-0000-000000000000', 'Intrus', 'manager') $q$, '42501');
UPDATE members SET display_name = 'Piraté' WHERE organization_id = 'b0000000-0000-0000-0000-000000000000';
DELETE FROM members WHERE organization_id = 'b0000000-0000-0000-0000-000000000000';
SELECT pg_temp.expect_eq('vue portefeuille (contexte A) : disponible 200',
  (SELECT available_minor FROM reseller_wallets WHERE reseller_id = 'a0000000-0000-0000-0000-0000000000f1'), 200::bigint);
SELECT pg_temp.expect_eq('vue portefeuille (contexte A) : réservé 800',
  (SELECT reserved_minor FROM reseller_wallets WHERE reseller_id = 'a0000000-0000-0000-0000-0000000000f1'), 800::bigint);
SELECT pg_temp.expect_error('rôle applicatif : modification du journal d''audit interdite', $q$
  UPDATE audit_logs SET action = 'x' $q$, '42501');
SELECT pg_temp.expect_eq('point d''entrée bot : le compte Telegram 2002 a 2 organisations',
  (SELECT count(*) FROM iam_memberships_for_telegram(2002)), 2::bigint);
SELECT set_config('app.org_id', 'b0000000-0000-0000-0000-000000000000', false);
SELECT pg_temp.expect_eq('contexte B : le portefeuille du revendeur de A est invisible',
  (SELECT count(*) FROM reseller_wallets), 0::bigint);
SELECT pg_temp.expect_eq('contexte B : écritures du grand livre de A invisibles',
  (SELECT count(*) FROM ledger_entries), 0::bigint);
RESET ROLE;
SELECT pg_temp.expect_eq('UPDATE et DELETE lancés depuis A sans effet sur les membres de B',
  (SELECT count(*) FROM members WHERE organization_id = 'b0000000-0000-0000-0000-000000000000'
                                  AND display_name <> 'Piraté'), 2::bigint);

\echo '== Règles métier'
INSERT INTO routers (id, organization_id, name) VALUES
  ('a0000000-0000-0000-0000-0000000000d1', 'a0000000-0000-0000-0000-000000000000', 'hAP-centre');
SELECT pg_temp.expect_error('routeur actif sans validation préalable refusé', $q$
  UPDATE routers SET status = 'active' WHERE id = 'a0000000-0000-0000-0000-0000000000d1' $q$, '23514');
INSERT INTO hotspots (id, organization_id, router_id, name, ros_server_name, ros_profile_name) VALUES
  ('a0000000-0000-0000-0000-0000000000e1', 'a0000000-0000-0000-0000-000000000000',
   'a0000000-0000-0000-0000-0000000000d1', 'Zone Marché', 'hotspot1', 'hsprof1');
INSERT INTO hotspot_user_profiles (id, organization_id, router_id, ros_name, rate_limit) VALUES
  ('a0000000-0000-0000-0000-0000000000e2', 'a0000000-0000-0000-0000-000000000000',
   'a0000000-0000-0000-0000-0000000000d1', 'mz-1j', '2M/2M');
INSERT INTO offers (id, organization_id, hotspot_id, user_profile_id, code, name, price_minor, validity_s) VALUES
  ('a0000000-0000-0000-0000-0000000000e3', 'a0000000-0000-0000-0000-000000000000',
   'a0000000-0000-0000-0000-0000000000e1', 'a0000000-0000-0000-0000-0000000000e2', 'J1', 'Pass 24 h', 200, 86400);
SELECT pg_temp.expect_error('lot dont le total ne correspond pas à quantité × prix refusé', $q$
  INSERT INTO voucher_batches (id, organization_id, hotspot_id, offer_id, purpose, quantity, unit_price_minor,
                               total_amount_minor, currency, code_policy, idempotency_key, created_by)
  VALUES ('a0000000-0000-0000-0000-0000000000e9', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e1',
          'a0000000-0000-0000-0000-0000000000e3', 'stock', 2, 200, 300, 'XOF', '{}', 'batch:bad',
          'a0000000-0000-0000-0000-0000000000a1') $q$, '23514');
INSERT INTO voucher_batches (id, organization_id, hotspot_id, offer_id, purpose, quantity, unit_price_minor,
                             total_amount_minor, currency, code_policy, idempotency_key, created_by)
VALUES ('a0000000-0000-0000-0000-0000000000e4', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e1',
        'a0000000-0000-0000-0000-0000000000e3', 'stock', 2, 200, 400, 'XOF', '{"length": 8}', 'batch:1',
        'a0000000-0000-0000-0000-0000000000a1');
INSERT INTO vouchers (id, organization_id, hotspot_id, router_id, batch_id, offer_id, code_hmac, code_ciphertext, code_hint, price_minor) VALUES
  ('a0000000-0000-0000-0000-0000000000e5', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e1',
   'a0000000-0000-0000-0000-0000000000d1', 'a0000000-0000-0000-0000-0000000000e4', 'a0000000-0000-0000-0000-0000000000e3',
   '\x01', '\xaa', 'K7', 200),
  ('a0000000-0000-0000-0000-0000000000e6', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e1',
   'a0000000-0000-0000-0000-0000000000d1', 'a0000000-0000-0000-0000-0000000000e4', 'a0000000-0000-0000-0000-0000000000e3',
   '\x02', '\xbb', 'P3', 200);
SELECT pg_temp.expect_error('code de ticket en double sur le même routeur refusé', $q$
  INSERT INTO vouchers (id, organization_id, hotspot_id, router_id, batch_id, offer_id, code_hmac, code_ciphertext, code_hint, price_minor)
  VALUES ('a0000000-0000-0000-0000-0000000000e7', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e1',
          'a0000000-0000-0000-0000-0000000000d1', 'a0000000-0000-0000-0000-0000000000e4', 'a0000000-0000-0000-0000-0000000000e3',
          '\x01', '\xcc', 'K7', 200) $q$, '23505');
SELECT pg_temp.expect_error('ticket « vendu » sans date de vente refusé', $q$
  UPDATE vouchers SET status = 'sold' WHERE id = 'a0000000-0000-0000-0000-0000000000e5' $q$, '23514');
SELECT pg_temp.expect_eq('un ticket créé n''est pas une vente',
  (SELECT count(*) FROM sales), 0::bigint);
INSERT INTO sales (id, organization_id, hotspot_id, voucher_id, offer_id, channel, seller_member_id, amount_minor,
                   currency, sold_at, idempotency_key)
VALUES ('a0000000-0000-0000-0000-000000000051', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e1',
        'a0000000-0000-0000-0000-0000000000e5', 'a0000000-0000-0000-0000-0000000000e3', 'counter',
        'a0000000-0000-0000-0000-0000000000a1', 200, 'XOF', now(), 'sale:1');
SELECT pg_temp.expect_error('seconde vente confirmée du même ticket refusée', $q$
  INSERT INTO sales (id, organization_id, hotspot_id, voucher_id, offer_id, channel, seller_member_id, amount_minor,
                     currency, sold_at, idempotency_key)
  VALUES ('a0000000-0000-0000-0000-000000000052', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e1',
          'a0000000-0000-0000-0000-0000000000e5', 'a0000000-0000-0000-0000-0000000000e3', 'counter',
          'a0000000-0000-0000-0000-0000000000a1', 200, 'XOF', now(), 'sale:2') $q$, '23505');
SELECT pg_temp.expect_error('vente en ligne sans paiement refusée', $q$
  INSERT INTO sales (id, organization_id, hotspot_id, voucher_id, offer_id, channel, amount_minor, currency, sold_at, idempotency_key)
  VALUES ('a0000000-0000-0000-0000-000000000053', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e1',
          'a0000000-0000-0000-0000-0000000000e6', 'a0000000-0000-0000-0000-0000000000e3', 'online', 200, 'XOF', now(), 'sale:3') $q$, '23514');

INSERT INTO payment_provider_accounts (id, organization_id, provider_code, public_id, environment, status) VALUES
  ('a0000000-0000-0000-0000-000000000061', 'a0000000-0000-0000-0000-000000000000', 'sandbox', 'pa_7Hq2xK', 'sandbox', 'active');
INSERT INTO payment_intents (id, organization_id, provider_account_id, purpose, hotspot_id, offer_id, amount_minor,
                             currency, idempotency_key, expires_at) VALUES
  ('a0000000-0000-0000-0000-000000000062', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000061',
   'voucher_purchase', 'a0000000-0000-0000-0000-0000000000e1', 'a0000000-0000-0000-0000-0000000000e3', 200, 'XOF',
   'checkout:1', now() + interval '15 minutes');
SELECT pg_temp.expect_error('paiement « réussi » sans vérification serveur refusé', $q$
  UPDATE payment_intents SET status = 'succeeded', succeeded_at = now()
   WHERE id = 'a0000000-0000-0000-0000-000000000062' $q$, '23514');
SELECT pg_temp.expect_error('ticket remis pour un paiement non confirmé refusé', $q$
  UPDATE payment_intents SET voucher_id = 'a0000000-0000-0000-0000-0000000000e6'
   WHERE id = 'a0000000-0000-0000-0000-000000000062' $q$, '23514');
UPDATE payment_intents SET status = 'succeeded', succeeded_at = now(), verified_by = 'webhook_and_status_query',
                           voucher_id = 'a0000000-0000-0000-0000-0000000000e6'
 WHERE id = 'a0000000-0000-0000-0000-000000000062';
SELECT pg_temp.expect_eq('paiement vérifié : ticket remis', (SELECT voucher_id FROM payment_intents
  WHERE id = 'a0000000-0000-0000-0000-000000000062'), 'a0000000-0000-0000-0000-0000000000e6'::uuid);
UPDATE hotspots SET status = 'active', checkout_public_id = 'hs_Q4mP9t' WHERE id = 'a0000000-0000-0000-0000-0000000000e1';
SET ROLE mz_app;
SELECT set_config('app.org_id', '', false);
SELECT pg_temp.expect_eq('point d''entrée portail : zone résolue sans contexte, vers A',
  (SELECT organization_id FROM checkout_resolve_hotspot('hs_Q4mP9t')), 'a0000000-0000-0000-0000-000000000000'::uuid);
SELECT pg_temp.expect_eq('point d''entrée portail : identifiant inconnu → aucune zone',
  (SELECT count(*) FROM checkout_resolve_hotspot('hs_inconnu')), 0::bigint);
RESET ROLE;
SELECT pg_temp.expect_eq('point d''entrée webhook : compte prestataire résolu vers A',
  (SELECT organization_id FROM payments_resolve_provider_account('pa_7Hq2xK')), 'a0000000-0000-0000-0000-000000000000'::uuid);

INSERT INTO commission_rules (id, organization_id, trigger_event, rule_type, rule_value, valid_during, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000071', 'a0000000-0000-0000-0000-000000000000', 'sale_confirmed',
   'fixed_per_voucher', 20, tstzrange('2026-01-01', NULL), 'a0000000-0000-0000-0000-0000000000a1');
SELECT pg_temp.expect_error('deux règles de commission de même portée qui se chevauchent refusées', $q$
  INSERT INTO commission_rules (id, organization_id, trigger_event, rule_type, rule_value, valid_during, created_by)
  VALUES ('a0000000-0000-0000-0000-000000000072', 'a0000000-0000-0000-0000-000000000000', 'sale_confirmed',
          'percent_of_collected', 1000, tstzrange('2026-06-01', '2027-01-01'), 'a0000000-0000-0000-0000-0000000000a1') $q$, '23P01');
INSERT INTO commission_rules (id, organization_id, reseller_id, trigger_event, rule_type, rule_value, valid_during, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000073', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000f1',
   'sale_confirmed', 'percent_of_collected', 1500, tstzrange('2026-06-01', '2027-01-01'), 'a0000000-0000-0000-0000-0000000000a1');
SELECT pg_temp.expect_eq('règle spécifique à un revendeur acceptée à côté de la règle générale',
  (SELECT count(*) FROM commission_rules), 2::bigint);
SELECT pg_temp.expect_error('pourcentage de commission > 100 % refusé', $q$
  INSERT INTO commission_rules (id, organization_id, offer_id, trigger_event, rule_type, rule_value, valid_during, created_by)
  VALUES ('a0000000-0000-0000-0000-000000000074', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-0000000000e3',
          'activation', 'percent_of_collected', 12000, tstzrange('2026-01-01', NULL), 'a0000000-0000-0000-0000-0000000000a1') $q$, '23514');
SELECT pg_temp.expect_error('double validation : le demandeur ne peut pas approuver sa propre demande', $q$
  INSERT INTO approval_requests (id, organization_id, action, subject_type, subject_id, amount_minor, reason,
                                 requested_by, decided_by, status, expires_at)
  VALUES ('a0000000-0000-0000-0000-000000000081', 'a0000000-0000-0000-0000-000000000000', 'ledger.adjustment',
          'reseller', 'a0000000-0000-0000-0000-0000000000f1', 50000, 'Correction', 'a0000000-0000-0000-0000-0000000000a1',
          'a0000000-0000-0000-0000-0000000000a1', 'approved', now() + interval '1 day') $q$, '23514');
SELECT pg_temp.expect_error('un seul propriétaire actif par organisation', $q$
  INSERT INTO members (id, organization_id, display_name, role)
  VALUES ('a0000000-0000-0000-0000-0000000000a9', 'a0000000-0000-0000-0000-000000000000', 'Second', 'owner') $q$, '23505');

\echo '== Toutes les vérifications sont passées.'
