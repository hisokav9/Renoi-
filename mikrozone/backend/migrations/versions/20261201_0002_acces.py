"""Accès : membres, permissions accordées, invitations, confirmations, double validation, personnel plateforme.

Revision ID: 0002_acces
Revises: 0001_socle
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from mikrozone.infra.migration_helpers import (
    enable_tenant_rls,
    entry_point_function,
    read_only_for_app,
)

revision: str = "0002_acces"
down_revision: str | Sequence[str] | None = "0001_socle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MEMBERSHIPS = """
CREATE FUNCTION iam_memberships_for_telegram(p_telegram_user_id bigint)
RETURNS TABLE (organization_id uuid, member_id uuid, role text, member_status text,
               organization_name text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
  SELECT m.organization_id, m.id, m.role, m.status, o.name
    FROM members m JOIN organizations o ON o.id = m.organization_id
   WHERE m.telegram_user_id = p_telegram_user_id
     AND m.status IN ('active', 'suspended') AND o.status = 'active'
$$
"""

_INVITATION = """
CREATE FUNCTION iam_resolve_invitation(p_token_sha256 bytea)
RETURNS TABLE (organization_id uuid, member_id uuid, expires_at timestamptz,
               used_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
  SELECT i.organization_id, i.member_id, i.expires_at, i.used_at
    FROM member_invitations i JOIN organizations o ON o.id = i.organization_id
   WHERE i.token_sha256 = p_token_sha256 AND o.status = 'active'
$$
"""

_TENANT_TABLES = (
    "members",
    "member_permissions",
    "member_invitations",
    "action_confirmations",
    "approval_requests",
    "support_access_grants",
)


def upgrade() -> None:
    op.create_table(
        "members",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("telegram_user_id", sa.BigInteger(), nullable=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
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
            "role IN ('owner', 'manager', 'seller', 'reseller', 'support')",
            name=op.f("ck_members_role"),
        ),
        sa.CheckConstraint(
            "status IN ('invited', 'active', 'suspended', 'removed')",
            name=op.f("ck_members_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_members_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_members")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_members_organization_id_id")),
        sa.UniqueConstraint(
            "organization_id",
            "telegram_user_id",
            name=op.f("uq_members_organization_id_telegram_user_id"),
        ),
    )
    op.create_index("ix_members_telegram_user_id", "members", ["telegram_user_id"], unique=False)
    op.create_index(
        "uq_members_one_owner",
        "members",
        ["organization_id"],
        unique=True,
        postgresql_where=sa.text("role = 'owner' AND status <> 'removed'"),
    )
    op.create_table(
        "member_permissions",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("member_id", sa.Uuid(), nullable=False),
        sa.Column("permission", sa.Text(), nullable=False),
        sa.Column("granted_by", sa.Uuid(), nullable=False),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "granted_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_member_permissions_organization_id_granted_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "member_id"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_member_permissions_organization_id_member_id_members"),
        ),
        sa.PrimaryKeyConstraint("member_id", "permission", name=op.f("pk_member_permissions")),
    )
    op.create_table(
        "member_invitations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("member_id", sa.Uuid(), nullable=False),
        sa.Column("token_sha256", postgresql.BYTEA(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_by_telegram_user_id", sa.BigInteger(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "created_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_member_invitations_organization_id_created_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "member_id"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_member_invitations_organization_id_member_id_members"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_member_invitations")),
        sa.UniqueConstraint("token_sha256", name=op.f("uq_member_invitations_token_sha256")),
    )
    op.create_table(
        "action_confirmations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("actor_member_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("payload_sha256", postgresql.BYTEA(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'confirmed', 'cancelled', 'expired')",
            name=op.f("ck_action_confirmations_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "actor_member_id"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_action_confirmations_organization_id_actor_member_id_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_action_confirmations_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_action_confirmations")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_action_confirmations_organization_id_id")
        ),
    )
    op.create_table(
        "approval_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("subject_type", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'expired')",
            name=op.f("ck_approval_requests_status"),
        ),
        sa.CheckConstraint(
            "decided_by IS NULL OR decided_by <> requested_by",
            name=op.f("ck_approval_requests_four_eyes"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "decided_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_approval_requests_organization_id_decided_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "requested_by"],
            ["members.organization_id", "members.id"],
            name=op.f("fk_approval_requests_organization_id_requested_by_members"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_approval_requests_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approval_requests")),
        sa.UniqueConstraint(
            "organization_id", "id", name=op.f("uq_approval_requests_organization_id_id")
        ),
    )
    op.create_table(
        "platform_staff",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("telegram_user_id", sa.BigInteger(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('platform_admin', 'platform_support')", name=op.f("ck_platform_staff_role")
        ),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')", name=op.f("ck_platform_staff_status")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_platform_staff")),
        sa.UniqueConstraint("telegram_user_id", name=op.f("uq_platform_staff_telegram_user_id")),
    )
    op.create_table(
        "support_access_grants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("staff_id", sa.Uuid(), nullable=False),
        sa.Column("granted_by_member_id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "scope IN ('read_only', 'network_operations')",
            name=op.f("ck_support_access_grants_scope"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "granted_by_member_id"],
            ["members.organization_id", "members.id"],
            name="fk_support_access_grants_granted_by_members",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_support_access_grants_organization_id_organizations"),
        ),
        sa.ForeignKeyConstraint(
            ["staff_id"],
            ["platform_staff.id"],
            name=op.f("fk_support_access_grants_staff_id_platform_staff"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_support_access_grants")),
    )
    for table in _TENANT_TABLES:
        enable_tenant_rls(table)
    read_only_for_app("platform_staff")
    # Points d'entrée « avant tenant » : bot (qui est ce compte Telegram ?) et invitations.
    entry_point_function(_MEMBERSHIPS, "iam_memberships_for_telegram(bigint)")
    entry_point_function(_INVITATION, "iam_resolve_invitation(bytea)")


def downgrade() -> None:
    op.execute("DROP FUNCTION iam_resolve_invitation(bytea), iam_memberships_for_telegram(bigint)")
    for table in (
        "support_access_grants",
        "platform_staff",
        "approval_requests",
        "action_confirmations",
        "member_invitations",
        "member_permissions",
        "members",
    ):
        op.drop_table(table)
