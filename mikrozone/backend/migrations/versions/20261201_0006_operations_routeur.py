"""Opérations routeur : file d'attente, bail, journal d'exécution.

Revision ID: 0006_operations_routeur
Revises: 0005_revendeurs
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import Text
from sqlalchemy.dialects import postgresql

from mikrozone.infra.migration_helpers import append_only, enable_tenant_rls

revision: str = "0006_operations_routeur"
down_revision: str | Sequence[str] | None = "0005_revendeurs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("router_operations", "router_operation_events")


def upgrade() -> None:
    op.create_table(
        "router_operations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("router_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("action_version", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("mutating", sa.Boolean(), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=Text()), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("confirmation_id", sa.Uuid(), nullable=True),
        sa.Column("requested_by_member_id", sa.Uuid(), nullable=True),
        sa.Column("requested_by_system", sa.Text(), nullable=True),
        sa.Column("attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.SmallInteger(), server_default=sa.text("5"), nullable=False),
        sa.Column("lease_owner", sa.Text(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=Text()), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("parent_operation_id", sa.Uuid(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending_confirmation', 'queued', 'running', 'verifying', 'succeeded', 'failed', 'compensating', 'rolled_back', 'cancelled')",
            name=op.f("ck_router_operations_status"),
        ),
        sa.CheckConstraint(
            "requested_by_member_id IS NOT NULL OR requested_by_system IS NOT NULL",
            name=op.f("ck_router_operations_requested_by"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "confirmation_id"],
            ["action_confirmations.organization_id", "action_confirmations.id"],
            name="fk_router_operations_confirmation",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "parent_operation_id"],
            ["router_operations.organization_id", "router_operations.id"],
            name="fk_router_operations_parent",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "requested_by_member_id"],
            ["members.organization_id", "members.id"],
            name="fk_router_operations_requested_by",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "router_id"],
            ["routers.organization_id", "routers.id"],
            name=op.f("fk_router_operations_organization_id_router_id_routers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_router_operations")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_router_operations_organization_id_id")
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name=op.f("uq_router_operations_organization_id_idempotency_key"),
        ),
    )
    op.create_index(
        "ix_router_operations_queue",
        "router_operations",
        ["router_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_router_operations_one_mutation",
        "router_operations",
        ["router_id"],
        unique=True,
        postgresql_where=sa.text("mutating AND status IN ('running', 'verifying', 'compensating')"),
    )
    op.create_table(
        "router_operation_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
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
        sa.ForeignKeyConstraint(
            ["organization_id", "operation_id"],
            ["router_operations.organization_id", "router_operations.id"],
            name="fk_router_operation_events_operation",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_router_operation_events")),
    )
    op.create_index(
        "ix_router_operation_events_op",
        "router_operation_events",
        ["operation_id", "id"],
        unique=False,
    )
    for table in TABLES:
        enable_tenant_rls(table)
    append_only("router_operation_events")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
