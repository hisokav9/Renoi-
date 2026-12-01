"""Revendeurs : cycle de vie, portefeuille, prêt, rechargements, réservations (lot 1).

Décisions du client appliquées (docs/v2/06-decisions.md) :

* **prêt autorisé** : ligne de crédit par revendeur (plafond 0 par défaut). Le portefeuille peut
  descendre jusqu'à ``-plafond`` ; un rechargement rembourse la dette ;
* **commissions ajoutées au solde** (paramètre de l'organisation, utilisé au lot 2) ;
* **double validation au-delà de 50 000 FCFA** si une seconde personne habilitée existe ;
  sinon l'opération reste confirmée, motivée et tracée.

Toute opération sensible exige une confirmation (récapitulatif → « Confirmer ») : la fonction
``preview`` la crée, l'opération la consomme avec exactement le même contenu.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from sqlalchemy import Integer, cast, delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ConflictError, ForbiddenError, NotFoundError
from mikrozone.infra.outbox import add_event
from mikrozone.modules.audit import service as audit
from mikrozone.modules.ledger import service as ledger
from mikrozone.modules.ledger.service import AccountKind, Posting, PostResult, TxType, transfer
from mikrozone.modules.organizations import service as organizations
from mikrozone.modules.organizations.approvals import ApprovalOutcome, ensure_double_validation
from mikrozone.modules.organizations.confirmations import (
    consume_confirmation,
    request_confirmation,
)
from mikrozone.modules.organizations.models import ActionConfirmation, Member
from mikrozone.modules.organizations.org_settings import local_midnight, organization_settings
from mikrozone.modules.resellers.models import Reseller, ResellerHotspot, TopupRequest
from mikrozone.tenancy import ActorContext, Permission

CONFIRMATION_TTL = timedelta(minutes=5)
CURRENCY = "XOF"


class ResellerAction(StrEnum):
    SUSPEND = "reseller.suspend"
    CLOSE = "reseller.close"
    CREDIT_LIMIT = "reseller.credit_limit"
    TOPUP_APPROVE = "reseller.topup_approve"
    TOPUP_CANCEL = "reseller.topup_cancel"
    ADJUST = "reseller.adjust"


@dataclass(frozen=True, slots=True)
class NewReseller:
    reseller: Reseller
    invitation: organizations.Invitation


@dataclass(frozen=True, slots=True)
class WalletView:
    reseller_id: uuid.UUID
    code: str
    status: str
    currency: str
    balance_minor: int  # négatif = dette envers l'organisation
    reserved_minor: int  # bloqué pendant un achat de lot en cours
    credit_limit_minor: int
    spendable_minor: int  # solde + crédit restant
    debt_minor: int


@dataclass(frozen=True, slots=True)
class TopupOutcome:
    topup: TopupRequest
    status: Literal["approved", "awaiting_second_approval"]
    approval_request_id: uuid.UUID | None = None


# ---------------------------------------------------------------------------- outils


def _payload(reseller_id: uuid.UUID, **values: Any) -> dict[str, Any]:
    return {"reseller_id": str(reseller_id), **values}


async def _reseller(
    session: AsyncSession, reseller_id: uuid.UUID, *, lock: bool = False
) -> Reseller:
    stmt = select(Reseller).where(Reseller.id == reseller_id)
    if lock:
        stmt = stmt.with_for_update()
    reseller = (await session.execute(stmt)).scalar_one_or_none()
    if reseller is None:  # y compris un revendeur d'une autre organisation (RLS)
        raise NotFoundError("Revendeur introuvable")
    return reseller


def _is_self(ctx: ActorContext, reseller: Reseller) -> bool:
    return ctx.member_id is not None and ctx.member_id == reseller.member_id


def _require_view(ctx: ActorContext, reseller: Reseller) -> None:
    """Le revendeur lui-même, ou un gestionnaire habilité. Sinon : « introuvable »."""
    if _is_self(ctx, reseller) or ctx.actor_type == "system":
        return
    if not (ctx.has(Permission.RESELLERS_WALLET_READ_ANY) or ctx.has(Permission.RESELLERS_MANAGE)):
        raise NotFoundError("Revendeur introuvable")


async def _accounts(
    session: AsyncSession, ctx: ActorContext, reseller: Reseller
) -> tuple[uuid.UUID, uuid.UUID]:
    owner = ("reseller", reseller.id)
    wallet = await ledger.account(session, ctx, AccountKind.RESELLER_WALLET, owner=owner)
    reserved = await ledger.account(session, ctx, AccountKind.RESELLER_RESERVED, owner=owner)
    return wallet.id, reserved.id


async def _org_account(session: AsyncSession, ctx: ActorContext, kind: AccountKind) -> uuid.UUID:
    return (await ledger.account(session, ctx, kind)).id


async def _consume(
    session: AsyncSession,
    ctx: ActorContext,
    confirmation_id: uuid.UUID,
    action: ResellerAction,
    payload: dict[str, Any],
) -> None:
    await consume_confirmation(session, ctx, confirmation_id, action.value, payload)


async def preview(
    session: AsyncSession,
    ctx: ActorContext,
    action: ResellerAction,
    reseller_id: uuid.UUID,
    **values: Any,
) -> ActionConfirmation:
    """Prépare le récapitulatif d'une action sensible ; renvoie la confirmation à présenter."""
    _require_view(ctx, await _reseller(ctx.bind(session), reseller_id))
    return await request_confirmation(
        session, ctx, action.value, _payload(reseller_id, **values), ttl=CONFIRMATION_TTL
    )


