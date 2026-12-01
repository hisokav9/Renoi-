"""Grand livre en double entrée : comptes, soldes protégés, transactions et écritures en ajout seul.

Revision ID: 0004_grand_livre
Revises: 0003_reseau
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from mikrozone.infra.migration_helpers import append_only, enable_tenant_rls

revision: str = "0004_grand_livre"
down_revision: str | Sequence[str] | None = "0003_reseau"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Équilibre : débits = crédits, au moins deux écritures, une devise. Vérifié à la validation
# de la transaction SQL (contrainte différée), après insertion de toutes les lignes.
_CHECK_BALANCED = """
CREATE FUNCTION ledger_check_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  tx uuid; d bigint; c bigint; n int; cur int;
BEGIN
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
END $$
"""

# Solde tenu par la base. SECURITY DEFINER : l'application n'a aucun droit de modifier
# balance_minor ; seule cette fonction, déclenchée par une écriture validée, le fait.
_APPLY_ENTRY = """
CREATE FUNCTION ledger_apply_entry() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  side text; acct_status text;
BEGIN
  SELECT normal_side, status INTO side, acct_status FROM ledger_accounts WHERE id = NEW.account_id;
  IF acct_status <> 'open' THEN
    RAISE EXCEPTION 'compte % non ouvert (%)', NEW.account_id, acct_status
      USING ERRCODE = 'check_violation';
  END IF;
  UPDATE ledger_account_balances
     SET balance_minor = balance_minor
                         + CASE WHEN NEW.direction = side THEN NEW.amount_minor
                                ELSE -NEW.amount_minor END,
         version = version + 1,
         updated_at = now()
   WHERE account_id = NEW.account_id;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'solde absent pour le compte %', NEW.account_id
      USING ERRCODE = 'foreign_key_violation';
  END IF;
  RETURN NULL;
END $$
"""

# Chaque compte reçoit son solde à la création (plancher 0 pour les comptes revendeur).
_OPEN_BALANCE = """
CREATE FUNCTION ledger_open_balance() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  INSERT INTO ledger_account_balances (account_id, organization_id, balance_minor, floor_minor)
  VALUES (NEW.id, NEW.organization_id, 0,
          CASE WHEN NEW.kind IN ('reseller_wallet', 'reseller_reserved', 'commission_payable')
               THEN 0 ELSE NULL END);
  RETURN NULL;
END $$
"""

_DRIFT_VIEW = """
CREATE VIEW ledger_balance_drift WITH (security_invoker = true) AS
SELECT a.organization_id, a.id AS account_id, a.kind, b.balance_minor AS stored_minor,
       coalesce(sum(CASE WHEN e.direction = a.normal_side THEN e.amount_minor
                         ELSE -e.amount_minor END), 0) AS recomputed_minor
  FROM ledger_accounts a
  JOIN ledger_account_balances b ON b.account_id = a.id
  LEFT JOIN ledger_entries e ON e.account_id = a.id
 GROUP BY a.organization_id, a.id, a.kind, b.balance_minor
HAVING b.balance_minor <> coalesce(sum(CASE WHEN e.direction = a.normal_side
                                            THEN e.amount_minor ELSE -e.amount_minor END), 0)
