"""Routeurs et Wi-Fi Zones (tables possédées par ce module).

V2 : le routeur ne porte plus d'adresse publique ni de mot de passe en clair. Il ne sera joint
que par l'adresse de son tunnel WireGuard (lot 4) ; ses identifiants API sont dans ``secrets``.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, ForeignKeyConstraint, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, Timestamps, UUIDPrimaryKey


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
