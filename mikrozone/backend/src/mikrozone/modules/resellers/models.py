"""Revendeurs, zones attribuées, rechargements, versements, prix de gros et commissions
(tables possédées par ce module).

Le portefeuille n'est pas une table : c'est l'ensemble des comptes du revendeur dans le grand
livre (vue ``reseller_wallets``).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    PrimaryKeyConstraint,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import TSTZRANGE, ExcludeConstraint, Range
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, CreatedAt, Timestamps, UUIDPrimaryKey


def _fk(columns: list[str], table: str, *, name: str | None = None) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["organization_id", *columns], [f"{table}.organization_id", f"{table}.id"], name=name
    )


class Reseller(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "resellers"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "code"),
        UniqueConstraint("organization_id", "member_id"),
        _fk(["member_id"], "members"),
        _fk(["created_by"], "members"),
        CheckConstraint("status IN ('pending', 'active', 'suspended', 'closed')", name="status"),
        CheckConstraint(
            "commercial_model IN ('prepaid_wholesale', 'consignment')", name="commercial_model"
        ),
        CheckConstraint("credit_limit_minor >= 0", name="credit_limit"),
        CheckConstraint("max_lot_quantity > 0", name="max_lot"),
        CheckConstraint("daily_purchase_limit_minor > 0", name="daily_limit"),
        CheckConstraint("status <> 'suspended' OR suspended_at IS NOT NULL", name="suspended_at"),
        CheckConstraint("status <> 'closed' OR closed_at IS NOT NULL", name="closed_at"),
    )

    organization_id: Mapped[uuid.UUID]
    member_id: Mapped[uuid.UUID]
    code: Mapped[str]
    display_name: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    commercial_model: Mapped[str] = mapped_column(
        default="prepaid_wholesale", server_default="prepaid_wholesale"
    )
    credit_limit_minor: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))
    max_lot_quantity: Mapped[int] = mapped_column(default=200, server_default=text("200"))
    daily_purchase_limit_minor: Mapped[int | None] = mapped_column(BigInteger)
    status_reason: Mapped[str | None]
    suspended_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID]


class ResellerHotspot(Base):
    __tablename__ = "reseller_hotspots"
    __table_args__ = (
        PrimaryKeyConstraint("reseller_id", "hotspot_id"),
        _fk(["reseller_id"], "resellers"),
        _fk(["hotspot_id"], "hotspots"),
    )

    organization_id: Mapped[uuid.UUID]
    reseller_id: Mapped[uuid.UUID]
    hotspot_id: Mapped[uuid.UUID]


class TopupRequest(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "topup_requests"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "idempotency_key"),
        _fk(["reseller_id"], "resellers"),
        _fk(["requested_by"], "members"),
        _fk(["decided_by"], "members"),
        _fk(["approval_request_id"], "approval_requests", name="fk_topup_requests_approval"),
        _fk(["ledger_transaction_id"], "ledger_transactions", name="fk_topup_requests_ledger"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint(
            "method IN ('manual_cash', 'manual_transfer', 'mobile_money')", name="method"
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')", name="status"
        ),
        CheckConstraint(
            "status <> 'approved' OR ledger_transaction_id IS NOT NULL", name="approved_posted"
        ),
        CheckConstraint(
            "method = 'mobile_money' OR external_reference IS NOT NULL", name="reference"
        ),
        # Une même référence de paiement ne peut pas créditer deux fois.
        Index(
            "uq_topup_requests_reference",
            "organization_id",
            "method",
            "external_reference",
            unique=True,
            postgresql_where=text(
                "external_reference IS NOT NULL AND status IN ('pending', 'approved')"
            ),
        ),
    )

    organization_id: Mapped[uuid.UUID]
    reseller_id: Mapped[uuid.UUID]
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3))
    method: Mapped[str]
    external_reference: Mapped[str | None]
    proof_storage_key: Mapped[str | None]
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    requested_by: Mapped[uuid.UUID]
    decided_by: Mapped[uuid.UUID | None]
    decided_at: Mapped[datetime | None]
    rejection_reason: Mapped[str | None]
    approval_request_id: Mapped[uuid.UUID | None]
    payment_intent_id: Mapped[uuid.UUID | None]  # clé étrangère ajoutée avec les paiements
    ledger_transaction_id: Mapped[uuid.UUID | None]
    idempotency_key: Mapped[str]


class ResellerPayout(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "reseller_payouts"
    __table_args__ = (
        UniqueConstraint("organization_id", "idempotency_key"),
        _fk(["reseller_id"], "resellers"),
        _fk(["approved_by"], "members"),
        _fk(["ledger_transaction_id"], "ledger_transactions", name="fk_reseller_payouts_ledger"),
        CheckConstraint(
            "kind IN ('commission', 'wallet_withdrawal', 'consignment_settlement')", name="kind"
        ),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("status IN ('pending', 'approved', 'paid', 'rejected')", name="status"),
        CheckConstraint("status <> 'paid' OR ledger_transaction_id IS NOT NULL", name="paid"),
    )

    organization_id: Mapped[uuid.UUID]
    reseller_id: Mapped[uuid.UUID]
    kind: Mapped[str]
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    reference: Mapped[str | None]
    approved_by: Mapped[uuid.UUID | None]
    ledger_transaction_id: Mapped[uuid.UUID | None]
    idempotency_key: Mapped[str]


def _any(column: str) -> Any:
    """« Toutes » (NULL) comparé comme une valeur dans les contraintes d'exclusion."""
    return text(f"coalesce({column}, mz_any())")


