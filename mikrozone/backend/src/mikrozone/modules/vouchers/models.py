"""Lots, tickets, attributions, journal et impressions (tables possédées par ce module).

Un ticket généré **n'est pas une vente** : les ventes sont dans ``sales``. Le code n'est jamais
stocké en clair : empreinte HMAC (recherche, unicité par routeur) + chiffré AES-GCM lié à la
ligne (affichage, impression).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    ForeignKeyConstraint,
    Identity,
    Index,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, CreatedAt, JsonDict, Timestamps, UUIDPrimaryKey


def _fk(columns: list[str], table: str, *, name: str | None = None) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["organization_id", *columns], [f"{table}.organization_id", f"{table}.id"], name=name
    )


class VoucherBatch(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "voucher_batches"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "idempotency_key"),
        _fk(["hotspot_id"], "hotspots"),
        _fk(["offer_id"], "offers"),
        _fk(["reseller_id"], "resellers"),
        _fk(["created_by"], "members"),
        _fk(["reserve_tx_id"], "ledger_transactions", name="fk_voucher_batches_reserve_tx"),
        _fk(["capture_tx_id"], "ledger_transactions", name="fk_voucher_batches_capture_tx"),
        _fk(["release_tx_id"], "ledger_transactions", name="fk_voucher_batches_release_tx"),
        CheckConstraint(
            "purpose IN ('stock', 'reseller_lot', 'online_sale', 'import')", name="purpose"
        ),
        CheckConstraint("quantity BETWEEN 1 AND 5000", name="quantity"),
        CheckConstraint("unit_price_minor >= 0", name="unit_price"),
        CheckConstraint(
            "status IN ('draft', 'reserved', 'generating', 'assigned', 'partially_used', "
            "'completed', 'cancelled', 'failed')",
            name="status",
        ),
        CheckConstraint(
            "router_sync_status IN ('pending', 'partial', 'synced', 'failed', 'not_required')",
            name="router_sync_status",
        ),
        CheckConstraint("total_amount_minor = quantity * unit_price_minor", name="total"),
        CheckConstraint("(purpose = 'reseller_lot') = (reseller_id IS NOT NULL)", name="reseller"),
        # Capture et libération s'excluent.
        CheckConstraint("capture_tx_id IS NULL OR release_tx_id IS NULL", name="settlement"),
        Index(
            "ix_voucher_batches_reseller",
            "organization_id",
            "reseller_id",
            text("created_at DESC"),
        ),
        Index("ix_voucher_batches_status", "organization_id", "status"),
    )

    organization_id: Mapped[uuid.UUID]
    hotspot_id: Mapped[uuid.UUID]
    offer_id: Mapped[uuid.UUID]
    reseller_id: Mapped[uuid.UUID | None]
    purpose: Mapped[str]
    quantity: Mapped[int]
    unit_price_minor: Mapped[int] = mapped_column(BigInteger)
    total_amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3))
    status: Mapped[str] = mapped_column(default="draft", server_default="draft")
    code_policy: Mapped[JsonDict]
    router_sync_status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    reserve_tx_id: Mapped[uuid.UUID | None]
    capture_tx_id: Mapped[uuid.UUID | None]
    release_tx_id: Mapped[uuid.UUID | None]
    failure_reason: Mapped[str | None]
    idempotency_key: Mapped[str]
    created_by: Mapped[uuid.UUID]


class Voucher(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "vouchers"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        # Les noms d'utilisateur RouterOS sont uniques par routeur.
        UniqueConstraint("router_id", "code_hmac"),
        _fk(["hotspot_id"], "hotspots"),
        _fk(["router_id"], "routers"),
        _fk(["batch_id"], "voucher_batches"),
        _fk(["offer_id"], "offers"),
        _fk(["reseller_id"], "resellers"),
        CheckConstraint(
            "status IN ('created', 'assigned', 'sold', 'activated', 'expired', 'revoked')",
            name="status",
        ),
        CheckConstraint("price_minor >= 0", name="price"),
        CheckConstraint(
            "router_sync_status IN ('pending', 'synced', 'failed', 'removed')",
            name="router_sync_status",
        ),
        CheckConstraint(
            "status <> 'revoked' OR (revoked_at IS NOT NULL AND revoke_reason IS NOT NULL)",
            name="revoked",
        ),
        CheckConstraint("status <> 'sold' OR sold_at IS NOT NULL", name="sold"),
        CheckConstraint("status <> 'activated' OR activated_at IS NOT NULL", name="activated"),
        Index("ix_vouchers_batch", "batch_id"),
        Index("ix_vouchers_org_status", "organization_id", "status", "created_at"),
        Index(
            "ix_vouchers_reseller_status",
            "organization_id",
            "reseller_id",
            "status",
            postgresql_where=text("reseller_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID]
    hotspot_id: Mapped[uuid.UUID]
    router_id: Mapped[uuid.UUID]
    batch_id: Mapped[uuid.UUID]
    offer_id: Mapped[uuid.UUID]
    code_hmac: Mapped[bytes]
    code_ciphertext: Mapped[bytes]
    code_hint: Mapped[str]
    status: Mapped[str] = mapped_column(default="created", server_default="created")
    reseller_id: Mapped[uuid.UUID | None]
    price_minor: Mapped[int] = mapped_column(BigInteger)  # prix public figé à la création
    router_sync_status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    assigned_at: Mapped[datetime | None]
    sold_at: Mapped[datetime | None]
    activated_at: Mapped[datetime | None]
    expires_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]
    revoke_reason: Mapped[str | None]
    version: Mapped[int] = mapped_column(default=0, server_default=text("0"))


class VoucherAssignment(UUIDPrimaryKey, Base):
    __tablename__ = "voucher_assignments"
    __table_args__ = (
        _fk(["voucher_id"], "vouchers"),
        _fk(["reseller_id"], "resellers"),
        _fk(["batch_id"], "voucher_batches"),
        _fk(["assigned_by"], "members"),
        Index(
            "uq_voucher_assignments_current",
            "voucher_id",
            unique=True,
            postgresql_where=text("unassigned_at IS NULL"),
        ),
        Index(
            "ix_voucher_assignments_reseller",
            "organization_id",
            "reseller_id",
            text("assigned_at DESC"),
        ),
    )

    organization_id: Mapped[uuid.UUID]
    voucher_id: Mapped[uuid.UUID]
    reseller_id: Mapped[uuid.UUID]
    batch_id: Mapped[uuid.UUID]
    assigned_by: Mapped[uuid.UUID]
    assigned_at: Mapped[datetime] = mapped_column(server_default=func.now())
    unassigned_at: Mapped[datetime | None]
    reason: Mapped[str | None]


class VoucherEvent(Base):
    """Journal des changements d'état d'un ticket (ajout seul)."""

    __tablename__ = "voucher_events"
    __table_args__ = (
        _fk(["voucher_id"], "vouchers"),
        CheckConstraint(
            "actor_type IN ('member', 'system', 'router', 'provider')", name="actor_type"
        ),
        Index("ix_voucher_events_voucher", "voucher_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    organization_id: Mapped[uuid.UUID]
    voucher_id: Mapped[uuid.UUID]
    from_status: Mapped[str | None]
    to_status: Mapped[str]
    actor_type: Mapped[str]
    actor_member_id: Mapped[uuid.UUID | None]
    reference_type: Mapped[str | None]
    reference_id: Mapped[uuid.UUID | None]
    data: Mapped[JsonDict] = mapped_column(default=dict, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class VoucherPrintJob(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "voucher_print_jobs"
    __table_args__ = (
        _fk(["batch_id"], "voucher_batches"),
        _fk(["requested_by"], "members"),
        CheckConstraint("format IN ('pdf_a4', 'pdf_thermal_58', 'pdf_thermal_80')", name="format"),
        CheckConstraint(
            "status IN ('queued', 'rendering', 'ready', 'failed', 'expired')", name="status"
        ),
    )

    organization_id: Mapped[uuid.UUID]
    batch_id: Mapped[uuid.UUID]
    requested_by: Mapped[uuid.UUID]
    format: Mapped[str]
    template: Mapped[str]
    status: Mapped[str] = mapped_column(default="queued", server_default="queued")
    storage_key: Mapped[str | None]
    expires_at: Mapped[datetime | None]
