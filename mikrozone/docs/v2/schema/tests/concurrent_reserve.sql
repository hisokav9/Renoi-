-- Une session d'achat de lot : réserve 800 XOF sur un portefeuille de 1 000 XOF.
-- Lancé deux fois en parallèle par run_schema_checks.sh (variable :tx = identifiant de transaction).
-- La première session garde son verrou 2 s ; la seconde doit échouer sans découvert.
\set ON_ERROR_STOP on
BEGIN;
INSERT INTO ledger_transactions (id, organization_id, idempotency_key, type, reference_type)
VALUES (:'tx', 'a0000000-0000-0000-0000-000000000000', 'reserve:' || :'tx', 'reserve', 'voucher_batch');
-- Écritures insérées dans l'ordre des account_id (portefeuille ...11, puis réserve ...12).
INSERT INTO ledger_entries (organization_id, transaction_id, account_id, direction, amount_minor) VALUES
  ('a0000000-0000-0000-0000-000000000000', :'tx', 'a0000000-0000-0000-0000-000000000011', 'debit', 800),
  ('a0000000-0000-0000-0000-000000000000', :'tx', 'a0000000-0000-0000-0000-000000000012', 'credit', 800);
SELECT pg_sleep(2);
COMMIT;
