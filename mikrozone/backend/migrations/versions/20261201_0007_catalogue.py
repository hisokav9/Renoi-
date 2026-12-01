"""Catalogue : profils RouterOS, forfaits, prix revendeur.

Revision ID: 0007_catalogue
Revises: 0006_operations_routeur
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from mikrozone.infra.migration_helpers import enable_tenant_rls

revision: str = "0007_catalogue"
down_revision: str | Sequence[str] | None = "0006_operations_routeur"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("hotspot_user_profiles", "offers", "reseller_prices")


def upgrade() -> None:
    op.create_table(
        "hotspot_user_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("router_id", sa.Uuid(), nullable=False),
        sa.Column("ros_name", sa.Text(), nullable=False),
        sa.Column("ros_id", sa.Text(), nullable=True),
        sa.Column("rate_limit", sa.Text(), nullable=True),
        sa.Column("shared_users", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("session_timeout_s", sa.Integer(), nullable=True),
        sa.Column("idle_timeout_s", sa.Integer(), nullable=True),
        sa.Column("keepalive_timeout_s", sa.Integer(), nullable=True),
        sa.Column("address_pool", sa.Text(), nullable=True),
        sa.Column("on_login_script_version", sa.Text(), nullable=True),
        sa.Column("ownership", sa.Text(), server_default="mikrozone", nullable=False),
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
            name=op.f("ck_hotspot_user_profiles_ownership"),
        ),
        sa.CheckConstraint(
            "sync_status IN ('pending', 'synced', 'drifted', 'error', 'missing_on_router')",
            name=op.f("ck_hotspot_user_profiles_sync_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "router_id"],
            ["routers.organization_id", "routers.id"],
            name=op.f("fk_hotspot_user_profiles_organization_id_router_id_routers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hotspot_user_profiles")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_hotspot_user_profiles_organization_id_id")
        ),
        sa.UniqueConstraint(
            "router_id", "ros_name", name=op.f("uq_hotspot_user_profiles_router_id_ros_name")
        ),
    )
    op.create_table(
        "offers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("hotspot_id", sa.Uuid(), nullable=False),
        sa.Column("user_profile_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("price_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), server_default="XOF", nullable=False),
        sa.Column("validity_s", sa.Integer(), nullable=True),
        sa.Column("uptime_limit_s", sa.Integer(), nullable=True),
        sa.Column("data_limit_bytes", sa.BigInteger(), nullable=True),
        sa.Column(
            "visible_on_portal", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("sellable_online", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column("sort_order", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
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
        sa.CheckConstraint("status IN ('active', 'archived')", name=op.f("ck_offers_status")),
        sa.CheckConstraint("data_limit_bytes > 0", name=op.f("ck_offers_data_limit")),
        sa.CheckConstraint("price_minor >= 0", name=op.f("ck_offers_price")),
        sa.CheckConstraint("uptime_limit_s > 0", name=op.f("ck_offers_uptime_limit")),
        sa.CheckConstraint("validity_s > 0", name=op.f("ck_offers_validity")),
        sa.CheckConstraint(
            "validity_s IS NOT NULL OR uptime_limit_s IS NOT NULL OR data_limit_bytes IS NOT NULL",
            name=op.f("ck_offers_has_limit"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "hotspot_id"],
            ["hotspots.organization_id", "hotspots.id"],
            name=op.f("fk_offers_organization_id_hotspot_id_hotspots"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "user_profile_id"],
            ["hotspot_user_profiles.organization_id", "hotspot_user_profiles.id"],
            name="fk_offers_user_profile",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_offers")),
        sa.UniqueConstraint("hotspot_id", "code", name=op.f("uq_offers_hotspot_id_code")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_offers_organization_id_id")),
    )
    op.create_table(
        "reseller_prices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("offer_id", sa.Uuid(), nullable=False),
        sa.Column("reseller_id", sa.Uuid(), nullable=True),
        sa.Column("wholesale_price_minor", sa.BigInteger(), nullable=False),
        sa.Column("retail_price_minor", sa.BigInteger(), nullable=False),
        sa.Column("valid_during", postgresql.TSTZRANGE(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        postgresql.ExcludeConstraint(
            (sa.column("organization_id"), "="),
            (sa.column("offer_id"), "="),
            (sa.text("coalesce(reseller_id, mz_any())"), "="),
            (sa.column("valid_during"), "&&"),
            using="gist",
            name="ex_reseller_prices_period",
        ),
        sa.CheckConstraint(
            "retail_price_minor >= wholesale_price_minor", name=op.f("ck_reseller_prices_retail")
        ),
        sa.CheckConstraint("wholesale_price_minor >= 0", name=op.f("ck_reseller_prices_wholesale")),
        sa.ForeignKeyConstraint(
            ["organization_id", "created_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_reseller_prices_organization_id_created_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "offer_id"],
            ["offers.organization_id", "offers.id"],
            name=op.f("fk_reseller_prices_organization_id_offer_id_offers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reseller_id"],
            ["resellers.organization_id", "resellers.id"],
            name=op.f("fk_reseller_prices_organization_id_reseller_id_resellers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reseller_prices")),
    )
    for table in TABLES:
        enable_tenant_rls(table)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