"""

_AFTER = (
    _CHECK_BALANCED,
    _APPLY_ENTRY,
    _OPEN_BALANCE,
    "CREATE CONSTRAINT TRIGGER trg_ledger_entries_balanced AFTER INSERT ON ledger_entries "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ledger_check_balanced()",
    "CREATE CONSTRAINT TRIGGER trg_ledger_transactions_balanced AFTER INSERT "
    "ON ledger_transactions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "EXECUTE FUNCTION ledger_check_balanced()",
    "CREATE TRIGGER trg_ledger_entries_apply AFTER INSERT ON ledger_entries "
    "FOR EACH ROW EXECUTE FUNCTION ledger_apply_entry()",
    "CREATE TRIGGER trg_ledger_accounts_open_balance AFTER INSERT ON ledger_accounts "
    "FOR EACH ROW EXECUTE FUNCTION ledger_open_balance()",
    "CREATE TRIGGER trg_ledger_entries_no_truncate BEFORE TRUNCATE ON ledger_entries "
    "FOR EACH STATEMENT EXECUTE FUNCTION mz_forbid_mutation()",
    "CREATE TRIGGER trg_ledger_transactions_no_truncate BEFORE TRUNCATE ON ledger_transactions "
    "FOR EACH STATEMENT EXECUTE FUNCTION mz_forbid_mutation()",
    # Comptes : seul le statut (gel, fermeture) peut changer.
    "REVOKE UPDATE, DELETE, TRUNCATE ON ledger_accounts FROM mz_app, mz_system",
    "GRANT UPDATE (status) ON ledger_accounts TO mz_app, mz_system",
    # Soldes : ni création ni modification du solde par l'application ; plancher seulement.
    "REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ledger_account_balances FROM mz_app, mz_system",
    "GRANT UPDATE (floor_minor) ON ledger_account_balances TO mz_app, mz_system",
    _DRIFT_VIEW,
)


def upgrade() -> None:
    op.create_table(
        "ledger_accounts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("owner_type", sa.Text(), nullable=True),
        sa.Column("owner_id", sa.Uuid(), nullable=True),
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("normal_side", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="open", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('reseller_wallet', 'reseller_reserved', 'reseller_receivable', 'commission_payable', 'sales_revenue', 'commission_expense', 'cash_clearing', 'provider_clearing', 'adjustments')",
            name=op.f("ck_ledger_accounts_kind"),
        ),
        sa.CheckConstraint(
            "normal_side IN ('debit', 'credit')", name=op.f("ck_ledger_accounts_normal_side")
        ),
        sa.CheckConstraint(
            "owner_type IN ('reseller', 'member', 'provider_account')",
            name=op.f("ck_ledger_accounts_owner"),
        ),
        sa.CheckConstraint(
            "status IN ('open', 'frozen', 'closed')", name=op.f("ck_ledger_accounts_status")
        ),
        sa.CheckConstraint(
            "(owner_type IS NULL) = (owner_id IS NULL)", name=op.f("ck_ledger_accounts_owner_pair")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_ledger_accounts_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_accounts")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_ledger_accounts_organization_id_id")
        ),
        sa.UniqueConstraint(
            "organization_id",
            "kind",
            "owner_type",
            "owner_id",
            "currency",
            name="uq_ledger_accounts_owner_kind",
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_table(
        "ledger_account_balances",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("balance_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("floor_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=True),
        sa.Column("version", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "floor_minor IS NULL OR balance_minor >= floor_minor",
            name=op.f("ck_ledger_account_balances_floor"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "account_id"],
            ["ledger_accounts.organization_id", "ledger_accounts.id"],
            name="fk_ledger_account_balances_account",
        ),
        sa.PrimaryKeyConstraint("account_id", name=op.f("pk_ledger_account_balances")),
    )
    op.create_table(
        "ledger_transactions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("reference_type", sa.Text(), nullable=True),
        sa.Column("reference_id", sa.Uuid(), nullable=True),
        sa.Column("reverses_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("memo", sa.Text(), nullable=True),
        sa.Column("actor_member_id", sa.Uuid(), nullable=True),
        sa.Column("approval_request_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(type = 'reversal') = (reverses_transaction_id IS NOT NULL)",
            name=op.f("ck_ledger_transactions_reversal"),
        ),
        sa.CheckConstraint(
            "type <> 'adjustment' OR memo IS NOT NULL",
            name=op.f("ck_ledger_transactions_adjustment_memo"),
        ),
        sa.CheckConstraint(
            "type IN ('topup', 'reserve', 'capture', 'release', 'commission_accrual', 'commission_reversal', 'refund', 'adjustment', 'sale', 'settlement', 'payout', 'reversal')",
            name=op.f("ck_ledger_transactions_type"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "actor_member_id"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_ledger_transactions_organization_id_actor_member_id_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "approval_request_id"],
            ["approval_requests.organization_id", "approval_requests.id"],
            name="fk_ledger_transactions_approval",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reverses_transaction_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_ledger_transactions_reverses",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_ledger_transactions_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_transactions")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_ledger_transactions_organization_id_id")
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name=op.f("uq_ledger_transactions_organization_id_idempotency_key"),
        ),
    )
    op.create_index(
        "ix_ledger_transactions_reference",
        "ledger_transactions",
        ["organization_id", "reference_type", "reference_id"],
        unique=False,
    )
    op.create_index(
        "uq_ledger_transactions_approval",
        "ledger_transactions",
        ["approval_request_id"],
        unique=True,
        postgresql_where=sa.text("approval_request_id IS NOT NULL"),
    )
    op.create_index(
        "uq_ledger_transactions_single_reversal",
        "ledger_transactions",
        ["reverses_transaction_id"],
        unique=True,
        postgresql_where=sa.text("reverses_transaction_id IS NOT NULL"),
    )
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("transaction_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "direction IN ('debit', 'credit')", name=op.f("ck_ledger_entries_direction")
        ),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_ledger_entries_amount_positive")),
        sa.ForeignKeyConstraint(
            ["organization_id", "account_id"],
            ["ledger_accounts.organization_id", "ledger_accounts.id"],
            name=op.f("fk_ledger_entries_organization_id_account_id_ledger_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "transaction_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_ledger_entries_transaction",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_entries")),
    )
    op.create_index(
        "ix_ledger_entries_account", "ledger_entries", ["account_id", "id"], unique=False
    )
    op.create_index(
        "ix_ledger_entries_transaction", "ledger_entries", ["transaction_id"], unique=False
    )
    for table in (
        "ledger_accounts",
        "ledger_account_balances",
        "ledger_transactions",
        "ledger_entries",
    ):
        enable_tenant_rls(table)
    append_only("ledger_transactions")
    append_only("ledger_entries")
    for statement in _AFTER:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP VIEW ledger_balance_drift")
    for table in (
        "ledger_entries",
        "ledger_transactions",
        "ledger_account_balances",
        "ledger_accounts",
    ):
        op.drop_table(table)
    op.execute("DROP FUNCTION ledger_open_balance(), ledger_apply_entry(), ledger_check_balanced()")
