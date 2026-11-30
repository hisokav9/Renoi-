"""Grand livre en double entrée (spécification V2.1 §1.4, DT-03).

Règles appliquées ici et garanties en base :

* une transaction a au moins deux écritures, équilibrées, dans une seule devise ;
* rien n'est jamais modifié ni supprimé : une correction est une écriture inverse (``reverse``),
  une seule fois par transaction ;
* chaque transaction porte une clé d'idempotence : la rejouer renvoie la transaction d'origine ;
* les soldes concernés sont verrouillés dans l'ordre des identifiants de compte (pas
  d'interblocage), puis vérifiés contre leur plancher : aucun solde ne passe sous zéro, sauf
  ligne de crédit explicite (plancher négatif). La base refuse de toute façon un découvert.

Ce module ne vérifie pas de permission métier : il est appelé par les services (revendeurs,
ventes, paiements) qui le font.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ConflictError, InsufficientFundsError, NotFoundError
from mikrozone.modules.ledger.models import (
    LedgerAccount,
    LedgerAccountBalance,
    LedgerEntry,
    LedgerTransaction,
)
from mikrozone.tenancy import ActorContext

Direction = Literal["debit", "credit"]


class AccountKind(StrEnum):
    RESELLER_WALLET = "reseller_wallet"
    RESELLER_RESERVED = "reseller_reserved"
    RESELLER_RECEIVABLE = "reseller_receivable"
    COMMISSION_PAYABLE = "commission_payable"
    SALES_REVENUE = "sales_revenue"
    COMMISSION_EXPENSE = "commission_expense"
    CASH_CLEARING = "cash_clearing"
    PROVIDER_CLEARING = "provider_clearing"
    ADJUSTMENTS = "adjustments"


class TxType(StrEnum):
    TOPUP = "topup"
    RESERVE = "reserve"
    CAPTURE = "capture"
    RELEASE = "release"
    COMMISSION_ACCRUAL = "commission_accrual"
    COMMISSION_REVERSAL = "commission_reversal"
    REFUND = "refund"
    ADJUSTMENT = "adjustment"
    SALE = "sale"
    SETTLEMENT = "settlement"
    PAYOUT = "payout"
    REVERSAL = "reversal"


NORMAL_SIDE: dict[AccountKind, Direction] = {
    AccountKind.RESELLER_WALLET: "credit",  # ce que l'organisation doit au revendeur
    AccountKind.RESELLER_RESERVED: "credit",
    AccountKind.RESELLER_RECEIVABLE: "debit",
    AccountKind.COMMISSION_PAYABLE: "credit",
    AccountKind.SALES_REVENUE: "credit",
    AccountKind.COMMISSION_EXPENSE: "debit",
    AccountKind.CASH_CLEARING: "debit",
    AccountKind.PROVIDER_CLEARING: "debit",
    AccountKind.ADJUSTMENTS: "debit",
}


@dataclass(frozen=True, slots=True)
class Line:
    account_id: uuid.UUID
    direction: Direction
    amount_minor: int


def transfer(source: uuid.UUID, target: uuid.UUID, amount_minor: int) -> tuple[Line, Line]:
    """Déplace de la valeur d'un compte vers un autre (débit de la source, crédit de la cible).

    Pour un compte de sens « crédit » (portefeuille), un débit diminue le solde ; pour un compte
    de sens « débit » (encaissements), il l'augmente.
    """
    return (Line(source, "debit", amount_minor), Line(target, "credit", amount_minor))


@dataclass(frozen=True, slots=True)
class Posting:
    type: TxType
    lines: Sequence[Line]
    idempotency_key: str
    reference: tuple[str, uuid.UUID] | None = None
    memo: str | None = None
    approval_request_id: uuid.UUID | None = None
    reverses_transaction_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class PostResult:
    transaction: LedgerTransaction
    replayed: bool


@dataclass(frozen=True, slots=True)
class Balance:
    account_id: uuid.UUID
    balance_minor: int
    floor_minor: int | None

    @property
    def available_minor(self) -> int | None:
        """Montant encore utilisable avant le plancher (None : compte sans plancher)."""
        return None if self.floor_minor is None else self.balance_minor - self.floor_minor


@dataclass(frozen=True, slots=True)
class StatementLine:
    entry_id: int
    created_at: datetime
    type: str
    memo: str | None
    reference_type: str | None
    reference_id: uuid.UUID | None
    amount_minor: int  # signé : positif = le solde augmente
    balance_after_minor: int


def _validate(lines: Sequence[Line]) -> None:
    if len(lines) < 2:
        raise ValueError("Une transaction comporte au moins deux écritures")
    for line in lines:
        if not isinstance(line.amount_minor, int) or line.amount_minor <= 0:
            raise ValueError("Montants entiers strictement positifs uniquement")
    debit = sum(line.amount_minor for line in lines if line.direction == "debit")
    credit = sum(line.amount_minor for line in lines if line.direction == "credit")
    if debit != credit:
        raise ValueError(f"Transaction déséquilibrée : débit {debit}, crédit {credit}")


def _signed(line_direction: str, normal_side: str, amount: int) -> int:
    return amount if line_direction == normal_side else -amount


async def account(
    session: AsyncSession,
    ctx: ActorContext,
    kind: AccountKind,
    *,
    owner: tuple[str, uuid.UUID] | None = None,
    currency: str = "XOF",
) -> LedgerAccount:
    """Renvoie le compte, en le créant au besoin (idempotent). Son solde est créé par la base."""
    owner_type, owner_id = owner if owner else (None, None)
    await ctx.bind(session).execute(
        insert(LedgerAccount)
        .values(
            organization_id=ctx.organization_id,
            kind=kind.value,
            owner_type=owner_type,
            owner_id=owner_id,
            currency=currency,
            normal_side=NORMAL_SIDE[kind],
        )
        .on_conflict_do_nothing()
    )
    found = (
        await session.execute(
            select(LedgerAccount).where(
                LedgerAccount.kind == kind.value,
                LedgerAccount.owner_type.is_not_distinct_from(owner_type),
                LedgerAccount.owner_id.is_not_distinct_from(owner_id),
                LedgerAccount.currency == currency,
            )
        )
    ).scalar_one()
    return found


async def balances(
    session: AsyncSession, ctx: ActorContext, account_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, Balance]:
    rows = (
        await ctx.bind(session).execute(
            select(LedgerAccountBalance)
            .where(LedgerAccountBalance.account_id.in_(list(account_ids)))
            .execution_options(populate_existing=True)
        )
    ).scalars()
    return {r.account_id: Balance(r.account_id, r.balance_minor, r.floor_minor) for r in rows}


async def post(session: AsyncSession, ctx: ActorContext, posting: Posting) -> PostResult:
    _validate(posting.lines)
    ids = sorted({line.account_id for line in posting.lines})
    # 1. Verrous dans un ordre fixe : deux transactions concurrentes ne s'interbloquent pas.
    locked = {
        b.account_id: b
        for b in (
            await ctx.bind(session).execute(
                select(LedgerAccountBalance)
                .where(LedgerAccountBalance.account_id.in_(ids))
                .order_by(LedgerAccountBalance.account_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    if len(locked) != len(ids):  # compte inexistant ou d'une autre organisation (RLS)
        raise NotFoundError("Compte du grand livre introuvable")
    accounts = {
        a.id: a
        for a in (
            await session.execute(select(LedgerAccount).where(LedgerAccount.id.in_(ids)))
        ).scalars()
    }
    if len({a.currency for a in accounts.values()}) != 1:
        raise ValueError("Une transaction n'utilise qu'une seule devise")
    closed = [a.id for a in accounts.values() if a.status != "open"]
    if closed:
        raise ConflictError("Compte gelé ou fermé", extra={"account_id": str(closed[0])})

    # 2. Idempotence, vérifiée sous verrou : une transaction concurrente de même clé est
    #    forcément déjà validée ici.
    existing = (
        await session.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.idempotency_key == posting.idempotency_key
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        reference = (existing.reference_type, existing.reference_id)
        expected = posting.reference or (None, None)
        if existing.type != posting.type.value or reference != expected:
            raise ConflictError("Clé d'idempotence déjà utilisée pour une autre opération")
        return PostResult(existing, replayed=True)

    # 3. Planchers : message clair avant que la base ne refuse.
    deltas: dict[uuid.UUID, int] = {}
    for line in posting.lines:
        normal = accounts[line.account_id].normal_side
        deltas[line.account_id] = deltas.get(line.account_id, 0) + _signed(
            line.direction, normal, line.amount_minor
        )
    for account_id, delta in deltas.items():
        balance = locked[account_id]
        if balance.floor_minor is not None and balance.balance_minor + delta < balance.floor_minor:
            raise InsufficientFundsError(
                extra={
                    "account_id": str(account_id),
                    "available_minor": balance.balance_minor - balance.floor_minor,
                    "requested_minor": -delta,
                }
            )

    transaction = LedgerTransaction(
        organization_id=ctx.organization_id,
        idempotency_key=posting.idempotency_key,
        type=posting.type.value,
        reference_type=posting.reference[0] if posting.reference else None,
        reference_id=posting.reference[1] if posting.reference else None,
        memo=posting.memo,
        actor_member_id=ctx.member_id,
        approval_request_id=posting.approval_request_id,
        reverses_transaction_id=posting.reverses_transaction_id,
    )
    try:
        async with session.begin_nested():
            session.add(transaction)
            await session.flush()
            session.add_all(
                LedgerEntry(
                    organization_id=ctx.organization_id,
                    transaction_id=transaction.id,
                    account_id=line.account_id,
                    direction=line.direction,
                    amount_minor=line.amount_minor,
                )
                for line in sorted(posting.lines, key=lambda line: line.account_id)
            )
    except IntegrityError as exc:
        message = str(exc.orig)
        if "uq_ledger_transactions_approval" in message:
            raise ConflictError("Cette validation a déjà servi") from exc
        if "uq_ledger_transactions_single_reversal" in message:
            raise ConflictError("Opération déjà annulée") from exc
        if "ck_ledger_account_balances_floor" in message:
            raise InsufficientFundsError() from exc
        raise
    return PostResult(transaction, replayed=False)


async def reverse(
    session: AsyncSession,
    ctx: ActorContext,
    transaction_id: uuid.UUID,
    *,
    reason: str,
    idempotency_key: str,
) -> PostResult:
    """Annule une transaction par l'écriture exactement inverse (une seule fois)."""
    original = (
        await ctx.bind(session).execute(
            select(LedgerTransaction).where(LedgerTransaction.id == transaction_id)
        )
    ).scalar_one_or_none()
    if original is None:
        raise NotFoundError("Transaction introuvable")
    if original.type == TxType.REVERSAL:
        raise ConflictError("Une annulation ne s'annule pas : passer une nouvelle écriture")
    # Avant tout contrôle de solde : une opération déjà annulée l'est une fois pour toutes.
    previous = (
        await session.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.reverses_transaction_id == original.id
            )
        )
    ).scalar_one_or_none()
    if previous is not None:
        if previous.idempotency_key == idempotency_key:
            return PostResult(previous, replayed=True)
        raise ConflictError("Opération déjà annulée")
    entries = (
        await session.execute(
            select(LedgerEntry).where(LedgerEntry.transaction_id == transaction_id)
        )
    ).scalars()
    inverse = [
        Line(e.account_id, "credit" if e.direction == "debit" else "debit", e.amount_minor)
        for e in entries
    ]
    return await post(
        session,
        ctx,
        Posting(
            type=TxType.REVERSAL,
            lines=inverse,
            idempotency_key=idempotency_key,
            reference=(original.reference_type, original.reference_id)
            if original.reference_type and original.reference_id
            else None,
            memo=reason,
            reverses_transaction_id=original.id,
        ),
    )


