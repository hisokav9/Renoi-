"""Commandes du revendeur : solde, historique, déclaration de paiement (spécification §1.8)."""

from __future__ import annotations

from datetime import timedelta

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

from mikrozone.bot import keyboards, texts
from mikrozone.bot.routing import Routes
from mikrozone.infra.db import Database
from mikrozone.modules.organizations import confirmations
from mikrozone.modules.resellers import service as resellers
from mikrozone.tenancy import ActorContext

routes = Routes("reseller", require_actor=True)

DECLARE_ACTION = "bot.topup_declare"


class Pay(StatesGroup):
    amount = State()
    reference = State()


@routes.message(Command("balance"))
async def balance(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        reseller = await resellers.reseller_for_member(session, actor)
        if reseller is None:
            await message.answer(texts.RESELLERS_ONLY)
            return
        view = await resellers.wallet(session, actor, reseller.id)
    await message.answer(
        texts.wallet(view, title=f"<b>Mon portefeuille</b> ({texts.esc(view.code)})")
    )


@routes.message(Command("history"))
async def history(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        reseller = await resellers.reseller_for_member(session, actor)
        if reseller is None:
            await message.answer(texts.RESELLERS_ONLY)
            return
        lines = await resellers.statement(session, actor, reseller.id, limit=10)
    await message.answer(texts.statement(lines))


@routes.message(Command("pay"))
async def pay(message: Message, state: FSMContext, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        reseller = await resellers.reseller_for_member(session, actor)
    if reseller is None:
        await message.answer(texts.RESELLERS_ONLY)
        return
    await state.set_state(Pay.amount)
    await state.update_data(rid=str(reseller.id))
    await message.answer("Quel montant avez-vous payé ? " + texts.ASK_AMOUNT)


@routes.message(Pay.amount, F.text)
async def pay_amount(message: Message, state: FSMContext) -> None:
    amount = texts.parse_amount(message.text or "")
    if amount is None:
        await message.answer(texts.BAD_AMOUNT)
        return
    await state.update_data(amount=amount)
    await state.set_state(Pay.reference)
    await message.answer(texts.ASK_REFERENCE)


@routes.message(Pay.reference, F.text)
async def pay_reference(
    message: Message, state: FSMContext, db: Database, actor: ActorContext
) -> None:
    reference = (message.text or "").strip()[:80]
    data = await state.get_data()
    await state.clear()
    payload = {"reseller_id": data["rid"], "amount_minor": data["amount"], "reference": reference}
    async with db.tenant(actor.organization_id) as session:
        confirmation = await confirmations.request_confirmation(
            session, actor, DECLARE_ACTION, payload, ttl=timedelta(minutes=5)
        )
    await message.answer(
        "<b>Déclaration de paiement</b>\n"
        f"Montant : {texts.fcfa(data['amount'])}\n"
        f"Référence : <code>{texts.esc(reference)}</code>\n"
        "Votre gestionnaire devra la valider avant que votre solde soit crédité.\n"
        + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


@routes.message(Command("packages", "buy_lot", "my_vouchers", "my_sales", "my_report"))
async def coming_soon(message: Message) -> None:
    await message.answer(texts.COMING_SOON)