# --------------------------------------------------------------------- cycle de vie


async def _next_code(session: AsyncSession, ctx: ActorContext) -> str:
    # Verrou consultatif par organisation : deux créations simultanées n'ont pas le même code.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"reseller-code:{ctx.organization_id}"},
    )
    last = (
        await session.execute(select(func.max(cast(func.substr(Reseller.code, 3), Integer))))
    ).scalar()
    return f"R-{(last or 0) + 1:04d}"


async def create_reseller(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    display_name: str,
    hotspot_ids: Iterable[uuid.UUID] = (),
    invitation_ttl: timedelta = timedelta(hours=72),
) -> NewReseller:
    """Crée le revendeur (en attente) et son lien d'invitation Telegram."""
    ctx.require(Permission.RESELLERS_MANAGE)
    invitation = await organizations.invite_reseller_member(
        ctx.bind(session), ctx, display_name=display_name, ttl=invitation_ttl
    )
    if ctx.member_id is None:  # garanti par l'invitation ; vérification explicite
        raise ForbiddenError("Création réservée à un membre")
    reseller = Reseller(
        organization_id=ctx.organization_id,
        member_id=invitation.member_id,
        code=await _next_code(session, ctx),
        display_name=display_name.strip(),
        created_by=ctx.member_id,
    )
    session.add(reseller)
    await session.flush()
    await _replace_hotspots(session, ctx, reseller, hotspot_ids)
    await _accounts(session, ctx, reseller)
    audit.record(
        session, ctx, "reseller.create", "reseller", reseller.id, reseller_code=reseller.code
    )
    add_event(session, ctx.organization_id, "reseller.created", ("reseller", reseller.id), {})
    return NewReseller(reseller, invitation)


async def activate_for_member(
    session: AsyncSession, ctx: ActorContext, member_id: uuid.UUID
) -> Reseller | None:
    """Active le revendeur dès que son compte Telegram est rattaché (événement member.joined)."""
    reseller = (
        await ctx.bind(session).execute(
            select(Reseller).where(Reseller.member_id == member_id).with_for_update()
        )
    ).scalar_one_or_none()
    if reseller is None or reseller.status != "pending":
        return reseller
    member = (await session.execute(select(Member).where(Member.id == member_id))).scalar_one()
    if member.status != "active" or member.telegram_user_id is None:
        return reseller
    reseller.status = "active"
    audit.record(session, ctx, "reseller.activate", "reseller", reseller.id)
    add_event(session, ctx.organization_id, "reseller.activated", ("reseller", reseller.id), {})
    return reseller


async def suspend(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    reason: str,
    confirmation_id: uuid.UUID,
) -> Reseller:
    """Suspension réversible : bloque achats et nouveaux tickets, conserve tout l'historique."""
    ctx.require(Permission.RESELLERS_MANAGE)
    reseller = await _reseller(ctx.bind(session), reseller_id, lock=True)
    await _consume(
        session, ctx, confirmation_id, ResellerAction.SUSPEND, _payload(reseller_id, reason=reason)
    )
    if reseller.status not in ("active", "pending"):
        raise ConflictError(f"Revendeur déjà « {reseller.status} »")
    reseller.status, reseller.status_reason = "suspended", reason
    reseller.suspended_at = datetime.now(UTC)
    audit.record(session, ctx, "reseller.suspend", "reseller", reseller.id, reason=reason)
    add_event(session, ctx.organization_id, "reseller.suspended", ("reseller", reseller.id), {})
    return reseller