async def set_floor(
    session: AsyncSession, ctx: ActorContext, account_id: uuid.UUID, floor_minor: int | None
) -> None:
    """Change le plancher (ligne de crédit). Refusé si le solde actuel est déjà en dessous."""
    try:
        async with ctx.bind(session).begin_nested():
            result = await session.execute(
                update(LedgerAccountBalance)
                .where(LedgerAccountBalance.account_id == account_id)
                .values(floor_minor=floor_minor)
            )
    except IntegrityError as exc:
        raise ConflictError("Le solde actuel est inférieur au nouveau plancher") from exc
    if result.rowcount != 1:  # type: ignore[attr-defined]
        raise NotFoundError("Compte du grand livre introuvable")


async def set_status(
    session: AsyncSession,
    ctx: ActorContext,
    account_ids: Iterable[uuid.UUID],
    status: Literal["open", "frozen", "closed"],
) -> None:
    await ctx.bind(session).execute(
        update(LedgerAccount).where(LedgerAccount.id.in_(list(account_ids))).values(status=status)
    )


async def statement(
    session: AsyncSession, ctx: ActorContext, account_id: uuid.UUID, *, limit: int = 20
) -> list[StatementLine]:
    """Dernières écritures d'un compte, avec le solde après chacune (recalculé)."""
    rows = await ctx.bind(session).execute(
        text(
            """
            SELECT * FROM (
              SELECT e.id, e.created_at, t.type, t.memo, t.reference_type, t.reference_id,
                     CASE WHEN e.direction = a.normal_side THEN e.amount_minor
                          ELSE -e.amount_minor END AS amount,
                     sum(CASE WHEN e.direction = a.normal_side THEN e.amount_minor
                              ELSE -e.amount_minor END) OVER (ORDER BY e.id) AS balance_after
                FROM ledger_entries e
                JOIN ledger_accounts a ON a.id = e.account_id
                JOIN ledger_transactions t ON t.id = e.transaction_id
               WHERE e.account_id = :account
            ) s ORDER BY id DESC LIMIT :limit
            """
        ),
        {"account": account_id, "limit": limit},
    )
    return [
        StatementLine(
            entry_id=r.id,
            created_at=r.created_at,
            type=r.type,
            memo=r.memo,
            reference_type=r.reference_type,
            reference_id=r.reference_id,
            amount_minor=r.amount,
            balance_after_minor=r.balance_after,
        )
        for r in rows
    ]


