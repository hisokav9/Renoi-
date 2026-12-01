"""Commandes des tickets (lot 3) : zones, forfaits, lots, PDF, ventes, commissions.

Même parcours que pour le reste du bot : saisie guidée → récapitulatif → « Confirmer ». Les
droits sont vérifiés par les services ; un bouton ne porte qu'un identifiant. Les codes ne
circulent que dans des PDF protégés (ni transfert ni enregistrement) et, pour une vente au
comptoir, dans la réponse au vendeur.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.bot import keyboards, texts
from mikrozone.bot.handlers.common import Executor, parse_uuid
from mikrozone.bot.routing import Routes
from mikrozone.core.errors import NotFoundError
from mikrozone.core.units import parse_duration
from mikrozone.infra.db import Database
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.types import check_rate_limit
from mikrozone.modules.hotspot import service as hotspot
from mikrozone.modules.network import service as network
from mikrozone.modules.organizations import confirmations
from mikrozone.modules.resellers import commissions, prices
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.resellers.commissions import RuleType
from mikrozone.modules.sales import service as sales
from mikrozone.modules.vouchers import printing
from mikrozone.modules.vouchers import service as vouchers
from mikrozone.tenancy import ActorContext, Permission

routes = Routes("tickets", require_actor=True)

OFFER_ACTION = "bot.offer_add"
TTL = timedelta(minutes=5)
NO = {"non", "no", "aucun", "aucune", "-", "0"}


class ZoneAdd(StatesGroup):
    name = State()


class OfferAdd(StatesGroup):
    name = State()
    price = State()
    duration = State()
    rate = State()
    wholesale = State()


class Quantity(StatesGroup):
    stock = State()
    lot = State()


class Declare(StatesGroup):
    code = State()


class CommissionValue(StatesGroup):
    value = State()


async def _edit(callback: CallbackQuery, text: str, **kwargs: Any) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_text(text, **kwargs)


def _uuid(value: str) -> uuid.UUID:
    parsed = parse_uuid(value)
    if parsed is None:
        raise NotFoundError("Élément introuvable")
    return parsed


# ----------------------------------------------------------------- zones, forfaits


@routes.message(Command("zones", "offers"))
async def list_zones(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        zones = await network.list_hotspots(session, actor)
        offers = await hotspot.list_offers(session, actor)
    await message.answer(texts.zones_and_offers(zones, offers))


@routes.message(Command("zone_add"))
async def zone_add(message: Message, state: FSMContext, actor: ActorContext) -> None:
    actor.require(Permission.NETWORK_APPROVE)
    await state.set_state(ZoneAdd.name)
    await message.answer("Nom de la nouvelle zone ? (ex. « Quartier Plateau »)")


@routes.message(ZoneAdd.name, F.text)
async def zone_name(message: Message, state: FSMContext, db: Database, actor: ActorContext) -> None:
    await state.clear()
    async with db.tenant(actor.organization_id) as session:
        zone = await network.add_zone(session, actor, name=message.text or "")
    await message.answer(
        f"✅ Zone « {texts.esc(zone.name)} » créée.\n"
        "Tant que votre vrai routeur n'est pas relié (prochaine étape du projet), les tickets "
        "sont installés sur un routeur simulé.\nAjoutez maintenant un forfait : /offer_add"
    )


async def _ask_offer_name(state: FSMContext, hotspot_id: uuid.UUID) -> str:
    await state.set_state(OfferAdd.name)
    await state.update_data(hid=str(hotspot_id))
    return "Nom du forfait ? (ex. « 1 heure », « Journée »)"


@routes.message(Command("offer_add"))
async def offer_add(message: Message, state: FSMContext, db: Database, actor: ActorContext) -> None:
    actor.require(Permission.OFFERS_MANAGE)
    async with db.tenant(actor.organization_id) as session:
        zones = await network.list_hotspots(session, actor)
    if not zones:
        await message.answer("Créez d'abord une zone : /zone_add")
    elif len(zones) == 1:
        await message.answer(await _ask_offer_name(state, zones[0].id))
    else:
        await message.answer(
            "Pour quelle zone ?",
            reply_markup=keyboards.zones("offer", ((z.id, z.name) for z in zones)),
        )


@routes.callback_query(keyboards.ZonePick.filter(F.purpose == "offer"))
async def offer_zone(
    callback: CallbackQuery, callback_data: keyboards.ZonePick, state: FSMContext
) -> None:
    await _edit(callback, await _ask_offer_name(state, _uuid(callback_data.hid)))


@routes.message(OfferAdd.name, F.text)
async def offer_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not 1 <= len(name) <= 40:
        await message.answer("Nom trop long (40 caractères au plus).")
        return
    await state.update_data(name=name)
    await state.set_state(OfferAdd.price)
    await message.answer("Prix de vente au client ? " + texts.ASK_AMOUNT)


@routes.message(OfferAdd.price, F.text)
async def offer_price(message: Message, state: FSMContext) -> None:
    amount = texts.parse_amount(message.text or "")
    if amount is None:
        await message.answer(texts.BAD_AMOUNT)
        return
    await state.update_data(price=amount)
    await state.set_state(OfferAdd.duration)
    await message.answer("Temps de connexion ? (ex. 30min, 1h, 24h, 7j)")


@routes.message(OfferAdd.duration, F.text)
async def offer_duration(message: Message, state: FSMContext) -> None:
    seconds = parse_duration(message.text or "")
    if seconds is None:
        await message.answer("Durée non comprise. Exemples : 30min, 1h, 24h, 7j.")
        return
    await state.update_data(uptime=seconds)
    await state.set_state(OfferAdd.rate)
    await message.answer("Débit maximum par client ? (ex. 2M, ou 1M/4M) — ou « non »")


@routes.message(OfferAdd.rate, F.text)
async def offer_rate(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    rate = None if value.lower() in NO else value.replace(" ", "")
    try:
        check_rate_limit(rate)
    except ValueError:
        await message.answer("Débit non compris. Exemples : 2M, 512k/2M — ou « non ».")
        return
    await state.update_data(rate=rate)
    await state.set_state(OfferAdd.wholesale)
    await message.answer(
        "Prix pour les revendeurs (prix de gros) ? " + texts.ASK_AMOUNT + "\n"
        "Répondez « non » si les revendeurs ne vendent pas ce forfait."
    )


@routes.message(OfferAdd.wholesale, F.text)
async def offer_wholesale(
    message: Message, state: FSMContext, db: Database, actor: ActorContext
) -> None:
    value = (message.text or "").strip()
    data = await state.get_data()
    wholesale = None if value.lower() in NO else texts.parse_amount(value)
    if value.lower() not in NO and (wholesale is None or wholesale > data["price"]):
        await message.answer(
            f"Prix de gros invalide : un nombre jusqu'à {texts.fcfa(data['price'])}, ou « non »."
        )
        return
    await state.clear()
    payload = {
        "hotspot_id": data["hid"],
        "name": data["name"],
        "price_minor": data["price"],
        "uptime_limit_s": data["uptime"],
        "rate_limit": data["rate"],
        "wholesale_minor": wholesale,
    }
    async with db.tenant(actor.organization_id) as session:
        confirmation = await confirmations.request_confirmation(
            session, actor, OFFER_ACTION, payload, ttl=TTL
        )
    offer_text = texts.offer_draft(data["name"], data["price"], data["uptime"], data["rate"])
    resale = (
        f"Prix revendeur : {texts.fcfa(wholesale)}"
        if wholesale is not None
        else "Non proposé aux revendeurs"
    )
    await message.answer(
        f"<b>Nouveau forfait</b>\n{offer_text}\n{resale}\n{texts.CONFIRM_HINT}",
        reply_markup=keyboards.confirm(confirmation.id),
    )


async def _offer_add(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], vault: SecretVault
) -> str:
    await confirmations.consume_confirmation(s, a, cid, OFFER_ACTION, p)
    offer = await hotspot.create_offer(
        s,
        a,
        hotspot_id=uuid.UUID(p["hotspot_id"]),
        name=p["name"],
        price_minor=p["price_minor"],
        uptime_limit_s=p["uptime_limit_s"],
        rate_limit=p["rate_limit"],
    )
    if p["wholesale_minor"] is not None:
        await prices.set_price(
            s, a, offer.id, wholesale_minor=p["wholesale_minor"], retail_minor=p["price_minor"]
        )
    return (
        f"✅ Forfait « {texts.esc(offer.name)} » créé.\n"
        "Générez des tickets pour le comptoir avec /vouchers ; les revendeurs le voient dans "
        "/packages."
    )


# ------------------------------------------------------------ stock et impression


@routes.message(Command("vouchers"))
async def vouchers_menu(message: Message, db: Database, actor: ActorContext) -> None:
    actor.require(Permission.VOUCHERS_GENERATE)
    async with db.tenant(actor.organization_id) as session:
        stock = await vouchers.stock(session, actor)
        batches = await vouchers.list_batches(session, actor, limit=5)
    ready = [b for b in batches if b.status in ("assigned", "completed")]
    await message.answer(
        texts.stock(stock) + "\n\n" + texts.batches(batches),
        reply_markup=keyboards.with_menu(
            keyboards.batch_pdfs((b.id, texts.batch_button(b)) for b in ready),
            [("stock", "➕ Générer un lot de tickets")],
        ),
    )


@routes.callback_query(keyboards.TicketMenu.filter(F.op == "stock"))
async def stock_pick_offer(callback: CallbackQuery, db: Database, actor: ActorContext) -> None:
    actor.require(Permission.VOUCHERS_GENERATE)
    async with db.tenant(actor.organization_id) as session:
        offers = await hotspot.list_offers(session, actor)
    if not offers:
        await _edit(callback, "Aucun forfait. Créez-en un avec /offer_add.")
        return
    await _edit(
        callback,
        "Tickets de quel forfait ?",
        reply_markup=keyboards.offers("stock", ((o.id, texts.offer_label(o)) for o in offers)),
    )


@routes.callback_query(keyboards.OfferPick.filter(F.purpose == "stock"))
async def stock_quantity_ask(
    callback: CallbackQuery, callback_data: keyboards.OfferPick, state: FSMContext
) -> None:
    await state.set_state(Quantity.stock)
    await state.update_data(oid=str(_uuid(callback_data.oid)))
    await _edit(callback, f"Combien de tickets ? (1 à {vouchers.MAX_STOCK_QUANTITY})")


@routes.message(Quantity.stock, F.text)
async def stock_quantity(
    message: Message, state: FSMContext, db: Database, actor: ActorContext
) -> None:
    quantity = texts.parse_amount(message.text or "")
    if quantity is None or quantity > vouchers.MAX_STOCK_QUANTITY:
        await message.answer(f"Indiquez un nombre entre 1 et {vouchers.MAX_STOCK_QUANTITY}.")
        return
    offer_id = uuid.UUID((await state.get_data())["oid"])
    await state.clear()
    async with db.tenant(actor.organization_id) as session:
        confirmation, offer = await vouchers.preview_stock(
            session, actor, offer_id=offer_id, quantity=quantity
        )
    await message.answer(
        f"<b>Lot de {quantity} tickets</b>\n{texts.offer_line(offer)}\n"
        f"Zone : {texts.esc(offer.hotspot_name)}\n"
        "Chaque ticket ne devient une vente que lorsqu'il est vendu (/sell).\n"
        + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


async def _generate_stock(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], vault: SecretVault
) -> str:
    batch = await vouchers.generate_stock(
        s,
        a,
        offer_id=uuid.UUID(p["offer_id"]),
        quantity=p["quantity"],
        confirmation_id=cid,
        vault=vault,
    )
    return (
        f"⏳ Lot de {batch.quantity} tickets en cours d'installation sur le routeur.\n"
        "Vous recevrez le PDF à imprimer dans un instant."
    )


@routes.callback_query(keyboards.BatchPdf.filter())
async def batch_pdf(
    callback: CallbackQuery,
    callback_data: keyboards.BatchPdf,
    db: Database,
    actor: ActorContext,
    vault: SecretVault,
) -> None:
    fmt: printing.Format = "pdf_thermal_58" if callback_data.fmt == "58" else "pdf_a4"
    async with db.tenant(actor.organization_id) as session:
        printable = await vouchers.printable_batch(
            session, actor, _uuid(callback_data.bid), vault=vault, fmt=fmt
        )
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.answer_document(
            BufferedInputFile(printing.render(printable, fmt), printing.filename(printable, fmt)),
            caption=f"{len(printable.codes)} tickets {printable.batch.offer_name}",
            protect_content=True,
        )


# ------------------------------------------------------------- vente au comptoir


@routes.message(Command("sell"))
async def sell(message: Message, db: Database, actor: ActorContext) -> None:
    actor.require(Permission.SALES_RECORD_COUNTER)
    async with db.tenant(actor.organization_id) as session:
        lines = [s for s in await vouchers.stock(session, actor) if s.available]
    if not lines:
        await message.answer("Aucun ticket en stock. Générez un lot avec /vouchers.")
        return
    await message.answer(
        "Quel forfait vendez-vous ?",
        reply_markup=keyboards.offers(
            "sell",
            (
                (s.offer_id, f"{s.offer_name} — {texts.fcfa(s.price_minor)} ({s.available})")
                for s in lines
            ),
        ),
    )


@routes.callback_query(keyboards.OfferPick.filter(F.purpose == "sell"))
async def sell_offer(
    callback: CallbackQuery, callback_data: keyboards.OfferPick, db: Database, actor: ActorContext
) -> None:
    async with db.tenant(actor.organization_id) as session:
        confirmation, offer = await sales.preview_counter_sale(
            session, actor, offer_id=_uuid(callback_data.oid)
        )
    await _edit(
        callback,
        f"<b>Vente au comptoir</b>\n{texts.offer_line(offer)}\n"
        f"Encaissé : <b>{texts.fcfa(offer.price_minor)}</b>\n" + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


async def _sell(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], vault: SecretVault
) -> str:
    sale = await sales.sell_counter(
        s, a, offer_id=uuid.UUID(p["offer_id"]), confirmation_id=cid, vault=vault
    )
    return (
        f"✅ Vente enregistrée : {texts.fcfa(sale.sale.amount_minor)}.\n"
        f"Code à remettre au client : <code>{texts.esc(sale.code)}</code>\n"
        "(identifiant et mot de passe sur la page de connexion)"
    )


# ------------------------------------------------------------------- revendeurs


@routes.message(Command("packages"))
async def packages(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        items = await vouchers.lot_catalogue(session, actor)
    await message.answer(texts.catalogue(items))


@routes.message(Command("buy_lot"))
async def buy_lot(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        items = await vouchers.lot_catalogue(session, actor)
    if not items:
        await message.answer(texts.catalogue(items))
        return
    await message.answer(
        "Quel forfait ? (prix revendeur par ticket)",
        reply_markup=keyboards.offers(
            "buy",
            (
                (i.offer.id, texts.offer_label(i.offer, price_minor=i.wholesale_minor))
                for i in items
            ),
        ),
    )


@routes.callback_query(keyboards.OfferPick.filter(F.purpose == "buy"))
async def buy_quantity_ask(
    callback: CallbackQuery, callback_data: keyboards.OfferPick, state: FSMContext
) -> None:
    await state.set_state(Quantity.lot)
    await state.update_data(oid=str(_uuid(callback_data.oid)))
    await _edit(callback, "Combien de tickets ?")


@routes.message(Quantity.lot, F.text)
async def buy_quantity(
    message: Message, state: FSMContext, db: Database, actor: ActorContext
) -> None:
    quantity = texts.parse_amount(message.text or "")
    if quantity is None or quantity > 5000:
        await message.answer("Indiquez un nombre de tickets (ex. 50).")
        return
    offer_id = uuid.UUID((await state.get_data())["oid"])
    await state.clear()
    async with db.tenant(actor.organization_id) as session:
        confirmation, quote = await vouchers.preview_buy_lot(
            session, actor, offer_id=offer_id, quantity=quantity
        )
    await message.answer(texts.lot_quote(quote), reply_markup=keyboards.confirm(confirmation.id))


async def _buy_lot(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], vault: SecretVault
) -> str:
    batch = await vouchers.buy_lot(
        s,
        a,
        offer_id=uuid.UUID(p["offer_id"]),
        quantity=p["quantity"],
        confirmation_id=cid,
        vault=vault,
    )
    return (
        f"⏳ Achat enregistré : {texts.fcfa(batch.total_amount_minor)} bloqués sur votre solde.\n"
        "Vos tickets sont en cours d'installation ; le PDF arrive dans un instant. "
        "En cas d'échec, le montant vous est rendu automatiquement."
    )


@routes.message(Command("my_vouchers"))
async def my_vouchers(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        if await resellers.reseller_for_member(session, actor) is None:
            await message.answer(texts.RESELLERS_ONLY)
            return
        mine = await vouchers.reseller_stock(session, actor)
        batches = await vouchers.list_batches(session, actor, limit=5)
    lines = [f"• {texts.esc(s.offer_name)} : {s.available} disponibles" for s in mine]
    ready = [b for b in batches if b.status in ("assigned", "completed")]
    await message.answer(
        "<b>Mes tickets</b>\n"
        + ("\n".join(lines) if lines else "Aucun ticket. Achetez un lot avec /buy_lot.")
        + "\n\n"
        + texts.batches(batches),
        reply_markup=keyboards.batch_pdfs((b.id, texts.batch_button(b)) for b in ready)
        if ready
        else None,
    )


@routes.message(Command("my_sales"))
async def my_sales(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        if await resellers.reseller_for_member(session, actor) is None:
            await message.answer(texts.RESELLERS_ONLY)
            return
        summary = await sales.reseller_summary(session, actor)
    await message.answer(
        f"<b>Mes ventes</b>\nVentes déclarées : {summary.count} "
        f"({texts.fcfa(summary.amount_minor)})\n"
        f"Commissions reçues : {texts.fcfa(summary.commission_minor)}\n\n"
        "Déclarez chaque ticket vendu : la commission s'ajoute aussitôt à votre solde.",
        reply_markup=keyboards.menu([("declare", "🧾 Déclarer une vente")]),
    )


@routes.callback_query(keyboards.TicketMenu.filter(F.op == "declare"))
async def declare_ask(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Declare.code)
    await _edit(callback, "Code du ticket vendu ? (8 caractères, ex. KM4T7QXA)")


@routes.message(Declare.code, F.text)
async def declare_code(
    message: Message, state: FSMContext, db: Database, actor: ActorContext, vault: SecretVault
) -> None:
    await state.clear()
    async with db.tenant(actor.organization_id) as session:
        confirmation, offer, amount = await sales.preview_declared_sale(
            session, actor, code=message.text or "", vault=vault
        )
    await message.answer(
        f"<b>Vente du ticket {texts.esc(offer.name)}</b>\n"
        f"Prix de vente : {texts.fcfa(amount)}\n" + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


async def _declare_sale(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], vault: SecretVault
) -> str:
    declared = await sales.declare_reseller_sale(
        s, a, voucher_id=uuid.UUID(p["voucher_id"]), confirmation_id=cid
    )
    extra = (
        f"\nCommission ajoutée à votre solde : {texts.fcfa(declared.commission_minor)}"
        if declared.commission_minor
        else ""
    )
    return f"✅ Vente enregistrée ({texts.fcfa(declared.sale.amount_minor)}).{extra}"


@routes.message(Command("my_report"))
async def my_report(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        if await resellers.reseller_for_member(session, actor) is None:
            await message.answer(texts.RESELLERS_ONLY)
            return
        view = await resellers.wallet_for_member(session, actor)
        mine = await vouchers.reseller_stock(session, actor)
        summary = await sales.reseller_summary(session, actor)
    await message.answer(texts.reseller_report(view, mine, summary))


# ------------------------------------------------------------------- commissions


@routes.message(Command("commission_rules"))
async def commission_rules(message: Message, db: Database, actor: ActorContext) -> None:
    async with db.tenant(actor.organization_id) as session:
        items = await commissions.list_rules(session, actor)
    await message.answer(
        texts.rules(items),
        reply_markup=keyboards.menu(
            [("rule_all", "➕ Pour tous les revendeurs"), ("rule_one", "➕ Pour un revendeur")]
        ),
    )


ASK_COMMISSION = (
    "Commission par ticket vendu ?\n« 50 » = 50 FCFA par ticket ; « 10% » = 10 % du prix ; "
    "« 0 » = aucune."
)


@routes.callback_query(keyboards.TicketMenu.filter(F.op == "rule_all"))
async def rule_all(callback: CallbackQuery, state: FSMContext, actor: ActorContext) -> None:
    actor.require(Permission.COMMISSIONS_MANAGE)
    await state.set_state(CommissionValue.value)
    await state.update_data(rid=None)
    await _edit(callback, ASK_COMMISSION)


@routes.callback_query(keyboards.TicketMenu.filter(F.op == "rule_one"))
async def rule_one(callback: CallbackQuery, db: Database, actor: ActorContext) -> None:
    actor.require(Permission.COMMISSIONS_MANAGE)
    async with db.tenant(actor.organization_id) as session:
        items = [r for r in await resellers.list_resellers(session, actor) if r.status != "closed"]
    if not items:
        await _edit(callback, "Aucun revendeur.")
        return
    await _edit(
        callback,
        "Pour quel revendeur ?",
        reply_markup=keyboards.resellers(
            "commission", ((r.id, f"{r.code} · {r.display_name}") for r in items)
        ),
    )


@routes.callback_query(keyboards.ResellerPick.filter(F.purpose == "commission"))
async def rule_reseller(
    callback: CallbackQuery, callback_data: keyboards.ResellerPick, state: FSMContext
) -> None:
    await state.set_state(CommissionValue.value)
    await state.update_data(rid=str(_uuid(callback_data.rid)))
    await _edit(callback, ASK_COMMISSION)


@routes.message(CommissionValue.value, F.text)
async def rule_value(
    message: Message, state: FSMContext, db: Database, actor: ActorContext
) -> None:
    parsed = texts.parse_commission(message.text or "")
    if parsed is None:
        await message.answer("Valeur non comprise. " + ASK_COMMISSION)
        return
    rid = (await state.get_data()).get("rid")
    await state.clear()
    rule_type, value = RuleType(parsed[0]), parsed[1]
    reseller_id = uuid.UUID(rid) if rid else None
    async with db.tenant(actor.organization_id) as session:
        who = "tous les revendeurs"
        if reseller_id is not None:
            contact = await resellers.reseller_contact(session, actor, reseller_id)
            who = f"{contact.code} {contact.display_name}"
        confirmation = await commissions.preview_rule(
            session, actor, rule_type=rule_type, rule_value=value, reseller_id=reseller_id
        )
    shown = (
        f"{texts.fcfa(value)} par ticket"
        if rule_type is RuleType.FIXED
        else f"{value / 100:g} % du prix de vente"
    )
    await message.answer(
        f"<b>Commission pour {texts.esc(who)}</b>\n{shown}, à chaque vente déclarée.\n"
        "Elle s'ajoute au solde du revendeur.\n" + texts.CONFIRM_HINT,
        reply_markup=keyboards.confirm(confirmation.id),
    )


async def _set_rule(
    s: AsyncSession, a: ActorContext, cid: uuid.UUID, p: dict[str, Any], vault: SecretVault
) -> str:
    await commissions.set_rule(
        s,
        a,
        confirmation_id=cid,
        rule_type=RuleType(p["rule_type"]),
        rule_value=p["rule_value"],
        reseller_id=uuid.UUID(p["reseller_id"]) if p["reseller_id"] else None,
        offer_id=uuid.UUID(p["offer_id"]) if p["offer_id"] else None,
        hotspot_id=uuid.UUID(p["hotspot_id"]) if p["hotspot_id"] else None,
        trigger=commissions.Trigger(p["trigger"]),
    )
    return "✅ Règle de commission enregistrée (/commission_rules pour la liste)."


EXECUTORS: dict[str, Executor] = {
    OFFER_ACTION: _offer_add,
    vouchers.STOCK_ACTION: _generate_stock,
    vouchers.BUY_LOT_ACTION: _buy_lot,
    sales.COUNTER_ACTION: _sell,
    sales.DECLARE_ACTION: _declare_sale,
    commissions.SET_RULE_ACTION: _set_rule,
}
