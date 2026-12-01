"""Commandes du propriétaire et des gestionnaires (spécification §1.8).

Toute action sensible suit le même parcours : saisie guidée → récapitulatif → « Confirmer ».
Les droits sont vérifiés par les services, pas par l'affichage des commandes.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from mikrozone.bot import keyboards, texts
from mikrozone.bot.handlers.common import parse_uuid
from mikrozone.bot.routing import Routes
from mikrozone.core.errors import NotFoundError
from mikrozone.infra.db import Database
from mikrozone.modules.organizations import approvals, confirmations
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.resellers.service import ResellerAction
from mikrozone.tenancy import ActorContext

routes = Routes("manage", require_actor=True)

APPROVE_ACTION = "bot.approval_approve"
INVITATION_TTL = timedelta(hours=72)
ACTION_LABELS = {
    "resellers.topup": "Rechargement",
    "resellers.credit_limit": "Plafond de prêt",
    "ledger.adjustment": "Correction de solde",
}


class AddReseller(StatesGroup):
    name = State()


class Topup(StatesGroup):
    amount = State()
    reference = State()


class Suspend(StatesGroup):
    reason = State()


class Credit(StatesGroup):
    amount = State()


async def _edit_or_answer(callback: CallbackQuery, text: str, **kwargs: object) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_text(text, **kwargs)  # type: ignore[arg-type]


# ------------------------------------------------------------------ liste et ajout


@routes.message(Command("resellers"))
async def list_resellers(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        items = await resellers.list_resellers(session, actor)
    await message.answer(texts.resellers_list(items))


@routes.message(Command("reseller_add"))
async def add_reseller(message: Message, state: FSMContext) -> None:
    await state.set_state(AddReseller.name)
    await message.answer("Nom du revendeur ? (ex. Boutique Kalley, Cabine de la gare)")


@routes.message(AddReseller.name, F.text)
async def add_reseller_name(
    message: Message, state: FSMContext, db: Database, actor: ActorContext, bot_username: str
) -> None:
    name = (message.text or "").strip()[:60]
    await state.clear()
    async with db.tenant(actor.organization_id) as session:
        created = await resellers.create_reseller(
            session, actor, display_name=name, invitation_ttl=INVITATION_TTL
        )
    link = f"https://t.me/{bot_username}?start={created.invitation.token}"
    await message.answer(
        f"Revendeur <b>{texts.esc(created.reseller.code)}</b> {texts.esc(name)} créé.\n\n"
        "Envoyez-lui ce lien personnel (valable 72 h, utilisable une seule fois) :\n"
        f"{link}\n\n"
        "Il deviendra actif dès qu'il l'aura ouvert dans Telegram."
    )


# ------------------------------------------------------------ choix d'un revendeur


PROMPTS = {
    "wallet": "Portefeuille de quel revendeur ?",
    "topup": "Paiement reçu de quel revendeur ?",
    "suspend": "Suspendre quel revendeur ?",
    "reactivate": "Réactiver quel revendeur ?",
    "credit": "Fixer le prêt de quel revendeur ?",
}
ELIGIBLE = {
    "wallet": {"pending", "active", "suspended", "closed"},
    "topup": {"pending", "active", "suspended"},
    "suspend": {"pending", "active"},
    "reactivate": {"suspended"},
    "credit": {"pending", "active", "suspended"},
}


async def _ask_reseller(message: Message, db: Database, actor: ActorContext, purpose: str) -> None:
    async with db.tenant(actor.organization_id) as session:
        items = [
            r
            for r in await resellers.list_resellers(session, actor)
            if r.status in ELIGIBLE[purpose]
        ]
    if not items:
        await message.answer("Aucun revendeur concerné.")
        return
    await message.answer(
        PROMPTS[purpose],
        reply_markup=keyboards.resellers(
            purpose, ((r.id, f"{r.code} · {r.display_name}") for r in items)
        ),
    )


@routes.message(Command("reseller_wallet", "reseller_report"))
async def wallet_command(message: Message, db: Database, actor: ActorContext) -> None:
    await _ask_reseller(message, db, actor, "wallet")


@routes.message(Command("reseller_topup"))
async def topup_command(message: Message, db: Database, actor: ActorContext) -> None:
    await _ask_reseller(message, db, actor, "topup")


@routes.message(Command("reseller_suspend"))
async def suspend_command(message: Message, db: Database, actor: ActorContext) -> None:
    await _ask_reseller(message, db, actor, "suspend")


@routes.message(Command("reseller_reactivate"))
async def reactivate_command(message: Message, db: Database, actor: ActorContext) -> None:
    await _ask_reseller(message, db, actor, "reactivate")


@routes.message(Command("reseller_credit"))
async def credit_command(message: Message, db: Database, actor: ActorContext) -> None:
    await _ask_reseller(message, db, actor, "credit")


@routes.callback_query(keyboards.ResellerPick.filter())
async def reseller_picked(
    callback: CallbackQuery,
    callback_data: keyboards.ResellerPick,
    state: FSMContext,
    db: Database,
    actor: ActorContext,
) -> None:
    reseller_id = parse_uuid(callback_data.rid)
    if reseller_id is None or callback_data.purpose not in PROMPTS:
        raise NotFoundError("Revendeur introuvable")
    purpose = callback_data.purpose
    if purpose == "wallet":
        async with db.tenant(actor.organization_id) as session:
            view = await resellers.wallet(session, actor, reseller_id)
            lines = await resellers.statement(session, actor, reseller_id, limit=5)
        await _edit_or_answer(callback, texts.wallet(view) + "\n\n" + texts.statement(lines))
        return
    if purpose == "reactivate":
        async with db.tenant(actor.organization_id) as session:
            reseller = await resellers.reactivate(session, actor, reseller_id)
        await _edit_or_answer(callback, f"{texts.esc(reseller.code)} réactivé.")
        return
    await state.update_data(rid=str(reseller_id))
    if purpose == "topup":
        await state.set_state(Topup.amount)
        await _edit_or_answer(callback, "Montant reçu ? " + texts.ASK_AMOUNT)
    elif purpose == "suspend":
        await state.set_state(Suspend.reason)
        await _edit_or_answer(callback, "Motif de la suspension ?")
    else:
        await state.set_state(Credit.amount)
        await _edit_or_answer(callback, "Plafond de prêt en FCFA ? (0 pour retirer le prêt)")


# ------------------------------------------------------- paiement reçu (rechargement)


@routes.message(Topup.amount, F.text)
async def topup_amount(message: Message, state: FSMContext) -> None:
    amount = texts.parse_amount(message.text or "")
    if amount is None:
        await message.answer(texts.BAD_AMOUNT)
        return
    await state.update_data(amount=amount)
    await state.set_state(Topup.reference)
    await message.answer(texts.ASK_REFERENCE + " (« espèces » si payé en main propre)")


@routes.message(Topup.reference, F.text)
async def topup_reference(
    message: Message, state: FSMContext, db: Database, actor: ActorContext
) -> None:
    data = await state.get_data()
    reference = (message.text or "").strip()[:80]
    reseller_id = uuid.UUID(data["rid"])
    async with db.tenant(actor.organization_id) as session:
        topup = await resellers.declare_topup(
            session,
            actor,
            reseller_id,
            amount_minor=data["amount"],
            method="manual_cash",
            external_reference=reference,
            idempotency_key=f"tg:{message.chat.id}:{message.message_id}",
        )
        view = await resellers.get_topup(session, actor, topup.id)
        confirmation = await resellers.preview_topup(
            session, actor, topup.id, ResellerAction.TOPUP_APPROVE
        )
    # Si l'opération est annulée, cette déclaration sera refusée (voir confirm.py).
    await state.set_state(None)
    await state.set_data({"direct_topup_id": str(topup.id)})
    await message.answer(
        "<b>Rechargement</b>\n" + texts.topup_line(view) + "\n" + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


@routes.message(Command("topups"))
async def pending_topups(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        items = await resellers.pending_topups(session, actor)
    if not items:
        await message.answer("Aucun paiement en attente de validation.")
        return
    for item in items:
        await message.answer(
            "Paiement déclaré\n" + texts.topup_line(item),
            reply_markup=keyboards.topup_decision(item.id),
        )


@routes.callback_query(keyboards.TopupCb.filter())
async def topup_decision(
    callback: CallbackQuery, callback_data: keyboards.TopupCb, db: Database, actor: ActorContext
) -> None:
    topup_id = parse_uuid(callback_data.tid)
    if topup_id is None:
        raise NotFoundError("Rechargement introuvable")
    async with db.tenant(actor.organization_id) as session:
        if callback_data.op == "no":
            await resellers.reject_topup(session, actor, topup_id, reason="Refusé depuis Telegram")
            view = await resellers.get_topup(session, actor, topup_id)
            await _edit_or_answer(callback, "✖ Refusé\n" + texts.topup_line(view))
            return
        view = await resellers.get_topup(session, actor, topup_id)
        confirmation = await resellers.preview_topup(
            session, actor, topup_id, ResellerAction.TOPUP_APPROVE
        )
    await _edit_or_answer(
        callback,
        "<b>Valider ce paiement ?</b>\n" + texts.topup_line(view) + "\n" + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


# ------------------------------------------------------------ suspension, prêt


@routes.message(Suspend.reason, F.text)
async def suspend_reason(
    message: Message, state: FSMContext, db: Database, actor: ActorContext
) -> None:
    data = await state.get_data()
    await state.clear()
    reason = (message.text or "").strip()[:120]
    reseller_id = uuid.UUID(data["rid"])
    async with db.tenant(actor.organization_id) as session:
        view = await resellers.wallet(session, actor, reseller_id)
        confirmation = await resellers.preview(
            session, actor, ResellerAction.SUSPEND, reseller_id, reason=reason
        )
    await message.answer(
        f"<b>Suspendre {texts.esc(view.code)} ?</b>\nMotif : {texts.esc(reason)}\n"
        "Il ne pourra plus acheter ; son historique est conservé.\n" + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


@routes.message(Credit.amount, F.text)
async def credit_amount(
    message: Message, state: FSMContext, db: Database, actor: ActorContext
) -> None:
    raw = (message.text or "").strip()
    limit = 0 if raw == "0" else texts.parse_amount(raw)
    if limit is None:
        await message.answer(texts.BAD_AMOUNT)
        return
    data = await state.get_data()
    await state.clear()
    reseller_id = uuid.UUID(data["rid"])
    async with db.tenant(actor.organization_id) as session:
        view = await resellers.wallet(session, actor, reseller_id)
        confirmation = await resellers.preview(
            session, actor, ResellerAction.CREDIT_LIMIT, reseller_id, limit_minor=limit
        )
    await message.answer(
        f"<b>Prêt de {texts.esc(view.code)}</b>\n"
        f"Plafond actuel : {texts.fcfa(view.credit_limit_minor)}\n"
        f"Nouveau plafond : <b>{texts.fcfa(limit)}</b>\n"
        "Le revendeur pourra acheter jusqu'à ce montant sans avoir payé.\n" + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


# ------------------------------------------------------------- double validation


@routes.message(Command("approvals"))
async def list_approvals(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        items = await approvals.pending_approvals(session, actor)
    if not items:
        await message.answer("Aucune validation ne vous attend.")
        return
    for item in items:
        await message.answer(
            f"<b>{ACTION_LABELS.get(item.action, item.action)}</b>"
            f" — {texts.fcfa(item.amount_minor or 0)}\n{texts.esc(item.reason)}",
            reply_markup=keyboards.approval_decision(item.id),
        )


@routes.callback_query(keyboards.ApprovalCb.filter())
async def approval_decision(
    callback: CallbackQuery, callback_data: keyboards.ApprovalCb, db: Database, actor: ActorContext
) -> None:
    approval_id = parse_uuid(callback_data.aid)
    if approval_id is None:
        raise NotFoundError("Demande introuvable")
    async with db.tenant(actor.organization_id) as session:
        request = await approvals.get_approval(session, actor, approval_id)
        if callback_data.op == "no":
            await approvals.decide_approval(session, actor, approval_id, approve=False)
            await _edit_or_answer(callback, "✖ Demande refusée.")
            return
        confirmation = await confirmations.request_confirmation(
            session,
            actor,
            APPROVE_ACTION,
            {"approval_id": str(approval_id)},
            ttl=timedelta(minutes=5),
        )
    label = ACTION_LABELS.get(request.action, request.action)
    extra = " Le compte sera crédité aussitôt." if request.action == "resellers.topup" else ""
    await _edit_or_answer(
        callback,
        f"<b>Approuver : {label} — {texts.fcfa(request.amount_minor or 0)} ?</b>\n"
        f"{texts.esc(request.reason)}\n{extra}\n{texts.CONFIRM_HINT}",
        reply_markup=keyboards.confirm(confirmation.id),
    )


@routes.message(Command("commission_rules"))
async def commission_rules(message: Message) -> None:
    await message.answer(texts.COMING_SOON)