async def drift_count(session: AsyncSession) -> int:
    """Comptes dont le solde tenu diffère du recalcul (doit toujours valoir 0)."""
    return int(
        (
            await session.execute(select(func.count()).select_from(text("ledger_balance_drift")))
        ).scalar_one()
    )


async def lock_accounts(
    session: AsyncSession, ctx: ActorContext, account_ids: Iterable[uuid.UUID]
) -> None:
    """Verrouille des soldes (ordre fixe) avant une vérification suivie d'une écriture."""
    await ctx.bind(session).execute(
        select(LedgerAccountBalance.account_id)
        .where(LedgerAccountBalance.account_id.in_(sorted(account_ids)))
        .order_by(LedgerAccountBalance.account_id)
        .with_for_update()
    )


async def transactions_for(
    session: AsyncSession, ctx: ActorContext, reference: tuple[str, uuid.UUID]
) -> list[LedgerTransaction]:
    rows = await ctx.bind(session).execute(
        select(LedgerTransaction)
        .where(
            LedgerTransaction.reference_type == reference[0],
            LedgerTransaction.reference_id == reference[1],
        )
        .order_by(LedgerTransaction.created_at)
    )
    return list(rows.scalars())


async def amount_on(
    session: AsyncSession, ctx: ActorContext, transaction_id: uuid.UUID, account_id: uuid.UUID
) -> int:
    """Variation (signée, sens normal du compte) d'un compte dans une transaction."""
    value = (
        await ctx.bind(session).execute(
            select(
                func.coalesce(
                    func.sum(
                        text(
                            "CASE WHEN ledger_entries.direction = ledger_accounts.normal_side "
                            "THEN ledger_entries.amount_minor ELSE -ledger_entries.amount_minor END"
                        )
                    ),
                    0,
                )
            )
            .select_from(LedgerEntry)
            .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
            .where(
                LedgerEntry.transaction_id == transaction_id, LedgerEntry.account_id == account_id
            )
        )
    ).scalar_one()
    return int(value)


async def net_movement(
    session: AsyncSession,
    ctx: ActorContext,
    account_id: uuid.UUID,
    *,
    types: Iterable[TxType],
    since: datetime,
) -> int:
    """Somme signée des mouvements d'un compte, pour certains types, depuis une date."""
    value = (
        await ctx.bind(session).execute(
            select(
                func.coalesce(
                    func.sum(
                        text(
                            "CASE WHEN ledger_entries.direction = ledger_accounts.normal_side "
                            "THEN ledger_entries.amount_minor ELSE -ledger_entries.amount_minor END"
                        )
                    ),
                    0,
                )
            )
            .select_from(LedgerEntry)
            .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
            .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
            .where(
                LedgerEntry.account_id == account_id,
                LedgerTransaction.type.in_([t.value for t in types]),
                LedgerEntry.created_at >= since,
            )
        )
    ).scalar_one()
    return int(value)