async def reactivate(session: AsyncSession, ctx: ActorContext, reseller_id: uuid.UUID) -> Reseller:
    ctx.require(Permission.RESELLERS_MANAGE)
    reseller = await _reseller(ctx.bind(session), reseller_id, lock=True)
    if reseller.status != "suspended":
        raise ConflictError("Seul un revendeur suspendu peut être réactivé")
    member = (
        await session.execute(select(Member).where(Member.id == reseller.member_id))
    ).scalar_one()
    reseller.status = "active" if member.telegram_user_id is not None else "pending"
    reseller.status_reason = None
    reseller.suspended_at = None
    audit.record(session, ctx, "reseller.reactivate", "reseller", reseller.id)
    add_event(session, ctx.organization_id, "reseller.reactivated", ("reseller", reseller.id), {})
    return reseller


async def close(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    reason: str,
    confirmation_id: uuid.UUID,
) -> Reseller:
    """Fermeture définitive. Exige un portefeuille soldé (ni avoir, ni dette, ni réservation)."""
    ctx.require(Permission.RESELLERS_MANAGE)
    reseller = await _reseller(ctx.bind(session), reseller_id, lock=True)
    await _consume(
        session, ctx, confirmation_id, ResellerAction.CLOSE, _payload(reseller_id, reason=reason)
    )
    if reseller.status == "closed":
        raise ConflictError("Revendeur déjà fermé")
    wallet_id, reserved_id = await _accounts(session, ctx, reseller)
    await ledger.lock_accounts(session, ctx, [wallet_id, reserved_id])
    found = await ledger.balances(session, ctx, [wallet_id, reserved_id])
    if found[wallet_id].balance_minor != 0 or found[reserved_id].balance_minor != 0:
        raise ConflictError(
            "Portefeuille non soldé : remboursez la dette ou reversez l'avoir avant de fermer",
            extra={"balance_minor": found[wallet_id].balance_minor},
        )
    await ledger.set_floor(session, ctx, wallet_id, 0)
    await ledger.set_status(session, ctx, [wallet_id, reserved_id], "closed")
    reseller.status, reseller.status_reason = "closed", reason
    reseller.closed_at = datetime.now(UTC)
    reseller.credit_limit_minor = 0
    audit.record(session, ctx, "reseller.close", "reseller", reseller.id, reason=reason)
    add_event(session, ctx.organization_id, "reseller.closed", ("reseller", reseller.id), {})
    return reseller


async def _replace_hotspots(
    session: AsyncSession, ctx: ActorContext, reseller: Reseller, hotspot_ids: Iterable[uuid.UUID]
) -> None:
    wanted = sorted(set(hotspot_ids))
    try:
        async with session.begin_nested():
            await session.execute(
                delete(ResellerHotspot).where(ResellerHotspot.reseller_id == reseller.id)
            )
            session.add_all(
                ResellerHotspot(
                    organization_id=ctx.organization_id, reseller_id=reseller.id, hotspot_id=h
                )
                for h in wanted
            )
    except IntegrityError as exc:  # zone inexistante ou d'une autre organisation
        raise NotFoundError("Zone introuvable") from exc


async def set_hotspots(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    hotspot_ids: Iterable[uuid.UUID],
) -> None:
    ctx.require(Permission.RESELLERS_MANAGE)
    reseller = await _reseller(ctx.bind(session), reseller_id, lock=True)
    wanted = list(hotspot_ids)
    await _replace_hotspots(session, ctx, reseller, wanted)
    audit.record(
        session,
        ctx,
        "reseller.zones_set",
        "reseller",
        reseller.id,
        hotspots=[str(h) for h in sorted(wanted)],
    )


async def hotspots(
    session: AsyncSession, ctx: ActorContext, reseller_id: uuid.UUID
) -> list[uuid.UUID]:
    reseller = await _reseller(ctx.bind(session), reseller_id)
    _require_view(ctx, reseller)
    rows = await session.execute(
        select(ResellerHotspot.hotspot_id).where(ResellerHotspot.reseller_id == reseller.id)
    )
    return sorted(rows.scalars())


