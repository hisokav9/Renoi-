"""Réseau : routeurs (identifiants chiffrés seulement), Wi-Fi Zones, périmètre des membres.

Revision ID: 0003_reseau
Revises: 0002_acces
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from mikrozone.infra.migration_helpers import enable_tenant_rls

revision: str = "0003_reseau"
down_revision: str | Sequence[str] | None = "0002_acces"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "routers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending_enrollment", nullable=False),
        sa.Column("health", sa.Text(), server_default="unknown", nullable=False),
        sa.Column("connection_approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("connection_approved_by", sa.Uuid(), nullable=True),
        sa.Column("api_username", sa.Text(), nullable=True),
        sa.Column("api_credential_secret_id", sa.Uuid(), nullable=True),
        sa.Column("api_port", sa.Integer(), server_default=sa.text("8729"), nullable=False),
        sa.Column("tls_cert_sha256", postgresql.BYTEA(), nullable=True),
        sa.Column("board_name", sa.Text(), nullable=True),
        sa.Column("serial_number", sa.Text(), nullable=True),
        sa.Column("architecture", sa.Text(), nullable=True),
        sa.Column("routeros_version", sa.Text(), nullable=True),
        sa.Column("storage_prefix", sa.Text(), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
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
            "health IN ('unknown', 'online', 'degraded', 'offline')", name=op.f("ck_routers_health")
        ),
        sa.CheckConstraint(
            "status <> 'active' OR connection_approved_at IS NOT NULL",
            name=op.f("ck_routers_approved_if_active"),
        ),
        sa.CheckConstraint(
            "status IN ('pending_enrollment', 'enrolled', 'active', 'disabled', 'decommissioned')",
            name=op.f("ck_routers_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "api_credential_secret_id"],
            ["secrets.organization_id", "secrets.id"],
            name=op.f("fk_routers_organization_id_api_credential_secret_id_secrets"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "connection_approved_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_routers_organization_id_connection_approved_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_routers_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_routers")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_routers_organization_id_id")),
        sa.UniqueConstraint(
            "organization_id", "name", name=op.f("uq_routers_organization_id_name")
        ),
    )
    op.create_table(
        "hotspots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("router_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("ros_server_name", sa.Text(), nullable=False),
        sa.Column("ros_profile_name", sa.Text(), nullable=False),
        sa.Column("active_html_directory", sa.Text(), nullable=True),
        sa.Column("fallback_portal_url", sa.Text(), nullable=True),
        sa.Column("checkout_public_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default="draft", nullable=False),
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
            "status IN ('draft', 'active', 'suspended', 'archived')",
            name=op.f("ck_hotspots_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "router_id"],
            ["routers.organization_id", "routers.id"],
            name=op.f("fk_hotspots_organization_id_router_id_routers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hotspots")),
        sa.UniqueConstraint("checkout_public_id", name=op.f("uq_hotspots_checkout_public_id")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_hotspots_organization_id_id")),
        sa.UniqueConstraint(
            "router_id", "ros_server_name", name=op.f("uq_hotspots_router_id_ros_server_name")
        ),
    )
    op.create_table(
        "member_hotspot_scopes",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("member_id", sa.Uuid(), nullable=False),
        sa.Column("hotspot_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id", "hotspot_id"],
            ["hotspots.organization_id", "hotspots.id"],
            name=op.f("fk_member_hotspot_scopes_organization_id_hotspot_id_hotspots"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "member_id"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_member_hotspot_scopes_organization_id_member_id_members"),
        ),
        sa.PrimaryKeyConstraint("member_id", "hotspot_id", name=op.f("pk_member_hotspot_scopes")),
    )
    for table in ("routers", "hotspots", "member_hotspot_scopes"):
        enable_tenant_rls(table)


def downgrade() -> None:
    for table in ("member_hotspot_scopes", "hotspots", "routers"):
        op.drop_table(table)
