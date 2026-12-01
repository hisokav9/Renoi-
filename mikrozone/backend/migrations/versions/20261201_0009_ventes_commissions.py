"""Ventes et commissions.

La clé étrangère sales.payment_intent_id sera ajoutée avec les paiements (lot 9).

Revision ID: 0009_ventes_commissions
Revises: 0008_tickets
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from mikrozone.infra.migration_helpers import enable_tenant_rls

revision: str = "0009_ventes_commissions"
down_revision: str | Sequence[str] | None = "0008_tickets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("sales", "commission_rules", "commission_accruals")


def upgrade() -> None:
    op.create_table(
        "sales",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("hotspot_id", sa.Uuid(), nullable=False),
        sa.Column("voucher_id", sa.Uuid(), nullable=False),
        sa.Column("offer_id", sa.Uuid(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("seller_member_id", sa.Uuid(), nullable=True),
        sa.Column("reseller_id", sa.Uuid(), nullable=True),
        sa.Column("payment_intent_id", sa.Uuid(), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("status", sa.Text(), server_default="confirmed", nullable=False),
        sa.Column("sold_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("declared_by", sa.Uuid(), nullable=True),
        sa.Column("ledger_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_reason", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "channel <> 'counter' OR seller_member_id IS NOT NULL", name=op.f("ck_sales_counter")
        ),
        sa.CheckConstraint(
            "channel <> 'online' OR payment_intent_id IS NOT NULL", name=op.f("ck_sales_online")
        ),
        sa.CheckConstraint(
            "channel <> 'reseller' OR reseller_id IS NOT NULL", name=op.f("ck_sales_reseller")
        ),
        sa.CheckConstraint(
            "channel IN ('online', 'counter', 'reseller', 'import')", name=op.f("ck_sales_channel")
        ),
        sa.CheckConstraint(
            "status = 'confirmed' OR (cancelled_at IS NOT NULL AND cancel_reason IS NOT NULL)",
            name=op.f("ck_sales_cancelled"),
        ),
        sa.CheckConstraint(
            "status IN ('confirmed', 'cancelled', 'refunded')", name=op.f("ck_sales_status")
        ),
        sa.CheckConstraint("amount_minor >= 0", name=op.f("ck_sales_amount")),
        sa.ForeignKeyConstraint(
            ["organization_id", "declared_by"],
            ["members.organization_id", "members.id"],
            name="fk_sales_declared_by",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "hotspot_id"],
            ["hotspots.organization_id", "hotspots.id"],
            name=op.f("fk_sales_organization_id_hotspot_id_hotspots"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "ledger_transaction_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_sales_ledger",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "offer_id"],
            ["offers.organization_id", "offers.id"],
            name=op.f("fk_sales_organization_id_offer_id_offers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_sales_organization_id_reseller_id_resellers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "seller_member_id"],
            ["members.organization_id", "members.id"],
            name="fk_sales_seller",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "voucher_id"],
            ["vouchers.organization_id", "vouchers.id"],
            name=op.f("fk_sales_organization_id_voucher_id_vouchers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sales")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_sales_organization_id_id")),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name=op.f("uq_sales_organization_id_idempotency_key"),
        ),
    )
    op.create_index(
        "ix_sales_org_sold",
        "sales",
        ["organization_id", sa.literal_column("sold_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_sales_reseller",
        "sales",
        ["organization_id", "reseller_id", sa.literal_column("sold_at DESC")],
        unique=False,
        postgresql_where=sa.text("reseller_id IS NOT NULL"),
    )
    op.create_index(
        "uq_sales_voucher_confirmed",
        "sales",
        ["voucher_id"],
        unique=True,
        postgresql_where=sa.text("status = 'confirmed'"),
    )
    op.create_table(
        "commission_rules",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("hotspot_id", sa.Uuid(), nullable=True),
        sa.Column("offer_id", sa.Uuid(), nullable=True),
        sa.Column("reseller_id", sa.Uuid(), nullable=True),
        sa.Column("beneficiary_role", sa.Text(), server_default="reseller", nullable=False),
        sa.Column("trigger_event", sa.Text(), nullable=False),
        sa.Column("rule_type", sa.Text(), nullable=False),
        sa.Column("rule_value", sa.BigInteger(), nullable=False),
        sa.Column("valid_during", postgresql.TSTZRANGE(), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        postgresql.ExcludeConstraint(
            (sa.column("organization_id"), "="),
            (sa.text("coalesce(hotspot_id, mz_any())"), "="),
            (sa.text("coalesce(offer_id, mz_any())"), "="),
            (sa.text("coalesce(reseller_id, mz_any())"), "="),
            (sa.column("beneficiary_role"), "="),
            (sa.column("valid_during"), "&&"),
            where=sa.text("status = 'active'"),
            using="gist",
            name="ex_commission_rules_scope",
        ),
        sa.CheckConstraint(
            "beneficiary_role IN ('reseller', 'seller')",
            name=op.f("ck_commission_rules_beneficiary_role"),
        ),
        sa.CheckConstraint(
            "rule_type <> 'percent_of_collected' OR rule_value <= 10000",
            name=op.f("ck_commission_rules_percent_max"),
        ),
        sa.CheckConstraint(
            "rule_type IN ('fixed_per_voucher', 'percent_of_collected')",
            name=op.f("ck_commission_rules_rule_type"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'archived')", name=op.f("ck_commission_rules_status")
        ),
        sa.CheckConstraint(
            "trigger_event IN ('sale_confirmed', 'activation')",
            name=op.f("ck_commission_rules_trigger_event"),
        ),
        sa.CheckConstraint("rule_value >= 0", name=op.f("ck_commission_rules_rule_value")),
        sa.ForeignKeyConstraint(
            ["organization_id", "created_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_commission_rules_organization_id_created_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "hotspot_id"],
            ["hotspots.organization_id", "hotspots.id"],
            name=op.f("fk_commission_rules_organization_id_hotspot_id_hotspots"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "offer_id"],
            ["offers.organization_id", "offers.id"],
            name=op.f("fk_commission_rules_organization_id_offer_id_offers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_commission_rules_organization_id_reseller_id_resellers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_commission_rules")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_commission_rules_organization_id_id")
        ),
    )
    op.create_table(
        "commission_accruals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("rule_id", sa.Uuid(), nullable=False),
        sa.Column("voucher_id", sa.Uuid(), nullable=False),
        sa.Column("sale_id", sa.Uuid(), nullable=True),
        sa.Column("beneficiary_role", sa.Text(), nullable=False),
        sa.Column("beneficiary_id", sa.Uuid(), nullable=False),
        sa.Column("trigger_event", sa.Text(), nullable=False),
        sa.Column("base_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), server_default="accrued", nullable=False),
        sa.Column("accrual_tx_id", sa.Uuid(), nullable=False),
        sa.Column("reversal_tx_id", sa.Uuid(), nullable=True),
        sa.Column("reversal_reason", sa.Text(), nullable=True),
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "beneficiary_role IN ('reseller', 'seller')",
            name=op.f("ck_commission_accruals_beneficiary_role"),
        ),
        sa.CheckConstraint(
            "status <> 'reversed' OR (reversal_tx_id IS NOT NULL AND reversal_reason IS NOT NULL)",
            name=op.f("ck_commission_accruals_reversed"),
        ),
        sa.CheckConstraint(
            "status IN ('accrued', 'reversed', 'settled')",
            name=op.f("ck_commission_accruals_status"),
        ),
        sa.CheckConstraint("amount_minor >= 0", name=op.f("ck_commission_accruals_amount")),
        sa.ForeignKeyConstraint(
            ["organization_id", "accrual_tx_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_commission_accruals_accrual_tx",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reversal_tx_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_commission_accruals_reversal_tx",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "rule_id"],
            ["commission_rules.organization_id", "commission_rules.id"],
            name=op.f("fk_commission_accruals_organization_id_rule_id_commission_rules"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "sale_id"],
            ["sales.organization_id", "sales.id"],
            name=op.f("fk_commission_accruals_organization_id_sale_id_sales"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "voucher_id"],
            ["vouchers.organization_id", "vouchers.id"],
            name=op.f("fk_commission_accruals_organization_id_voucher_id_vouchers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_commission_accruals")),
        sa.UniqueConstraint(
            "voucher_id",
            "beneficiary_role",
            name=op.f("uq_commission_accruals_voucher_id_beneficiary_role"),
        ),
    )
    for table in TABLES:
        enable_tenant_rls(table)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