async def set_limits(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    max_lot_quantity: int | None = None,
    daily_purchase_limit_minor: int | None = None,
) -> Reseller:
    ctx.require(Permission.RESELLERS_MANAGE)
    reseller = await _reseller(ctx.bind(session), reseller_id, lock=True)
    if max_lot_quantity is not None:
        if max_lot_quantity < 1:
            raise ValueError("Taille de lot maximale ≥ 1")
        reseller.max_lot_quantity = max_lot_quantity
    if daily_purchase_limit_minor is not None:
        if daily_purchase_limit_minor < 1:
            raise ValueError("Plafond journalier > 0")
        reseller.daily_purchase_limit_minor = daily_purchase_limit_minor
    audit.record(
        session,
        ctx,
        "reseller.limits_set",
        "reseller",
        reseller.id,
        max_lot_quantity=reseller.max_lot_quantity,
        daily_purchase_limit_minor=reseller.daily_purchase_limit_minor,
    )
    return reseller


# ----------------------------------------------------------------- portefeuille et prêt


async def wallet(session: AsyncSession, ctx: ActorContext, reseller_id: uuid.UUID) -> WalletView:
    reseller = await _reseller(ctx.bind(session), reseller_id)
    _require_view(ctx, reseller)
    wallet_id, reserved_id = await _accounts(session, ctx, reseller)
    found = await ledger.balances(session, ctx, [wallet_id, reserved_id])
    balance = found[wallet_id].balance_minor
    floor = found[wallet_id].floor_minor or 0
    return WalletView(
        reseller_id=reseller.id,
        code=reseller.code,
        status=reseller.status,
        currency=CURRENCY,
        balance_minor=balance,
        reserved_minor=found[reserved_id].balance_minor,
        credit_limit_minor=reseller.credit_limit_minor,
        spendable_minor=balance - floor,
        debt_minor=max(0, -balance),
    )


async def wallet_for_member(session: AsyncSession, ctx: ActorContext) -> WalletView:
    """Portefeuille du revendeur connecté (commande /balance)."""
    reseller = (
        await ctx.bind(session).execute(select(Reseller).where(Reseller.member_id == ctx.member_id))
    ).scalar_one_or_none()
    if reseller is None:
        raise NotFoundError("Aucun compte revendeur pour ce membre")
    return await wallet(session, ctx, reseller.id)


async def statement(
    session: AsyncSession, ctx: ActorContext, reseller_id: uuid.UUID, *, limit: int = 20
) -> list[ledger.StatementLine]:
    reseller = await _reseller(ctx.bind(session), reseller_id)
    _require_view(ctx, reseller)
    wallet_id, _ = await _accounts(session, ctx, reseller)
    return await ledger.statement(session, ctx, wallet_id, limit=limit)


async def set_credit_limit(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    limit_minor: int,
    confirmation_id: uuid.UUID,
    approval_request_id: uuid.UUID | None = None,
) -> ApprovalOutcome:
    """Prêt : le revendeur peut acheter jusqu'à ``limit_minor`` FCFA sans avoir payé d'avance."""
    ctx.require(Permission.RESELLERS_MANAGE)
    if limit_minor < 0:
        raise ValueError("Plafond de crédit ≥ 0")
    if limit_minor > 0 and not (await organization_settings(session, ctx)).credit_lines_enabled:
        raise ForbiddenError("Le prêt aux revendeurs est désactivé pour cette organisation")
    reseller = await _reseller(ctx.bind(session), reseller_id, lock=True)
    await _consume(
        session,
        ctx,
        confirmation_id,
        ResellerAction.CREDIT_LIMIT,
        _payload(reseller_id, limit_minor=limit_minor),
    )
    if reseller.status == "closed":
        raise ConflictError("Revendeur fermé")
    outcome = await ensure_double_validation(
        session,
        ctx,
        action="resellers.credit_limit",
        subject_type="reseller",
        subject_id=reseller.id,
        amount_minor=limit_minor,
        reason=f"Plafond de crédit {reseller.code} : {limit_minor} FCFA",
        approval_request_id=approval_request_id,
    )
    if not outcome.may_proceed:
        return outcome
    wallet_id, _ = await _accounts(session, ctx, reseller)
    try:
        await ledger.set_floor(session, ctx, wallet_id, -limit_minor)
    except ConflictError as exc:
        raise ConflictError("La dette actuelle dépasse ce plafond : rechargez d'abord") from exc
    previous, reseller.credit_limit_minor = reseller.credit_limit_minor, limit_minor
    audit.record(
        session,
        ctx,
        "reseller.credit_limit",
        "reseller",
        reseller.id,
        previous_minor=previous,
        limit_minor=limit_minor,
        approval=outcome.status,
    )
    add_event(
        session,
        ctx.organization_id,
        "reseller.credit_limit_changed",
        ("reseller", reseller.id),
        {"limit_minor": limit_minor},
    )
    return outcome


