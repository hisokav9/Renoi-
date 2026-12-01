"""Organisations, membres et contrôle d'accès (tables possédées par ce module)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    PrimaryKeyConstraint,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, CreatedAt, JsonDict, Timestamps, UUIDPrimaryKey


def _member_fk(column: str, *, name: str | None = None) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["organization_id", column], ["members.organization_id", "members.id"], name=name
    )


class Organization(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'suspended', 'closed')", name="status"),
    )

    name: Mapped[str]
    slug: Mapped[str] = mapped_column(unique=True)
    status: Mapped[str] = mapped_column(default="active", server_default="active")
    country_code: Mapped[str] = mapped_column(CHAR(2), default="NE", server_default="NE")
    currency: Mapped[str] = mapped_column(CHAR(3), default="XOF", server_default="XOF")
    timezone: Mapped[str] = mapped_column(default="Africa/Niamey", server_default="Africa/Niamey")
    settings: Mapped[JsonDict] = mapped_column(default=dict, server_default=text("'{}'::jsonb"))


class Member(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "members"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "telegram_user_id"),
        CheckConstraint(
            "role IN ('owner', 'manager', 'seller', 'reseller', 'support')", name="role"
        ),
        CheckConstraint("status IN ('invited', 'active', 'suspended', 'removed')", name="status"),
        Index("ix_members_telegram_user_id", "telegram_user_id"),
        # Un seul propriétaire actif ; le transfert est une procédure auditée.
        Index(
            "uq_members_one_owner",
            "organization_id",
            unique=True,
            postgresql_where=text("role = 'owner' AND status <> 'removed'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger)
    display_name: Mapped[str]
    role: Mapped[str]
    status: Mapped[str] = mapped_column(default="active", server_default="active")


class MemberPermission(Base):
    __tablename__ = "member_permissions"
    __table_args__ = (
        PrimaryKeyConstraint("member_id", "permission"),
        _member_fk("member_id"),
        _member_fk("granted_by"),
    )

    organization_id: Mapped[uuid.UUID]
    member_id: Mapped[uuid.UUID]
    permission: Mapped[str]
    granted_by: Mapped[uuid.UUID]
    granted_at: Mapped[datetime] = mapped_column(server_default=func.now())


class MemberInvitation(UUIDPrimaryKey, CreatedAt, Base):
    """Lien d'invitation Telegram : seule l'empreinte SHA-256 du jeton est stockée."""

    __tablename__ = "member_invitations"
    __table_args__ = (_member_fk("member_id"), _member_fk("created_by"))

    organization_id: Mapped[uuid.UUID]
    member_id: Mapped[uuid.UUID]
    token_sha256: Mapped[bytes] = mapped_column(unique=True)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]
    used_by_telegram_user_id: Mapped[int | None] = mapped_column(BigInteger)
    created_by: Mapped[uuid.UUID]


class MemberHotspotScope(Base):
    __tablename__ = "member_hotspot_scopes"
    __table_args__ = (
        PrimaryKeyConstraint("member_id", "hotspot_id"),
        _member_fk("member_id"),
        ForeignKeyConstraint(
            ["organization_id", "hotspot_id"], ["hotspots.organization_id", "hotspots.id"]
        ),
    )

    organization_id: Mapped[uuid.UUID]
    member_id: Mapped[uuid.UUID]
    hotspot_id: Mapped[uuid.UUID]


class ActionConfirmation(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "action_confirmations"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        _member_fk("actor_member_id"),
        CheckConstraint(
            "status IN ('pending', 'confirmed', 'cancelled', 'expired')", name="status"
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    actor_member_id: Mapped[uuid.UUID]
    action: Mapped[str]
    payload: Mapped[JsonDict]
    payload_sha256: Mapped[bytes]
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    expires_at: Mapped[datetime]
    decided_at: Mapped[datetime | None]


class ApprovalRequest(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        _member_fk("requested_by"),
        _member_fk("decided_by"),
        CheckConstraint("status IN ('pending', 'approved', 'rejected', 'expired')", name="status"),
        CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="four_eyes"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    action: Mapped[str]
    subject_type: Mapped[str]
    subject_id: Mapped[uuid.UUID]
    amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str]
    requested_by: Mapped[uuid.UUID]
    decided_by: Mapped[uuid.UUID | None]
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    expires_at: Mapped[datetime]
    decided_at: Mapped[datetime | None]


class PlatformStaff(UUIDPrimaryKey, CreatedAt, Base):
    """Personnel MikroZone : hors organisations, lecture seule pour le rôle applicatif."""

    __tablename__ = "platform_staff"
    __table_args__ = (
        CheckConstraint("role IN ('platform_admin', 'platform_support')", name="role"),
        CheckConstraint("status IN ('active', 'disabled')", name="status"),
    )

    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    role: Mapped[str]
    status: Mapped[str] = mapped_column(default="active", server_default="active")


class SupportAccessGrant(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "support_access_grants"
    __table_args__ = (
        # Nom explicite : la convention dépasserait 63 caractères (limite PostgreSQL).
        _member_fk("granted_by_member_id", name="fk_support_access_grants_granted_by_members"),
        CheckConstraint("scope IN ('read_only', 'network_operations')", name="scope"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("platform_staff.id"))
    granted_by_member_id: Mapped[uuid.UUID]
    scope: Mapped[str]
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
