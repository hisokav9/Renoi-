from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Identity, Index, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, JsonDict


class AuditLog(Base):
    """Qui a fait quoi. Ajout seul (déclencheur + droits du rôle applicatif)."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        CheckConstraint(
            "actor_type IN ('member', 'platform_staff', 'system', 'router', 'provider')",
            name="actor_type",
        ),
        CheckConstraint(
            "channel IN ('telegram', 'api', 'worker', 'webhook', 'cli')", name="channel"
        ),
        Index("ix_audit_logs_org_created", "organization_id", text("created_at DESC")),
        Index("ix_audit_logs_resource", "organization_id", "resource_type", "resource_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    organization_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("organizations.id"))
    actor_type: Mapped[str] = mapped_column(Text)
    actor_member_id: Mapped[uuid.UUID | None]
    actor_ref: Mapped[str | None] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    resource_type: Mapped[str] = mapped_column(Text)
    resource_id: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[JsonDict] = mapped_column(
        "metadata", default=dict, server_default=text("'{}'::jsonb")
    )
    request_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