# ------------------------------------------------------------------------ rechargements


async def declare_topup(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    amount_minor: int,
    method: Literal["manual_cash", "manual_transfer"],
    external_reference: str,
    idempotency_key: str,
    proof_storage_key: str | None = None,
) -> TopupRequest:
    """Déclaration d'un paiement reçu (par le revendeur ou un gestionnaire), à valider."""
    reseller = await _reseller(ctx.bind(session), reseller_id)
    if not (_is_self(ctx, reseller) or ctx.has(Permission.RESELLERS_TOPUP_APPROVE)):
        raise NotFoundError("Revendeur introuvable")
    if ctx.member_id is None:
        raise ForbiddenError("Déclaration réservée à un membre")
    if amount_minor <= 0:
        raise ValueError("Montant > 0")
    if reseller.status == "closed":
        raise ConflictError("Revendeur fermé")
    existing = (
        await session.execute(
            select(TopupRequest).where(TopupRequest.idempotency_key == idempotency_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    topup = TopupRequest(
        organization_id=ctx.organization_id,
        reseller_id=reseller.id,
        amount_minor=amount_minor,
        currency=CURRENCY,
        method=method,
        external_reference=external_reference.strip(),
        proof_storage_key=proof_storage_key,
        requested_by=ctx.member_id,
        idempotency_key=idempotency_key,
    )
    try:
        async with session.begin_nested():
            session.add(topup)
    except IntegrityError as exc:
        raise ConflictError("Cette référence de paiement a déjà été déclarée") from exc
    audit.record(
        session,
        ctx,
        "reseller.topup_declare",
        "topup_request",
        topup.id,
        amount_minor=amount_minor,
        method=method,
    )
    add_event(
        session,
        ctx.organization_id,
        "reseller.topup_declared",
        ("topup_request", topup.id),
        {"amount_minor": amount_minor, "requested_by": str(ctx.member_id)},
    )
    return topup


async def _topup(session: AsyncSession, topup_id: uuid.UUID) -> TopupRequest:
    topup = (
        await session.execute(
            select(TopupRequest).where(TopupRequest.id == topup_id).with_for_update()
        )
    ).scalar_one_or_none()
    if topup is None:
        raise NotFoundError("Rechargement introuvable")
    return topup


async def preview_topup(
    session: AsyncSession, ctx: ActorContext, topup_id: uuid.UUID, action: ResellerAction
) -> ActionConfirmation:
    topup = await _topup(ctx.bind(session), topup_id)
    return await preview(
        session,
        ctx,
        action,
        topup.reseller_id,
        topup_id=str(topup.id),
        amount_minor=topup.amount_minor,
    )


async def approve_topup(
    session: AsyncSession,
    ctx: ActorContext,
    topup_id: uuid.UUID,
    *,
    confirmation_id: uuid.UUID,
    approval_request_id: uuid.UUID | None = None,
) -> TopupOutcome:
    ctx.require(Permission.RESELLERS_TOPUP_APPROVE)
    topup = await _topup(ctx.bind(session), topup_id)
    await _consume(
        session,
        ctx,
        confirmation_id,
        ResellerAction.TOPUP_APPROVE,
        _payload(topup.reseller_id, topup_id=str(topup.id), amount_minor=topup.amount_minor),
    )
    if topup.status != "pending":
        raise ConflictError(f"Rechargement déjà « {topup.status} »")
    reseller = await _reseller(session, topup.reseller_id)
    if reseller.status == "closed":
        raise ConflictError("Revendeur fermé")
    outcome = await ensure_double_validation(
        session,
        ctx,
        action="resellers.topup",
        subject_type="topup_request",
        subject_id=topup.id,
        amount_minor=topup.amount_minor,
        reason=(
            f"Rechargement {reseller.code} : {topup.amount_minor} FCFA ({topup.external_reference})"
        ),
        approval_request_id=approval_request_id,
    )
    if not outcome.may_proceed:
        topup.approval_request_id = outcome.approval_request_id
        return TopupOutcome(topup, "awaiting_second_approval", outcome.approval_request_id)
    wallet_id, _ = await _accounts(session, ctx, reseller)
    cash = await _org_account(session, ctx, AccountKind.CASH_CLEARING)
    result = await ledger.post(
        session,
        ctx,
        Posting(
            type=TxType.TOPUP,
            lines=transfer(cash, wallet_id, topup.amount_minor),
            idempotency_key=f"topup:{topup.id}",
            reference=("topup_request", topup.id),
            approval_request_id=outcome.approval_request_id,
        ),
    )
    topup.status = "approved"
    topup.decided_by = ctx.member_id
    topup.decided_at = datetime.now(UTC)
    topup.ledger_transaction_id = result.transaction.id
    if outcome.approval_request_id:
        topup.approval_request_id = outcome.approval_request_id
    audit.record(
        session,
        ctx,
        "reseller.topup_approve",
        "topup_request",
        topup.id,
        amount_minor=topup.amount_minor,
        approval=outcome.status,
    )
    add_event(
        session,
        ctx.organization_id,
        "reseller.topped_up",
        ("reseller", reseller.id),
        {"topup_id": str(topup.id), "amount_minor": topup.amount_minor},
    )
    return TopupOutcome(topup, "approved", outcome.approval_request_id)


async def reject_topup(
    session: AsyncSession, ctx: ActorContext, topup_id: uuid.UUID, *, reason: str
) -> TopupRequest:
    ctx.require(Permission.RESELLERS_TOPUP_APPROVE)
    topup = await _topup(ctx.bind(session), topup_id)
    if topup.status != "pending":
        raise ConflictError(f"Rechargement déjà « {topup.status} »")
    topup.status, topup.rejection_reason = "rejected", reason
    topup.decided_by, topup.decided_at = ctx.member_id, datetime.now(UTC)
    audit.record(session, ctx, "reseller.topup_reject", "topup_request", topup.id, reason=reason)
    add_event(
        session, ctx.organization_id, "reseller.topup_rejected", ("topup_request", topup.id), {}
    )
    return topup


async def cancel_topup(
    session: AsyncSession,
    ctx: ActorContext,
    topup_id: uuid.UUID,
    *,
    reason: str,
    confirmation_id: uuid.UUID,
) -> TopupRequest:
    """Annule un rechargement validé par erreur : écriture inverse (refusée si déjà dépensé)."""
    ctx.require(Permission.RESELLERS_TOPUP_APPROVE)
    topup = await _topup(ctx.bind(session), topup_id)
    await _consume(
        session,
        ctx,
        confirmation_id,
        ResellerAction.TOPUP_CANCEL,
        _payload(topup.reseller_id, topup_id=str(topup.id), amount_minor=topup.amount_minor),
    )
    if topup.status != "approved" or topup.ledger_transaction_id is None:
        raise ConflictError("Seul un rechargement validé peut être annulé")
    await ledger.reverse(
        session,
        ctx,
        topup.ledger_transaction_id,
        reason=reason,
        idempotency_key=f"topup:{topup.id}:cancel",
    )
    topup.status = "cancelled"
    audit.record(session, ctx, "reseller.topup_cancel", "topup_request", topup.id, reason=reason)
    add_event(
        session, ctx.organization_id, "reseller.topup_cancelled", ("topup_request", topup.id), {}
    )
    return topup


async def adjust_wallet(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    amount_minor: int,
    reason: str,
    confirmation_id: uuid.UUID,
    approval_request_id: uuid.UUID | None = None,
) -> ApprovalOutcome:
    """Correction exceptionnelle (positive ou négative), motivée, confirmée, au besoin validée."""
    ctx.require(Permission.LEDGER_ADJUST)
    if amount_minor == 0 or not reason.strip():
        raise ValueError("Montant non nul et motif obligatoires")
    reseller = await _reseller(ctx.bind(session), reseller_id, lock=True)
    await _consume(
        session,
        ctx,
        confirmation_id,
        ResellerAction.ADJUST,
        _payload(reseller_id, amount_minor=amount_minor, reason=reason),
    )
    outcome = await ensure_double_validation(
        session,
        ctx,
        action="ledger.adjustment",
        subject_type="reseller",
        subject_id=reseller.id,
        amount_minor=amount_minor,
        reason=reason,
        approval_request_id=approval_request_id,
    )
    if not outcome.may_proceed:
        return outcome
    wallet_id, _ = await _accounts(session, ctx, reseller)
    adjustments = await _org_account(session, ctx, AccountKind.ADJUSTMENTS)
    source, target = (adjustments, wallet_id) if amount_minor > 0 else (wallet_id, adjustments)
    await ledger.post(
        session,
        ctx,
        Posting(
            type=TxType.ADJUSTMENT,
            lines=transfer(source, target, abs(amount_minor)),
            idempotency_key=f"adjustment:{confirmation_id}",
            reference=("reseller", reseller.id),
            memo=reason,
            approval_request_id=outcome.approval_request_id,
        ),
    )
    audit.record(
        session,
        ctx,
        "reseller.adjust",
        "reseller",
        reseller.id,
        amount_minor=amount_minor,
        reason=reason,
        approval=outcome.status,
    )
    add_event(
        session,
        ctx.organization_id,
        "reseller.adjusted",
        ("reseller", reseller.id),
        {"amount_minor": amount_minor},
    )
    return outcome


# ------------------------------------------- réservation, capture, libération (achat de lot)


async def reserve(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    amount_minor: int,
    reference: tuple[str, uuid.UUID],
    now: datetime | None = None,
) -> PostResult:
    """Bloque le montant d'un achat de lot (le revendeur lui-même, ou une tâche système)."""
    reseller = await _reseller(ctx.bind(session), reseller_id, lock=True)
    if ctx.actor_type != "system":
        ctx.require(Permission.RESELLERS_BUY_LOT)
        if not _is_self(ctx, reseller):
            raise NotFoundError("Revendeur introuvable")
    if reseller.status != "active":
        raise ForbiddenError(f"Compte revendeur « {reseller.status} » : achat impossible")
    if amount_minor <= 0:
        raise ValueError("Montant > 0")
    wallet_id, reserved_id = await _accounts(session, ctx, reseller)
    await ledger.lock_accounts(session, ctx, [wallet_id, reserved_id])
    if reseller.daily_purchase_limit_minor is not None:
        since = await local_midnight(session, ctx, now or datetime.now(UTC))
        spent = -await ledger.net_movement(
            session, ctx, wallet_id, types=(TxType.RESERVE, TxType.RELEASE), since=since
        )
        if spent + amount_minor > reseller.daily_purchase_limit_minor:
            raise ForbiddenError(
                "Plafond d'achat journalier atteint",
                extra={"remaining_minor": max(0, reseller.daily_purchase_limit_minor - spent)},
            )
    result = await ledger.post(
        session,
        ctx,
        Posting(
            type=TxType.RESERVE,
            lines=transfer(wallet_id, reserved_id, amount_minor),
            idempotency_key=f"{reference[0]}:{reference[1]}:reserve",
            reference=reference,
        ),
    )
    if not result.replayed:
        audit.record(
            session, ctx, "reseller.reserve", reference[0], reference[1], amount_minor=amount_minor
        )
    return result


async def _settle(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    reference: tuple[str, uuid.UUID],
    kind: Literal["capture", "release"],
) -> PostResult:
    """Capture (débit définitif) ou libération (retour au portefeuille) d'une réservation.
    Les deux s'excluent ; rejouer la même opération renvoie l'écriture d'origine."""
    if ctx.actor_type != "system":
        ctx.require(Permission.RESELLERS_MANAGE)
    reseller = await _reseller(ctx.bind(session), reseller_id)
    wallet_id, reserved_id = await _accounts(session, ctx, reseller)
    await ledger.lock_accounts(session, ctx, [reserved_id])  # sérialise capture et libération
    done = {t.type: t for t in await ledger.transactions_for(session, ctx, reference)}
    other = "release" if kind == "capture" else "capture"
    if other in done:
        raise ConflictError(f"Réservation déjà {'libérée' if other == 'release' else 'capturée'}")
    if TxType.RESERVE.value not in done:
        raise NotFoundError("Aucune réservation pour cette référence")
    amount = await ledger.amount_on(session, ctx, done[TxType.RESERVE.value].id, reserved_id)
    if kind == "capture":
        target = await _org_account(session, ctx, AccountKind.SALES_REVENUE)
        tx_type = TxType.CAPTURE
    else:
        target, tx_type = wallet_id, TxType.RELEASE
    result = await ledger.post(
        session,
        ctx,
        Posting(
            type=tx_type,
            lines=transfer(reserved_id, target, amount),
            idempotency_key=f"{reference[0]}:{reference[1]}:{kind}",
            reference=reference,
        ),
    )
    if not result.replayed:
        audit.record(
            session, ctx, f"reseller.{kind}", reference[0], reference[1], amount_minor=amount
        )
    return result


async def capture(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    reference: tuple[str, uuid.UUID],
) -> PostResult:
    return await _settle(session, ctx, reseller_id, reference, "capture")


async def release(
    session: AsyncSession,
    ctx: ActorContext,
    reseller_id: uuid.UUID,
    *,
    reference: tuple[str, uuid.UUID],
) -> PostResult:
    return await _settle(session, ctx, reseller_id, reference, "release")


# ------------------------------------------------------------- lectures (bot, rapports)


@dataclass(frozen=True, slots=True)
class ResellerSummary:
    id: uuid.UUID
    code: str
    display_name: str
    status: str
    balance_minor: int
    credit_limit_minor: int


@dataclass(frozen=True, slots=True)
class TopupView:
    id: uuid.UUID
    reseller_id: uuid.UUID
    reseller_code: str
    reseller_name: str
    amount_minor: int
    method: str
    external_reference: str | None
    status: str
    requested_by: uuid.UUID
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ResellerContact:
    id: uuid.UUID
    member_id: uuid.UUID
    code: str
    display_name: str
    status: str
    telegram_user_id: int | None
    created_by: uuid.UUID


async def list_resellers(session: AsyncSession, ctx: ActorContext) -> list[ResellerSummary]:
    if not (ctx.has(Permission.RESELLERS_MANAGE) or ctx.has(Permission.RESELLERS_WALLET_READ_ANY)):
        raise ForbiddenError()
    rows = (await ctx.bind(session).execute(select(Reseller).order_by(Reseller.code))).scalars()
    result = []
    for reseller in rows:
        wallet_id, _ = await _accounts(session, ctx, reseller)
        balance = (await ledger.balances(session, ctx, [wallet_id]))[wallet_id].balance_minor
        result.append(
            ResellerSummary(
                reseller.id,
                reseller.code,
                reseller.display_name,
                reseller.status,
                balance,
                reseller.credit_limit_minor,
            )
        )
    return result


async def reseller_for_member(session: AsyncSession, ctx: ActorContext) -> Reseller | None:
    if ctx.member_id is None:
        return None
    return (
        await ctx.bind(session).execute(select(Reseller).where(Reseller.member_id == ctx.member_id))
    ).scalar_one_or_none()


async def reseller_contact(
    session: AsyncSession, ctx: ActorContext, reseller_id: uuid.UUID
) -> ResellerContact:
    """Coordonnées pour une notification (tâche système ou gestionnaire)."""
    reseller = await _reseller(ctx.bind(session), reseller_id)
    _require_view(ctx, reseller)
    member = (
        await session.execute(select(Member).where(Member.id == reseller.member_id))
    ).scalar_one()
    return ResellerContact(
        reseller.id,
        reseller.member_id,
        reseller.code,
        reseller.display_name,
        reseller.status,
        member.telegram_user_id if member.status == "active" else None,
        reseller.created_by,
    )


async def _topup_view(session: AsyncSession, topup: TopupRequest) -> TopupView:
    reseller = await _reseller(session, topup.reseller_id)
    return TopupView(
        topup.id,
        reseller.id,
        reseller.code,
        reseller.display_name,
        topup.amount_minor,
        topup.method,
        topup.external_reference,
        topup.status,
        topup.requested_by,
        topup.created_at,
    )


async def get_topup(session: AsyncSession, ctx: ActorContext, topup_id: uuid.UUID) -> TopupView:
    topup = (
        await ctx.bind(session).execute(select(TopupRequest).where(TopupRequest.id == topup_id))
    ).scalar_one_or_none()
    if topup is None:
        raise NotFoundError("Rechargement introuvable")
    reseller = await _reseller(session, topup.reseller_id)
    if not (
        ctx.actor_type == "system"
        or ctx.has(Permission.RESELLERS_TOPUP_APPROVE)
        or _is_self(ctx, reseller)
    ):
        raise NotFoundError("Rechargement introuvable")
    return await _topup_view(session, topup)


async def pending_topups(session: AsyncSession, ctx: ActorContext) -> list[TopupView]:
    ctx.require(Permission.RESELLERS_TOPUP_APPROVE)
    rows = (
        await ctx.bind(session).execute(
            select(TopupRequest)
            .where(TopupRequest.status == "pending")
            .order_by(TopupRequest.created_at)
        )
    ).scalars()
    return [await _topup_view(session, topup) for topup in rows]