class ResellerPrice(UUIDPrimaryKey, CreatedAt, Base):
    """Prix de gros (achat du lot) et de détail conseillé d'un forfait, pour un revendeur ou pour
    tous (``reseller_id`` NULL). Une seule grille applicable à un instant donné."""

    __tablename__ = "reseller_prices"
    __table_args__ = (
        _fk(["offer_id"], "offers"),
        _fk(["reseller_id"], "resellers"),
        _fk(["created_by"], "members"),
        CheckConstraint("wholesale_price_minor >= 0", name="wholesale"),
        CheckConstraint("retail_price_minor >= wholesale_price_minor", name="retail"),
        ExcludeConstraint(
            ("organization_id", "="),
            ("offer_id", "="),
            (_any("reseller_id"), "="),
            ("valid_during", "&&"),
            name="ex_reseller_prices_period",
            using="gist",
        ),
    )

    organization_id: Mapped[uuid.UUID]
    offer_id: Mapped[uuid.UUID]
    reseller_id: Mapped[uuid.UUID | None]
    wholesale_price_minor: Mapped[int] = mapped_column(BigInteger)
    retail_price_minor: Mapped[int] = mapped_column(BigInteger)
    valid_during: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    created_by: Mapped[uuid.UUID]


class CommissionRule(UUIDPrimaryKey, CreatedAt, Base):
    """Règle de commission. La plus spécifique s'applique (revendeur, forfait, zone) ; deux règles
    actives de même portée ne se chevauchent jamais dans le temps."""

    __tablename__ = "commission_rules"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        _fk(["hotspot_id"], "hotspots"),
        _fk(["offer_id"], "offers"),
        _fk(["reseller_id"], "resellers"),
        _fk(["created_by"], "members"),
        CheckConstraint("beneficiary_role IN ('reseller', 'seller')", name="beneficiary_role"),
        CheckConstraint("trigger_event IN ('sale_confirmed', 'activation')", name="trigger_event"),
        CheckConstraint(
            "rule_type IN ('fixed_per_voucher', 'percent_of_collected')", name="rule_type"
        ),
        CheckConstraint("rule_value >= 0", name="rule_value"),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
        CheckConstraint(
            "rule_type <> 'percent_of_collected' OR rule_value <= 10000", name="percent_max"
        ),
        ExcludeConstraint(
            ("organization_id", "="),
            (_any("hotspot_id"), "="),
            (_any("offer_id"), "="),
            (_any("reseller_id"), "="),
            ("beneficiary_role", "="),
            ("valid_during", "&&"),
            name="ex_commission_rules_scope",
            using="gist",
            where=text("status = 'active'"),
        ),
    )

    organization_id: Mapped[uuid.UUID]
    hotspot_id: Mapped[uuid.UUID | None]
    offer_id: Mapped[uuid.UUID | None]
    reseller_id: Mapped[uuid.UUID | None]
    beneficiary_role: Mapped[str] = mapped_column(default="reseller", server_default="reseller")
    trigger_event: Mapped[str]
    rule_type: Mapped[str]
    rule_value: Mapped[int] = mapped_column(BigInteger)  # XOF, ou points de base (1/100 %)
    valid_during: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    status: Mapped[str] = mapped_column(default="active", server_default="active")
    created_by: Mapped[uuid.UUID]


class CommissionAccrual(UUIDPrimaryKey, CreatedAt, Base):
    """Commission acquise sur un ticket (une seule par ticket et par type de bénéficiaire)."""

    __tablename__ = "commission_accruals"
    __table_args__ = (
        UniqueConstraint("voucher_id", "beneficiary_role"),
        _fk(["rule_id"], "commission_rules"),
        _fk(["voucher_id"], "vouchers"),
        _fk(["sale_id"], "sales"),
        _fk(["accrual_tx_id"], "ledger_transactions", name="fk_commission_accruals_accrual_tx"),
        _fk(["reversal_tx_id"], "ledger_transactions", name="fk_commission_accruals_reversal_tx"),
        CheckConstraint("beneficiary_role IN ('reseller', 'seller')", name="beneficiary_role"),
        CheckConstraint("amount_minor >= 0", name="amount"),
        CheckConstraint("status IN ('accrued', 'reversed', 'settled')", name="status"),
        CheckConstraint(
            "status <> 'reversed' OR (reversal_tx_id IS NOT NULL AND reversal_reason IS NOT NULL)",
            name="reversed",
        ),
    )

    organization_id: Mapped[uuid.UUID]
    rule_id: Mapped[uuid.UUID]
    voucher_id: Mapped[uuid.UUID]
    sale_id: Mapped[uuid.UUID | None]
    beneficiary_role: Mapped[str]
    beneficiary_id: Mapped[uuid.UUID]
    trigger_event: Mapped[str]
    base_amount_minor: Mapped[int] = mapped_column(BigInteger)
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(default="accrued", server_default="accrued")
    accrual_tx_id: Mapped[uuid.UUID]
    reversal_tx_id: Mapped[uuid.UUID | None]
    reversal_reason: Mapped[str | None]
    reversed_at: Mapped[datetime | None]
