"""Routeurs et Wi-Fi Zones (tables possédées par ce module).

V2 : le routeur ne porte plus d'adresse publique ni de mot de passe en clair. Il ne sera joint
que par l'adresse de son tunnel WireGuard (lot 4) ; ses identifiants API sont dans ``secrets``.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    SmallInteger,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, CreatedAt, JsonDict, Timestamps, UUIDPrimaryKey


class Router(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "routers"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "name"),
        ForeignKeyConstraint(
            ["organization_id", "connection_approved_by"],
            ["members.organization_id", "members.id"],
        ),
        ForeignKeyConstraint(
            ["organization_id", "api_credential_secret_id"],
            ["secrets.organization_id", "secrets.id"],
        ),
        CheckConstraint(
            "status IN ('pending_enrollment', 'enrolled', 'active', 'disabled', 'decommissioned')",
            name="status",
        ),
        CheckConstraint("health IN ('unknown', 'online', 'degraded', 'offline')", name="health"),
        # Garde-fou : aucun routeur actif sans validation explicite de la connexion.
        CheckConstraint(
            "status <> 'active' OR connection_approved_at IS NOT NULL", name="approved_if_active"
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    name: Mapped[str]
    status: Mapped[str] = mapped_column(
        default="pending_enrollment", server_default="pending_enrollment"
    )
    health: Mapped[str] = mapped_column(default="unknown", server_default="unknown")
    connection_approved_at: Mapped[datetime | None]
    connection_approved_by: Mapped[uuid.UUID | None]
    api_username: Mapped[str | None]
    api_credential_secret_id: Mapped[uuid.UUID | None]
    api_port: Mapped[int] = mapped_column(default=8729, server_default=text("8729"))
    tls_cert_sha256: Mapped[bytes | None]
    board_name: Mapped[str | None]
    serial_number: Mapped[str | None]
    architecture: Mapped[str | None]
    routeros_version: Mapped[str | None]
    storage_prefix: Mapped[str | None]
    last_seen_at: Mapped[datetime | None]


class Hotspot(UUIDPrimaryKey, Timestamps, Base):
    """Wi-Fi Zone = un serveur Hotspot RouterOS (/ip hotspot) sur un routeur."""

    __tablename__ = "hotspots"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("router_id", "ros_server_name"),
        ForeignKeyConstraint(
            ["organization_id", "router_id"], ["routers.organization_id", "routers.id"]
        ),
        CheckConstraint("status IN ('draft', 'active', 'suspended', 'archived')", name="status"),
    )

    organization_id: Mapped[uuid.UUID]
    router_id: Mapped[uuid.UUID]
    name: Mapped[str]
    ros_server_name: Mapped[str]
    ros_profile_name: Mapped[str]
    active_html_directory: Mapped[str | None]
    fallback_portal_url: Mapped[str | None]
    checkout_public_id: Mapped[str | None] = mapped_column(unique=True)
    status: Mapped[str] = mapped_column(default="draft", server_default="draft")


def _fk(columns: list[str], table: str, *, name: str | None = None) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["organization_id", *columns], [f"{table}.organization_id", f"{table}.id"], name=name
    )


OPERATION_STATUSES = (
    "pending_confirmation",
    "queued",
    "running",
    "verifying",
    "succeeded",
    "failed",
    "compensating",
    "rolled_back",
    "cancelled",
)


class RouterOperation(UUIDPrimaryKey, CreatedAt, Base):
    """Une action typée sur un routeur, exécutée par le worker (jamais une commande brute)."""

    __tablename__ = "router_operations"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "idempotency_key"),
        _fk(["router_id"], "routers"),
        _fk(["confirmation_id"], "action_confirmations", name="fk_router_operations_confirmation"),
        _fk(["requested_by_member_id"], "members", name="fk_router_operations_requested_by"),
        _fk(["parent_operation_id"], "router_operations", name="fk_router_operations_parent"),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in OPERATION_STATUSES) + ")", name="status"
        ),
        CheckConstraint(
            "requested_by_member_id IS NOT NULL OR requested_by_system IS NOT NULL",
            name="requested_by",
        ),
        Index("ix_router_operations_queue", "router_id", "status", "created_at"),
        # Un seul changement de configuration à la fois par routeur (les lectures restent
        # parallèles).
        Index(
            "uq_router_operations_one_mutation",
            "router_id",
            unique=True,
            postgresql_where=text(
                "mutating AND status IN ('running', 'verifying', 'compensating')"
            ),
        ),
    )

    organization_id: Mapped[uuid.UUID]
    router_id: Mapped[uuid.UUID]
    action: Mapped[str]
    action_version: Mapped[int] = mapped_column(SmallInteger, default=1, server_default=text("1"))
    mutating: Mapped[bool]
    params: Mapped[JsonDict]
    idempotency_key: Mapped[str]
    status: Mapped[str]
    confirmation_id: Mapped[uuid.UUID | None]
    requested_by_member_id: Mapped[uuid.UUID | None]
    requested_by_system: Mapped[str | None]
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(SmallInteger, default=5, server_default=text("5"))
    lease_owner: Mapped[str | None]
    lease_expires_at: Mapped[datetime | None]
    not_before: Mapped[datetime | None]
    result: Mapped[JsonDict | None]
    error_code: Mapped[str | None]
    error_detail: Mapped[str | None]
    parent_operation_id: Mapped[uuid.UUID | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class RouterOperationEvent(Base):
    """Journal d'exécution d'une opération (ajout seul)."""

    __tablename__ = "router_operation_events"
    __table_args__ = (
        _fk(["operation_id"], "router_operations", name="fk_router_operation_events_operation"),
        Index("ix_router_operation_events_op", "operation_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    organization_id: Mapped[uuid.UUID]
    operation_id: Mapped[uuid.UUID]
    kind: Mapped[str]
    data: Mapped[JsonDict] = mapped_column(default=dict, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
