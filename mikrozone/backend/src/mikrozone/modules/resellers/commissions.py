"""Commissions des revendeurs (docs/v2/02-architecture.md §9.3, décisions Q1 et Q3).

* **Déclencheur** : par règle, vente confirmée (par défaut, question Q1) ou activation ; jamais
  à la génération d'un ticket.
* **Règle applicable** : la plus spécifique, dans l'ordre (revendeur, forfait, zone) →
  (revendeur, forfait) → (revendeur, zone) → (revendeur) → (forfait, zone) → (forfait) →
  (zone) → générale. Deux règles actives de même portée ne se chevauchent jamais (base).
* **Montant** : fixe par ticket, ou ``floor(montant encaissé × points de base / 10 000)``.
* **Une seule fois** par ticket (contrainte unique) ; annulation de la vente → écriture inverse.
* **Règlement** (Q3) : ajoutée au solde du revendeur, utilisable pour acheter des tickets
  (``commission_settlement = "wallet"``), ou mise de côté (« payable ») pour un versement.

Écriture : débit ``commission_expense`` (charge de l'organisation), crédit ``reseller_wallet``
(ou ``commission_payable``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ForbiddenError, InsufficientFundsError
from mikrozone.infra.outbox import add_event
from mikrozone.modules.audit import service as audit
from mikrozone.modules.ledger import service as ledger
from mikrozone.modules.ledger.service import AccountKind, Posting, TxType, transfer
from mikrozone.modules.organizations.confirmations import (
    consume_confirmation,
    request_confirmation,
)
from mikrozone.modules.organizations.models import ActionConfirmation
from mikrozone.modules.organizations.org_settings import organization_settings
from mikrozone.modules.resellers.models import CommissionAccrual, CommissionRule, Reseller
from mikrozone.tenancy import ActorContext, Permission

SET_RULE_ACTION = "commission.rule_set"
CONFIRMATION_TTL = timedelta(minutes=5)


class Trigger(StrEnum):
    SALE_CONFIRMED = "sale_confirmed"
    ACTIVATION = "activation"


class RuleType(StrEnum):
    FIXED = "fixed_per_voucher"
    PERCENT = "percent_of_collected"


@dataclass(frozen=True, slots=True)
class RuleView:
    id: uuid.UUID
    reseller_id: uuid.UUID | None
    reseller_name: str | None
    offer_id: uuid.UUID | None
    hotspot_id: uuid.UUID | None
    trigger: str
    rule_type: str
    rule_value: int


def commission_amount(rule_type: str, rule_value: int, base_minor: int) -> int:
    if rule_type == RuleType.FIXED:
        return rule_value
    return base_minor * rule_value // 10_000  # arrondi à l'unité inférieure


def _rule_payload(
    *,
    reseller_id: uuid.UUID | None,
    offer_id: uuid.UUID | None,
    hotspot_id: uuid.UUID | None,
    rule_type: RuleType,
    rule_value: int,
    trigger: Trigger,
) -> dict[str, Any]:
    if rule_value < 0 or (rule_type is RuleType.PERCENT and rule_value > 10_000):
        raise ValueError("Valeur de commission invalide")
    return {
        "reseller_id": str(reseller_id) if reseller_id else None,
        "offer_id": str(offer_id) if offer_id else None,
        "hotspot_id": str(hotspot_id) if hotspot_id else None,
        "rule_type": rule_type.value,
        "rule_value": rule_value,
        "trigger": trigger.value,
    }


async def preview_rule(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    rule_type: RuleType,
    rule_value: int,
    reseller_id: uuid.UUID | None = None,
    offer_id: uuid.UUID | None = None,
    hotspot_id: uuid.UUID | None = None,
    trigger: Trigger = Trigger.SALE_CONFIRMED,
) -> ActionConfirmation:
    ctx.require(Permission.COMMISSIONS_MANAGE)
    payload = _rule_payload(
        reseller_id=reseller_id,
        offer_id=offer_id,
        hotspot_id=hotspot_id,
        rule_type=rule_type,
        rule_value=rule_value,
        trigger=trigger,
    )
    return await request_confirmation(session, ctx, SET_RULE_ACTION, payload, ttl=CONFIRMATION_TTL)


def _scope(column: Any, value: uuid.UUID | None) -> Any:
    return column.is_(None) if value is None else column == value


async def set_rule(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    confirmation_id: uuid.UUID,
    rule_type: RuleType,
    rule_value: int,
    reseller_id: uuid.UUID | None = None,
    offer_id: uuid.UUID | None = None,
    hotspot_id: uuid.UUID | None = None,
    trigger: Trigger = Trigger.SALE_CONFIRMED,
    now: datetime | None = None,
) -> CommissionRule:
    """Remplace la règle de même portée à partir de maintenant (l'ancienne est archivée)."""
    ctx.require(Permission.COMMISSIONS_MANAGE)
    if ctx.member_id is None:
        raise ForbiddenError("Règle créée par un membre uniquement")
    payload = _rule_payload(
        reseller_id=reseller_id,
        offer_id=offer_id,
        hotspot_id=hotspot_id,
        rule_type=rule_type,
        rule_value=rule_value,
        trigger=trigger,
    )
    await consume_confirmation(session, ctx, confirmation_id, SET_RULE_ACTION, payload)
    now = now or datetime.now(UTC)
    await ctx.bind(session).execute(
        update(CommissionRule)
        .where(
            CommissionRule.status == "active",
            CommissionRule.beneficiary_role == "reseller",
            _scope(CommissionRule.reseller_id, reseller_id),
            _scope(CommissionRule.offer_id, offer_id),
            _scope(CommissionRule.hotspot_id, hotspot_id),
            CommissionRule.valid_during.contains(now),
        )
        .values(
            status="archived",
            valid_during=func.tstzrange(func.lower(CommissionRule.valid_during), now, "[)"),
        )
    )
    rule = CommissionRule(
        organization_id=ctx.organization_id,
        reseller_id=reseller_id,
        offer_id=offer_id,
        hotspot_id=hotspot_id,
        beneficiary_role="reseller",
        trigger_event=trigger.value,
        rule_type=rule_type.value,
        rule_value=rule_value,
        valid_during=Range(now, None, bounds="[)"),
        created_by=ctx.member_id,
    )
    session.add(rule)
    await session.flush()
    audit.record(session, ctx, "commission.rule_set", "commission_rule", rule.id, **payload)
    return rule


async def list_rules(session: AsyncSession, ctx: ActorContext) -> list[RuleView]:
    ctx.require(Permission.COMMISSIONS_MANAGE)
    now = datetime.now(UTC)
    rows = (
        await ctx.bind(session).execute(
            select(CommissionRule, Reseller.display_name)
            .outerjoin(Reseller, Reseller.id == CommissionRule.reseller_id)
            .where(CommissionRule.status == "active", CommissionRule.valid_during.contains(now))
            .order_by(CommissionRule.reseller_id.is_not(None), Reseller.display_name)
        )
    ).all()
    return [
        RuleView(
            r.id,
            r.reseller_id,
            name,
            r.offer_id,
            r.hotspot_id,
            r.trigger_event,
            r.rule_type,
            r.rule_value,
        )
        for r, name in rows
    ]


async def applicable_rule(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    reseller_id: uuid.UUID,
    offer_id: uuid.UUID,
    hotspot_id: uuid.UUID,
    trigger: Trigger,
    at: datetime,
) -> CommissionRule | None:
    stmt = (
        select(CommissionRule)
        .where(
            CommissionRule.status == "active",
            CommissionRule.beneficiary_role == "reseller",
            CommissionRule.trigger_event == trigger.value,
            CommissionRule.valid_during.contains(at),
            CommissionRule.reseller_id.is_(None) | (CommissionRule.reseller_id == reseller_id),
            CommissionRule.offer_id.is_(None) | (CommissionRule.offer_id == offer_id),
            CommissionRule.hotspot_id.is_(None) | (CommissionRule.hotspot_id == hotspot_id),
        )
        # La plus spécifique d'abord : revendeur, puis forfait, puis zone.
        .order_by(
            CommissionRule.reseller_id.is_(None),
            CommissionRule.offer_id.is_(None),
            CommissionRule.hotspot_id.is_(None),
        )
        .limit(1)
    )
    return (await ctx.bind(session).execute(stmt)).scalar_one_or_none()


async def accrue(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    voucher_id: uuid.UUID,
    reseller_id: uuid.UUID,
    offer_id: uuid.UUID,
    hotspot_id: uuid.UUID,
    base_amount_minor: int,
    trigger: Trigger,
    sale_id: uuid.UUID | None = None,
    at: datetime | None = None,
) -> CommissionAccrual | None:
    """Crédite la commission d'un ticket si une règle s'applique (rejouable sans doublon).

    Appelée par les ventes (même transaction) ou à l'activation : l'appelant a vérifié ses
    droits."""
    existing = (
        await ctx.bind(session).execute(
            select(CommissionAccrual).where(
                CommissionAccrual.voucher_id == voucher_id,
                CommissionAccrual.beneficiary_role == "reseller",
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    at = at or datetime.now(UTC)
    rule = await applicable_rule(
        session,
        ctx,
        reseller_id=reseller_id,
        offer_id=offer_id,
        hotspot_id=hotspot_id,
        trigger=trigger,
        at=at,
    )
    if rule is None:
        return None
    amount = commission_amount(rule.rule_type, rule.rule_value, base_amount_minor)
    if amount <= 0:
        return None
    settings = await organization_settings(session, ctx)
    kind = (
        AccountKind.RESELLER_WALLET
        if settings.commission_settlement == "wallet"
        else AccountKind.COMMISSION_PAYABLE
    )
    expense = await ledger.account(session, ctx, AccountKind.COMMISSION_EXPENSE)
    beneficiary = await ledger.account(session, ctx, kind, owner=("reseller", reseller_id))
    posted = await ledger.post(
        session,
        ctx,
        Posting(
            type=TxType.COMMISSION_ACCRUAL,
            lines=transfer(expense.id, beneficiary.id, amount),
            idempotency_key=f"commission:{voucher_id}:reseller",
            reference=("voucher", voucher_id),
            memo="Commission",
        ),
    )
    accrual = CommissionAccrual(
        organization_id=ctx.organization_id,
        rule_id=rule.id,
        voucher_id=voucher_id,
        sale_id=sale_id,
        beneficiary_role="reseller",
        beneficiary_id=reseller_id,
        trigger_event=trigger.value,
        base_amount_minor=base_amount_minor,
        amount_minor=amount,
        accrual_tx_id=posted.transaction.id,
    )
    session.add(accrual)
    await session.flush()
    audit.record(
        session,
        ctx,
        "commission.accrue",
        "voucher",
        voucher_id,
        reseller_id=str(reseller_id),
        amount_minor=amount,
    )
    add_event(
        session,
        ctx.organization_id,
        "commission.accrued",
        ("reseller", reseller_id),
        {"amount_minor": amount, "voucher_id": str(voucher_id)},
    )
    return accrual


async def reverse_for_voucher(
    session: AsyncSession, ctx: ActorContext, voucher_id: uuid.UUID, *, reason: str
) -> CommissionAccrual | None:
    """Reprend la commission d'un ticket (vente annulée). Sans commission : rien à faire."""
    accrual = (
        await ctx.bind(session).execute(
            select(CommissionAccrual)
            .where(
                CommissionAccrual.voucher_id == voucher_id,
                CommissionAccrual.beneficiary_role == "reseller",
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if accrual is None or accrual.status == "reversed":
        return accrual
    try:
        reversal = await ledger.reverse(
            session,
            ctx,
            accrual.accrual_tx_id,
            reason=reason,
            idempotency_key=f"commission:{voucher_id}:reseller:reversal",
        )
    except InsufficientFundsError as exc:
        raise InsufficientFundsError(
            "Le revendeur a déjà dépensé cette commission : rechargez son solde avant d'annuler",
            extra={"commission_minor": accrual.amount_minor},
        ) from exc
    accrual.status = "reversed"
    accrual.reversal_tx_id = reversal.transaction.id
    accrual.reversal_reason = reason
    accrual.reversed_at = datetime.now(UTC)
    audit.record(
        session,
        ctx,
        "commission.reverse",
        "voucher",
        voucher_id,
        amount_minor=accrual.amount_minor,
    )
    return accrual
