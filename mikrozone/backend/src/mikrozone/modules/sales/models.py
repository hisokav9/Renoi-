"""Ventes (table possédée par ce module). Une seule vente confirmée par ticket."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, CreatedAt, UUIDPrimaryKey


def _fk(columns: list[str], table: str, *, name: str | None = None) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["organization_id", *columns], [f"{table}.organization_id", f"{table}.id"], name=name
    )


class Sale(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "sales"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "idempotency_key"),
        _fk(["hotspot_id"], "hotspots"),
        _fk(["voucher_id"], "vouchers"),
        _fk(["offer_id"], "offers"),
        _fk(["seller_member_id"], "members", name="fk_sales_seller"),
        _fk(["reseller_id"], "resellers"),
        _fk(["declared_by"], "members", name="fk_sales_declared_by"),
        _fk(["ledger_transaction_id"], "ledger_transactions", name="fk_sales_ledger"),
        # payment_intent_id : clé étrangère ajoutée avec les paiements (lot 9).
        CheckConstraint("channel IN ('online', 'counter', 'reseller', 'import')", name="channel"),
        CheckConstraint("amount_minor >= 0", name="amount"),
        CheckConstraint("status IN ('confirmed', 'cancelled', 'refunded')", name="status"),
        CheckConstraint("channel <> 'online' OR payment_intent_id IS NOT NULL", name="online"),
        CheckConstraint("channel <> 'reseller' OR reseller_id IS NOT NULL", name="reseller"),
        CheckConstraint("channel <> 'counter' OR seller_member_id IS NOT NULL", name="counter"),
        CheckConstraint(
            "status = 'confirmed' OR (cancelled_at IS NOT NULL AND cancel_reason IS NOT NULL)",
            name="cancelled",
        ),
        Index(
            "uq_sales_voucher_confirmed",
            "voucher_id",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
        Index("ix_sales_org_sold", "organization_id", text("sold_at DESC")),
        Index(
            "ix_sales_reseller",
            "organization_id",
            "reseller_id",
            text("sold_at DESC"),
            postgresql_where=text("reseller_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID]
    hotspot_id: Mapped[uuid.UUID]
    voucher_id: Mapped[uuid.UUID]
    offer_id: Mapped[uuid.UUID]
    channel: Mapped[str]
    seller_member_id: Mapped[uuid.UUID | None]
    reseller_id: Mapped[uuid.UUID | None]
    payment_intent_id: Mapped[uuid.UUID | None]
    amount_minor: Mapped[int] = mapped_column(BigInteger)  # montant réellement encaissé
    currency: Mapped[str] = mapped_column(CHAR(3))
    status: Mapped[str] = mapped_column(default="confirmed", server_default="confirmed")
    sold_at: Mapped[datetime]
    declared_by: Mapped[uuid.UUID | None]
    ledger_transaction_id: Mapped[uuid.UUID | None]
    cancelled_at: Mapped[datetime | None]
    cancel_reason: Mapped[str | None]
    idempotency_key: Mapped[str]
