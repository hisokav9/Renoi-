"""Revendeurs : comptes, zones, rechargements, versements, vue portefeuille.

Revision ID: 0005_revendeurs
Revises: 0004_grand_livre
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from mikrozone.infra.migration_helpers import enable_tenant_rls

revision: str = "0005_revendeurs"
down_revision: str | Sequence[str] | None = "0004_grand_livre"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Portefeuille revendeur (spécification : wallet_accounts) = vue sur ses comptes du grand livre.
_WALLETS_VIEW = """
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
  LEFT JOIN ledger_accounts ra ON ra.organization_id = r.organization_id
                              AND ra.owner_type = 'reseller' AND ra.owner_id = r.id
                              AND ra.kind = 'reseller_reserved' AND ra.currency = w.currency
  LEFT JOIN ledger_account_balances rb ON rb.account_id = ra.id
  LEFT JOIN ledger_accounts ca ON ca.organization_id = r.organization_id
                              AND ca.owner_type = 'reseller' AND ca.owner_id = r.id
                              AND ca.kind = 'commission_payable' AND ca.currency = w.currency
  LEFT JOIN ledger_account_balances cb ON cb.account_id = ca.id
"""


def upgrade() -> None:
    op.create_table(
        "resellers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("member_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column(
            "commercial_model", sa.Text(), server_default="prepaid_wholesale", nullable=False
        ),
        sa.Column(
            "credit_limit_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("max_lot_quantity", sa.Integer(), server_default=sa.text("200"), nullable=False),
        sa.Column("daily_purchase_limit_minor", sa.BigInteger(), nullable=True),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "commercial_model IN ('prepaid_wholesale', 'consignment')",
            name=op.f("ck_resellers_commercial_model"),
        ),
        sa.CheckConstraint(
            "status <> 'closed' OR closed_at IS NOT NULL", name=op.f("ck_resellers_closed_at")
        ),
        sa.CheckConstraint(
            "status <> 'suspended' OR suspended_at IS NOT NULL",
            name=op.f("ck_resellers_suspended_at"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'suspended', 'closed')",
            name=op.f("ck_resellers_status"),
        ),
        sa.CheckConstraint("credit_limit_minor >= 0", name=op.f("ck_resellers_credit_limit")),
        sa.CheckConstraint("daily_purchase_limit_minor > 0", name=op.f("ck_resellers_daily_limit")),
        sa.CheckConstraint("max_lot_quantity > 0", name=op.f("ck_resellers_max_lot")),
        sa.ForeignKeyConstraint(
            ["organization_id", "created_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_resellers_organization_id_created_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "member_id"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_resellers_organization_id_member_id_members"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_resellers")),
        sa.UniqueConstraint(
            "organization_id", "code", name=op.f("uq_resellers_organization_id_code")
        ),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_resellers_organization_id_id")),
        sa.UniqueConstraint(
            "organization_id", "member_id", name=op.f("uq_resellers_organization_id_member_id")
        ),
    )
    op.create_table(
        "reseller_hotspots",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("reseller_id", sa.Uuid(), nullable=False),
        sa.Column("hotspot_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id", "hotspot_id"],
            ["hotspots.organization_id", "hotspots.id"],
            name=op.f("fk_reseller_hotspots_organization_id_hotspot_id_hotspots"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_reseller_hotspots_organization_id_reseller_id_resellers"),
        ),
        sa.PrimaryKeyConstraint("reseller_id", "hotspot_id", name=op.f("pk_reseller_hotspots")),
    )
    op.create_table(
        "topup_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("reseller_id", sa.Uuid(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("external_reference", sa.Text(), nullable=True),
        sa.Column("proof_storage_key", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("approval_request_id", sa.Uuid(), nullable=True),
        sa.Column("payment_intent_id", sa.Uuid(), nullable=True),
        sa.Column("ledger_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "method = 'mobile_money' OR external_reference IS NOT NULL",
            name=op.f("ck_topup_requests_reference"),
        ),
        sa.CheckConstraint(
            "method IN ('manual_cash', 'manual_transfer', 'mobile_money')",
            name=op.f("ck_topup_requests_method"),
        ),
        sa.CheckConstraint(
            "status <> 'approved' OR ledger_transaction_id IS NOT NULL",
            name=op.f("ck_topup_requests_approved_posted"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')",
            name=op.f("ck_topup_requests_status"),
        ),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_topup_requests_amount_positive")),
        sa.ForeignKeyConstraint(
            ["organization_id", "approval_request_id"],
            ["approval_requests.organization_id", "approval_requests.id"],
            name="fk_topup_requests_approval",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "decided_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_topup_requests_organization_id_decided_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "ledger_transaction_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_topup_requests_ledger",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "requested_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_topup_requests_organization_id_requested_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_topup_requests_organization_id_reseller_id_resellers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_topup_requests")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_topup_requests_organization_id_id")
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name=op.f("uq_topup_requests_organization_id_idempotency_key"),
        ),
    )
    op.create_index(
        "uq_topup_requests_reference",
        "topup_requests",
        ["organization_id", "method", "external_reference"],
        unique=True,
        postgresql_where=sa.text(
            "external_reference IS NOT NULL AND status IN ('pending', 'approved')"
        ),
    )
    op.create_table(
        "reseller_payouts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("reseller_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("ledger_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('commission', 'wallet_withdrawal', 'consignment_settlement')",
            name=op.f("ck_reseller_payouts_kind"),
        ),
        sa.CheckConstraint(
            "status <> 'paid' OR ledger_transaction_id IS NOT NULL",
            name=op.f("ck_reseller_payouts_paid"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'paid', 'rejected')",
            name=op.f("ck_reseller_payouts_status"),
        ),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_reseller_payouts_amount_positive")),
        sa.ForeignKeyConstraint(
            ["organization_id", "approved_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_reseller_payouts_organization_id_approved_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "ledger_transaction_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_reseller_payouts_ledger",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_reseller_payouts_organization_id_reseller_id_resellers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reseller_payouts")),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name=op.f("uq_reseller_payouts_organization_id_idempotency_key"),
        ),
    )
    for table in ("resellers", "reseller_hotspots", "topup_requests", "reseller_payouts"):
        enable_tenant_rls(table)
    op.execute(_WALLETS_VIEW)


def downgrade() -> None:
    op.execute("DROP VIEW reseller_wallets")
    for table in ("reseller_payouts", "topup_requests", "reseller_hotspots", "resellers"):
        op.drop_table(table)
