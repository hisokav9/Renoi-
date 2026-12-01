"""Double validation (« quatre yeux ») au-delà des seuils de l'organisation (architecture §6.3).

Le demandeur ne peut jamais valider sa propre demande (contrôlé ici et par une contrainte en
base). Le validateur doit détenir la permission propre à l'action.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ApprovalError, ForbiddenError
from mikrozone.infra.outbox import add_event
from mikrozone.modules.audit import service as audit
from mikrozone.modules.organizations.models import ApprovalRequest
from mikrozone.modules.organizations.org_settings import organization_settings
from mikrozone.modules.organizations.service import eligible_approvers
from mikrozone.tenancy import ActorContext, Permission

# Actions soumises à double validation et permission exigée du validateur. La liste s'étend
# lot par lot (ajustements au lot 1, remboursements au lot 9…).
APPROVAL_PERMISSIONS: dict[str, Permission] = {
    "ledger.adjustment": Permission.LEDGER_ADJUST,
    "resellers.topup": Permission.RESELLERS_TOPUP_APPROVE,
    "payments.refund": Permission.PAYMENTS_REFUND,
    "portal.publish": Permission.PORTAL_PUBLISH,
    "resellers.credit_limit": Permission.RESELLERS_MANAGE,
}


async def request_approval(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    action: str,
    subject_type: str,
    subject_id: uuid.UUID,
    reason: str,
    amount_minor: int | None = None,
    ttl: timedelta = timedelta(days=2),
    now: datetime | None = None,
) -> ApprovalRequest:
    if action not in APPROVAL_PERMISSIONS:
        raise ValueError(f"Action sans double validation : {action}")
    if ctx.member_id is None:
        raise ForbiddenError("Seul un membre demande une validation")
    if not reason.strip():
        raise ApprovalError("Motif obligatoire")
    request = ApprovalRequest(
        organization_id=ctx.organization_id,
        action=action,
        subject_type=subject_type,
        subject_id=subject_id,
        amount_minor=amount_minor,
        reason=reason.strip(),
        requested_by=ctx.member_id,
        expires_at=(now or datetime.now(UTC)) + ttl,
    )
    ctx.bind(session).add(request)
    await session.flush()
    audit.record(
        session,
        ctx,
        "approval.request",
        "approval_request",
        request.id,
        action=action,
        amount_minor=amount_minor,
    )
    add_event(
        session,
        ctx.organization_id,
        "approval.requested",
        ("approval_request", request.id),
        {"action": action, "requested_by": str(ctx.member_id)},
    )
    return request


async def decide_approval(
    session: AsyncSession,
    ctx: ActorContext,
    approval_id: uuid.UUID,
    *,
    approve: bool,
    now: datetime | None = None,
) -> ApprovalRequest:
    current = now or datetime.now(UTC)
    request = (
        await ctx.bind(session).execute(
            select(ApprovalRequest).where(ApprovalRequest.id == approval_id).with_for_update()
        )
    ).scalar_one_or_none()
    if request is None:
        raise ApprovalError("Demande introuvable")
    if ctx.member_id is None or ctx.member_id == request.requested_by:
        raise ApprovalError("La demande doit être validée par une autre personne")
    ctx.require(APPROVAL_PERMISSIONS[request.action])
    if request.status != "pending":
        raise ApprovalError("Demande déjà traitée")
    if request.expires_at <= current:
        raise ApprovalError("Demande expirée")
    request.status = "approved" if approve else "rejected"
    request.decided_by = ctx.member_id
    request.decided_at = current
    audit.record(
        session,
        ctx,
        f"approval.{request.status}",
        "approval_request",
        request.id,
        action=request.action,
    )
    add_event(
        session,
        ctx.organization_id,
        "approval.decided",
        ("approval_request", request.id),
        {"action": request.action, "status": request.status},
    )
    return request


@dataclass(frozen=True, slots=True)
class ApprovalOutcome:
    """Résultat du contrôle de double validation pour une opération donnée.

    * ``not_required`` : montant sous le seuil de l'organisation ;
    * ``waived`` : aucune autre personne habilitée (organisation à un seul validateur) ;
      l'opération reste confirmée, motivée et tracée dans l'audit ;
    * ``pending`` : une demande a été créée, l'opération attend la seconde personne ;
    * ``approved`` : la demande fournie est validée et correspond exactement à l'opération.
    """

    status: Literal["not_required", "waived", "pending", "approved"]
    approval_request_id: uuid.UUID | None = None

    @property
    def may_proceed(self) -> bool:
        return self.status != "pending"


async def ensure_double_validation(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    action: str,
    subject_type: str,
    subject_id: uuid.UUID,
    amount_minor: int,
    reason: str,
    approval_request_id: uuid.UUID | None = None,
) -> ApprovalOutcome:
    """À appeler avant d'exécuter une opération soumise au seuil. Ne lève pas d'erreur quand une
    demande est créée : la transaction doit être validée pour que la demande soit enregistrée."""
    settings = await organization_settings(session, ctx)
    if abs(amount_minor) < settings.approval_threshold_minor:
        return ApprovalOutcome("not_required")
    if approval_request_id is not None:
        request = (
            await ctx.bind(session).execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.id == approval_request_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if request is None or request.status != "approved":
            raise ApprovalError("Validation introuvable ou non accordée")
        if (request.action, request.subject_type, request.subject_id, request.amount_minor) != (
            action,
            subject_type,
            subject_id,
            amount_minor,
        ):
            raise ApprovalError("La validation porte sur une autre opération")
        return ApprovalOutcome("approved", request.id)
    if not await eligible_approvers(session, ctx, APPROVAL_PERMISSIONS[action]):
        audit.record(
            session,
            ctx,
            "approval.waived",
            subject_type,
            subject_id,
            action=action,
            amount_minor=amount_minor,
            reason="aucune autre personne habilitée",
        )
        return ApprovalOutcome("waived")
    request = await request_approval(
        session,
        ctx,
        action=action,
        subject_type=subject_type,
        subject_id=subject_id,
        amount_minor=amount_minor,
        reason=reason,
    )
    return ApprovalOutcome("pending", request.id)


async def get_approval(
    session: AsyncSession, ctx: ActorContext, approval_id: uuid.UUID
) -> ApprovalRequest:
    request = (
        await ctx.bind(session).execute(
            select(ApprovalRequest).where(ApprovalRequest.id == approval_id)
        )
    ).scalar_one_or_none()
    if request is None:
        raise ApprovalError("Demande introuvable")
    return request


async def pending_approvals(session: AsyncSession, ctx: ActorContext) -> list[ApprovalRequest]:
    """Demandes que l'acteur peut décider : en attente, non expirées, pas les siennes."""
    rows = (
        await ctx.bind(session).execute(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.status == "pending",
                ApprovalRequest.expires_at > datetime.now(UTC),
            )
            .order_by(ApprovalRequest.created_at)
        )
    ).scalars()
    return [
        r
        for r in rows
        if r.requested_by != ctx.member_id
        and r.action in APPROVAL_PERMISSIONS
        and ctx.has(APPROVAL_PERMISSIONS[r.action])
    ]
