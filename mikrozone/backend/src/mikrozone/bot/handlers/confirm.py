"""Boutons « Confirmer » / « Annuler ».

Le bouton ne porte que l'identifiant de la confirmation. L'action et son contenu sont relus en
base, liés à la personne qui clique, puis exécutés par le service, qui revérifie l'empreinte :
ce qui est exécuté est exactement ce qui a été affiché.
"""

from __future__ import annotations

import uuid
from typing import Any

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.bot import texts
from mikrozone.bot.handlers import tickets
from mikrozone.bot.handlers.common import Executor, parse_uuid
from mikrozone.bot.handlers.manage import APPROVE_ACTION
from mikrozone.bot.handlers.reseller import DECLARE_ACTION
from mikrozone.bot.keyboards import ConfirmCb
from mikrozone.bot.routing import Routes
from mikrozone.core.errors import ConfirmationError
from mikrozone.infra.db import Database
from mikrozone.infra.secrets import SecretVault
from mikrozone.modules.organizations import approvals, confirmations
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.resellers.service import ResellerAction
from mikrozone.tenancy import ActorContext

routes = Routes("confirm", require_actor=True)


async def _suspend(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], _v: SecretVault
) -> str:
    reseller = await resellers.suspend(
        s, a, uuid.UUID(p["reseller_id"]), reason=p["reason"], confirmation_id=cid
    )
    return f"⏸ {texts.esc(reseller.code)} est suspendu."


async def _credit(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], _v: SecretVault
) -> str:
    outcome = await resellers.set_credit_limit(
        s, a, uuid.UUID(p["reseller_id"]), limit_minor=p["limit_minor"], confirmation_id=cid
    )
    if outcome.status == "pending":
        return "⏳ Au-delà du seuil : une deuxième personne doit approuver (/approvals)."
    return f"✅ Plafond de prêt fixé à {texts.fcfa(p['limit_minor'])}."


async def _approve_topup(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], _v: SecretVault
) -> str:
    result = await resellers.approve_topup(s, a, uuid.UUID(p["topup_id"]), confirmation_id=cid)
    if result.status == "awaiting_second_approval":
        return "⏳ Au-delà du seuil : une deuxième personne doit approuver (/approvals)."
    view = await resellers.wallet(s, a, result.topup.reseller_id)
    return (
        f"✅ Rechargement validé : +{texts.fcfa(result.topup.amount_minor)}.\n"
        f"Nouveau solde de {texts.esc(view.code)} : {texts.fcfa(view.balance_minor)}."
    )


async def _declare(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], _v: SecretVault
) -> str:
    await confirmations.consume_confirmation(s, a, cid, DECLARE_ACTION, p)
    await resellers.declare_topup(
        s,
        a,
        uuid.UUID(p["reseller_id"]),
        amount_minor=p["amount_minor"],
        method="manual_transfer",
        external_reference=p["reference"],
        idempotency_key=f"tg-declare:{cid}",
    )
    return "📨 Déclaration envoyée. Vous serez prévenu dès sa validation."


async def _approval(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], _v: SecretVault
) -> str:
    await confirmations.consume_confirmation(s, a, cid, APPROVE_ACTION, p)
    approval_id = uuid.UUID(p["approval_id"])
    request = await approvals.decide_approval(s, a, approval_id, approve=True)
    if request.action != "resellers.topup":
        return "✅ Approuvé. Le demandeur peut maintenant relancer l'opération."
    # Le récapitulatif approuvé décrivait ce rechargement : on l'exécute aussitôt.
    inner = await resellers.preview_topup(s, a, request.subject_id, ResellerAction.TOPUP_APPROVE)
    result = await resellers.approve_topup(
        s, a, request.subject_id, confirmation_id=inner.id, approval_request_id=approval_id
    )
    return f"✅ Approuvé et crédité : +{texts.fcfa(result.topup.amount_minor)}."


EXECUTORS: dict[str, Executor] = {
    ResellerAction.SUSPEND.value: _suspend,
    ResellerAction.CREDIT_LIMIT.value: _credit,
    ResellerAction.TOPUP_APPROVE.value: _approve_topup,
    DECLARE_ACTION: _declare,
    APPROVE_ACTION: _approval,
    **tickets.EXECUTORS,
}


@routes.callback_query(ConfirmCb.filter())
async def on_confirm(
    callback: CallbackQuery,
    *,
    callback_data: ConfirmCb,
    state: FSMContext,
    db: Database,
    actor: ActorContext,
    vault: SecretVault,
) -> None:
    confirmation_id = parse_uuid(callback_data.cid)
    if confirmation_id is None:
        raise ConfirmationError("Confirmation introuvable")
    if not callback_data.ok:
        direct = (await state.get_data()).get("direct_topup_id")
        await state.clear()
        async with db.tenant(actor.organization_id) as session:
            pending = await confirmations.pending_confirmation(session, actor, confirmation_id)
            await confirmations.cancel_confirmation(session, actor, confirmation_id)
            if direct and pending.payload.get("topup_id") == direct:
                await resellers.reject_topup(
                    session, actor, uuid.UUID(direct), reason="Annulé à la saisie"
                )
        result = texts.CANCELLED
    else:
        async with db.tenant(actor.organization_id) as session:
            pending = await confirmations.pending_confirmation(session, actor, confirmation_id)
            executor = EXECUTORS.get(pending.action)
            if executor is None:
                raise ConfirmationError("Action inconnue")
            result = await executor(session, actor, confirmation_id, dict(pending.payload), vault)
        await state.clear()
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_text(result)
