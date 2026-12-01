"""Grand livre : comptes, soldes matérialisés, transactions et écritures (ajout seul)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, CreatedAt, UUIDPrimaryKey

ACCOUNT_KINDS = (
    "reseller_wallet",
    "reseller_reserved",
    "reseller_receivable",
    "commission_payable",
    "sales_revenue",
    "commission_expense",
    "cash_clearing",
    "provider_clearing",
    "adjustments",
)
TRANSACTION_TYPES = (
    "topup",
    "reserve",
    "capture",
    "release",
    "commission_accrual",
    "commission_reversal",
    "refund",
    "adjustment",
    "sale",
    "settlement",
    "payout",
    "reversal",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class LedgerAccount(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "ledger_accounts"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint(
            "organization_id",
            "kind",
            "owner_type",
            "owner_id",
            "currency",
            postgresql_nulls_not_distinct=True,
            name="uq_ledger_accounts_owner_kind",
        ),
        CheckConstraint(_in("kind", ACCOUNT_KINDS), name="kind"),
        CheckConstraint("owner_type IN ('reseller', 'member', 'provider_account')", name="owner"),
        CheckConstraint("normal_side IN ('debit', 'credit')", name="normal_side"),
        CheckConstraint("status IN ('open', 'frozen', 'closed')", name="status"),
        CheckConstraint("(owner_type IS NULL) = (owner_id IS NULL)", name="owner_pair"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    kind: Mapped[str]
    owner_type: Mapped[str | None]
    owner_id: Mapped[uuid.UUID | None]
    currency: Mapped[str] = mapped_column(CHAR(3))
    normal_side: Mapped[str]
    status: Mapped[str] = mapped_column(default="open", server_default="open")


class LedgerAccountBalance(Base):
    """Solde tenu par un déclencheur à chaque écriture. L'application ne peut modifier que
    le plancher (ligne de crédit) : ni insertion, ni modification du solde."""

    __tablename__ = "ledger_account_balances"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "account_id"],
            ["ledger_accounts.organization_id", "ledger_accounts.id"],
            name="fk_ledger_account_balances_account",
        ),
        CheckConstraint("floor_minor IS NULL OR balance_minor >= floor_minor", name="floor"),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID]
    balance_minor: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    floor_minor: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())


class LedgerTransaction(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "ledger_transactions"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "idempotency_key"),
        ForeignKeyConstraint(
            ["organization_id", "reverses_transaction_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_ledger_transactions_reverses",
        ),
        ForeignKeyConstraint(
            ["organization_id", "actor_member_id"], ["members.organization_id", "members.id"]
        ),
        ForeignKeyConstraint(
            ["organization_id", "approval_request_id"],
            ["approval_requests.organization_id", "approval_requests.id"],
            name="fk_ledger_transactions_approval",
        ),
        CheckConstraint(_in("type", TRANSACTION_TYPES), name="type"),
        CheckConstraint("type <> 'adjustment' OR memo IS NOT NULL", name="adjustment_memo"),
        CheckConstraint(
            "(type = 'reversal') = (reverses_transaction_id IS NOT NULL)", name="reversal"
        ),
        Index(
            "ix_ledger_transactions_reference", "organization_id", "reference_type", "reference_id"
        ),
        # Une écriture ne s'annule qu'une fois ; une validation ne sert qu'une fois.
        Index(
            "uq_ledger_transactions_single_reversal",
            "reverses_transaction_id",
            unique=True,
            postgresql_where=text("reverses_transaction_id IS NOT NULL"),
        ),
        Index(
            "uq_ledger_transactions_approval",
            "approval_request_id",
            unique=True,
            postgresql_where=text("approval_request_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    idempotency_key: Mapped[str]
    type: Mapped[str]
    reference_type: Mapped[str | None]
    reference_id: Mapped[uuid.UUID | None]
    reverses_transaction_id: Mapped[uuid.UUID | None]
    memo: Mapped[str | None]
    actor_member_id: Mapped[uuid.UUID | None]
    approval_request_id: Mapped[uuid.UUID | None]


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "transaction_id"],
            ["ledger_transactions.organization_id", "ledger_transactions.id"],
            name="fk_ledger_entries_transaction",
        ),
        ForeignKeyConstraint(
            ["organization_id", "account_id"],
            ["ledger_accounts.organization_id", "ledger_accounts.id"],
        ),
        CheckConstraint("direction IN ('debit', 'credit')", name="direction"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        Index("ix_ledger_entries_account", "account_id", "id"),
        Index("ix_ledger_entries_transaction", "transaction_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    organization_id: Mapped[uuid.UUID]
    transaction_id: Mapped[uuid.UUID]
    account_id: Mapped[uuid.UUID]
    direction: Mapped[str]
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
