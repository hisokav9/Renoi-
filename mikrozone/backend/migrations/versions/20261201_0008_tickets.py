"""Tickets : lots, tickets, attributions, journal, impressions, comptes Hotspot.

Revision ID: 0008_tickets
Revises: 0007_catalogue
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import Text
from sqlalchemy.dialects import postgresql

from mikrozone.infra.migration_helpers import append_only, enable_tenant_rls

revision: str = "0008_tickets"
down_revision: str | Sequence[str] | None = "0007_catalogue"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "voucher_batches",
    "vouchers",
    "voucher_assignments",
    "voucher_events",
    "voucher_print_jobs",
    "hotspot_users",
)


def upgrade() -> None:
    op.create_table(
        "voucher_batches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("hotspot_id", sa.Uuid(), nullable=False),
        sa.Column("offer_id", sa.Uuid(), nullable=False),
        sa.Column("reseller_id", sa.Uuid(), nullable=True),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price_minor", sa.BigInteger(), nullable=False),
        sa.Column("total_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("status", sa.Text(), server_default="draft", nullable=False),
        sa.Column("code_policy", postgresql.JSONB(astext_type=Text()), nullable=False),
        sa.Column("router_sync_status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("reserve_tx_id", sa.Uuid(), nullable=True),
        sa.Column("capture_tx_id", sa.Uuid(), nullable=True),
        sa.Column("release_tx_id", sa.Uuid(), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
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
            "(purpose = 'reseller_lot') = (reseller_id IS NOT NULL)",
            name=op.f("ck_voucher_batches_reseller"),
        ),
        sa.CheckConstraint(
            "purpose IN ('stock', 'reseller_lot', 'online_sale', 'import')",
            name=op.f("ck_voucher_batches_purpose"),
        ),
        sa.CheckConstraint(
            "router_sync_status IN ('pending', 'partial', 'synced', 'failed', 'not_required')",
            name=op.f("ck_voucher_batches_router_sync_status"),
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'reserved', 'generating', 'assigned', 'partially_used', 'completed', 'cancelled', 'failed')",
            name=op.f("ck_voucher_batches_status"),
        ),
        sa.CheckConstraint(
            "capture_tx_id IS NULL OR release_tx_id IS NULL",
            name=op.f("ck_voucher_batches_settlement"),
        ),
        sa.CheckConstraint("quantity BETWEEN 1 AND 5000", name=op.f("ck_voucher_batches_quantity")),
        sa.CheckConstraint(
            "total_amount_minor = quantity * unit_price_minor",
            name=op.f("ck_voucher_batches_total"),
        ),
        sa.CheckConstraint("unit_price_minor >= 0", name=op.f("ck_voucher_batches_unit_price")),
        sa.ForeignKeyConstraint(
            ["organization_id", "capture_tx_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_voucher_batches_capture_tx",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "created_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_voucher_batches_organization_id_created_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "hotspot_id"],
            ["hotspots.organization_id", "hotspots.id"],
            name=op.f("fk_voucher_batches_organization_id_hotspot_id_hotspots"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "offer_id"],
            ["offers.organization_id", "offers.id"],
            name=op.f("fk_voucher_batches_organization_id_offer_id_offers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "release_tx_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_voucher_batches_release_tx",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_voucher_batches_organization_id_reseller_id_resellers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reserve_tx_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_voucher_batches_reserve_tx",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_voucher_batches")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_voucher_batches_organization_id_id")
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name=op.f("uq_voucher_batches_organization_id_idempotency_key"),
        ),
    )
    op.create_index(
        "ix_voucher_batches_reseller",
        "voucher_batches",
        ["organization_id", "reseller_id", sa.literal_column("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_voucher_batches_status", "voucher_batches", ["organization_id", "status"], unique=False
    )
    op.create_table(
        "vouchers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("hotspot_id", sa.Uuid(), nullable=False),
        sa.Column("router_id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("offer_id", sa.Uuid(), nullable=False),
        sa.Column("code_hmac", postgresql.BYTEA(), nullable=False),
        sa.Column("code_ciphertext", postgresql.BYTEA(), nullable=False),
        sa.Column("code_hint", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="created", nullable=False),
        sa.Column("reseller_id", sa.Uuid(), nullable=True),
        sa.Column("price_minor", sa.BigInteger(), nullable=False),
        sa.Column("router_sync_status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sold_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "router_sync_status IN ('pending', 'synced', 'failed', 'removed')",
            name=op.f("ck_vouchers_router_sync_status"),
        ),
        sa.CheckConstraint(
            "status <> 'activated' OR activated_at IS NOT NULL", name=op.f("ck_vouchers_activated")
        ),
        sa.CheckConstraint(
            "status <> 'revoked' OR (revoked_at IS NOT NULL AND revoke_reason IS NOT NULL)",
            name=op.f("ck_vouchers_revoked"),
        ),
        sa.CheckConstraint(
            "status <> 'sold' OR sold_at IS NOT NULL", name=op.f("ck_vouchers_sold")
        ),
        sa.CheckConstraint(
            "status IN ('created', 'assigned', 'sold', 'activated', 'expired', 'revoked')",
            name=op.f("ck_vouchers_status"),
        ),
        sa.CheckConstraint("price_minor >= 0", name=op.f("ck_vouchers_price")),
        sa.ForeignKeyConstraint(
            ["organization_id", "batch_id"],
            ["voucher_batches.organization_id", "voucher_batches.id"],
            name=op.f("fk_vouchers_organization_id_batch_id_voucher_batches"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "hotspot_id"],
            ["hotspots.organization_id", "hotspots.id"],
            name=op.f("fk_vouchers_organization_id_hotspot_id_hotspots"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "offer_id"],
            ["offers.organization_id", "offers.id"],
            name=op.f("fk_vouchers_organization_id_offer_id_offers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_vouchers_organization_id_reseller_id_resellers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "router_id"],
            ["routers.organization_id", "routers.id"],
            name=op.f("fk_vouchers_organization_id_router_id_routers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_vouchers")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_vouchers_organization_id_id")),
        sa.UniqueConstraint("router_id", "code_hmac", name=op.f("uq_vouchers_router_id_code_hmac")),
    )
    op.create_index("ix_vouchers_batch", "vouchers", ["batch_id"], unique=False)
    op.create_index(
        "ix_vouchers_org_status",
        "vouchers",
        ["organization_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_vouchers_reseller_status",
        "vouchers",
        ["organization_id", "reseller_id", "status"],
        unique=False,
        postgresql_where=sa.text("reseller_id IS NOT NULL"),
    )
    op.create_table(
        "voucher_assignments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("voucher_id", sa.Uuid(), nullable=False),
        sa.Column("reseller_id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("assigned_by", sa.Uuid(), nullable=False),
        sa.Column(
            "assigned_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("unassigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id", "assigned_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_voucher_assignments_organization_id_assigned_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "batch_id"],
            ["voucher_batches.organization_id", "voucher_batches.id"],
            name=op.f("fk_voucher_assignments_organization_id_batch_id_voucher_batches"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_voucher_assignments_organization_id_reseller_id_resellers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "voucher_id"],
            ["vouchers.organization_id", "vouchers.id"],
            name=op.f("fk_voucher_assignments_organization_id_voucher_id_vouchers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_voucher_assignments")),
    )
    op.create_index(
        "ix_voucher_assignments_reseller",
        "voucher_assignments",
        ["organization_id", "reseller_id", sa.literal_column("assigned_at DESC")],
        unique=False,
    )
    op.create_index(
        "uq_voucher_assignments_current",
        "voucher_assignments",
        ["voucher_id"],
        unique=True,
        postgresql_where=sa.text("unassigned_at IS NULL"),
    )
    op.create_table(
        "voucher_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("voucher_id", sa.Uuid(), nullable=False),
        sa.Column("from_status", sa.Text(), nullable=True),
        sa.Column("to_status", sa.Text(), nullable=False),
        sa.Column("actor_type", sa.Text(), nullable=False),
        sa.Column("actor_member_id", sa.Uuid(), nullable=True),
        sa.Column("reference_type", sa.Text(), nullable=True),
        sa.Column("reference_id", sa.Uuid(), nullable=True),
        sa.Column(
            "data",
            postgresql.JSONB(astext_type=Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "actor_type IN ('member', 'system', 'router', 'provider')",
            name=op.f("ck_voucher_events_actor_type"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "voucher_id"],
            ["vouchers.organization_id", "vouchers.id"],
            name=op.f("fk_voucher_events_organization_id_voucher_id_vouchers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_voucher_events")),
    )
    op.create_index(
        "ix_voucher_events_voucher", "voucher_events", ["voucher_id", "id"], unique=False
    )
    op.create_table(
        "voucher_print_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=False),
        sa.Column("format", sa.Text(), nullable=False),
        sa.Column("template", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="queued", nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "format IN ('pdf_a4', 'pdf_thermal_58', 'pdf_thermal_80')",
            name=op.f("ck_voucher_print_jobs_format"),
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'rendering', 'ready', 'failed', 'expired')",
            name=op.f("ck_voucher_print_jobs_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "batch_id"],
            ["voucher_batches.organization_id", "voucher_batches.id"],
            name=op.f("fk_voucher_print_jobs_organization_id_batch_id_voucher_batches"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "requested_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_voucher_print_jobs_organization_id_requested_by_members"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_voucher_print_jobs")),
    )
    op.create_table(
        "hotspot_users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("router_id", sa.Uuid(), nullable=False),
        sa.Column("hotspot_id", sa.Uuid(), nullable=True),
        sa.Column("username_hmac", postgresql.BYTEA(), nullable=False),
        sa.Column("username", sa.Text(), nullable=True),
        sa.Column("voucher_id", sa.Uuid(), nullable=True),
        sa.Column("user_profile_id", sa.Uuid(), nullable=True),
        sa.Column("ros_id", sa.Text(), nullable=True),
        sa.Column("ownership", sa.Text(), server_default="mikrozone", nullable=False),
        sa.Column("disabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("limit_uptime_s", sa.Integer(), nullable=True),
        sa.Column("limit_bytes_total", sa.BigInteger(), nullable=True),
        sa.Column("uptime_used_s", sa.BigInteger(), nullable=True),
        sa.Column("bytes_in", sa.BigInteger(), nullable=True),
        sa.Column("bytes_out", sa.BigInteger(), nullable=True),
        sa.Column("first_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sync_status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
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
            "ownership IN ('mikrozone', 'mikhmon', 'external')",
            name=op.f("ck_hotspot_users_ownership"),
        ),
        sa.CheckConstraint(
            "sync_status IN ('pending', 'synced', 'drifted', 'error', 'missing_on_router')",
            name=op.f("ck_hotspot_users_sync_status"),
        ),
        sa.CheckConstraint(
            "voucher_id IS NULL OR username IS NULL", name=op.f("ck_hotspot_users_voucher_username")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "hotspot_id"],
            ["hotspots.organization_id", "hotspots.id"],
            name=op.f("fk_hotspot_users_organization_id_hotspot_id_hotspots"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "router_id"],
            ["routers.organization_id", "routers.id"],
            name=op.f("fk_hotspot_users_organization_id_router_id_routers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "user_profile_id"],
            ["hotspot_user_profiles.organization_id", "hotspot_user_profiles.id"],
            name="fk_hotspot_users_user_profile",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "voucher_id"],
            ["vouchers.organization_id", "vouchers.id"],
            name=op.f("fk_hotspot_users_organization_id_voucher_id_vouchers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hotspot_users")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_hotspot_users_organization_id_id")
        ),
        sa.UniqueConstraint(
            "router_id", "username_hmac", name=op.f("uq_hotspot_users_router_id_username_hmac")
        ),
        sa.UniqueConstraint("voucher_id", name=op.f("uq_hotspot_users_voucher_id")),
    )
    op.create_index(
        "ix_hotspot_users_expiry",
        "hotspot_users",
        ["router_id", "expires_at"],
        unique=False,
        postgresql_where=sa.text("expires_at IS NOT NULL"),
    )
    for table in TABLES:
        enable_tenant_rls(table)
    append_only("voucher_events")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
