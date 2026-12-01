"""Bot Telegram de bout en bout, sur un faux Telegram : chaque message envoyé par le bot est
enregistré ; les services et la base sont réels (PostgreSQL, Redis)."""

from __future__ import annotations

import itertools
import re
import secrets
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import TelegramMethod
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import select

from mikrozone.bot import notifications, texts
from mikrozone.bot.factory import TelegramRuntime, create_bot, create_dispatcher
from mikrozone.bot.session import HttpxSession
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import Event, OutboxEvent
from mikrozone.infra.secrets import SecretVault
from mikrozone.main import create_app
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.mikrotik.fake import FakeRouterGateway
from mikrozone.modules.organizations import service as organizations
from mikrozone.modules.resellers import service as resellers
from mikrozone.tenancy import Permission, Role
from tests.conftest import REDIS_URL, Deps, drain, make_settings, new_slug, new_telegram_id

pytestmark = pytest.mark.integration

BOT_USERNAME = "mikrozone_test_bot"
F = texts.fcfa
_update_ids = itertools.count(secrets.randbelow(10**9) + 10**9)


@dataclass
class Sent:
    chat_id: int
    text: str
    markup: InlineKeyboardMarkup | None

    def button(self, label: str) -> str:
        assert self.markup is not None, self.text
        for row in self.markup.inline_keyboard:
            for b in row:
                if label in b.text and b.callback_data:
                    return b.callback_data
        raise AssertionError(f"bouton « {label} » absent de : {self.text}")


class FakeTelegram(BaseSession):
    """Remplace l'API Bot : enregistre les appels et renvoie des réponses plausibles."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []
        self._ids = itertools.count(5000)

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        self.calls.append(method)
        name = method.__api_method__
        if name == "getMe":
            return User(id=1, is_bot=True, first_name="Mikrozone", username=BOT_USERNAME)
        if name in ("sendMessage", "editMessageText"):
            return Message(
                message_id=next(self._ids),
                date=datetime.now(UTC),
                chat=Chat(id=getattr(method, "chat_id", None) or 0, type="private"),
                text=method.text,  # type: ignore[attr-defined]
            )
        return True

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        yield b""

    async def close(self) -> None:
        return None


@dataclass
class FakeNotifier:
    sent: list[tuple[int, str, InlineKeyboardMarkup | None]] = field(default_factory=list)
    documents: list[tuple[int, str, bytes]] = field(default_factory=list)

    async def send(
        self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup | None = None
    ) -> None:
        self.sent.append((chat_id, text, keyboard))

    async def send_document(
        self, chat_id: int, filename: str, content: bytes, caption: str | None = None
    ) -> None:
        self.documents.append((chat_id, filename, content))

    def to(self, chat_id: int) -> list[Sent]:
        return [Sent(c, t, k) for c, t, k in self.sent if c == chat_id]


class Telegram:
    def __init__(self, dispatcher: Dispatcher, bot: Bot, fake: FakeTelegram) -> None:
        self.dispatcher, self.bot, self.fake = dispatcher, bot, fake

    def _sent_since(self, start: int) -> list[Sent]:
        out = []
        for call in self.fake.calls[start:]:
            if call.__api_method__ in ("sendMessage", "editMessageText"):
                out.append(Sent(getattr(call, "chat_id", 0) or 0, call.text, call.reply_markup))  # type: ignore[attr-defined]
            elif call.__api_method__ == "sendDocument":
                # Les fichiers de codes partent toujours en contenu protégé.
                assert call.protect_content is True  # type: ignore[attr-defined]
                name = call.document.filename  # type: ignore[attr-defined]
                out.append(Sent(call.chat_id, f"📎 {name}", None))  # type: ignore[attr-defined]
        return out

    def _user(self, user_id: int) -> User:
        return User(id=user_id, is_bot=False, first_name="Test", language_code="fr")

    async def feed(self, update: Update) -> list[Sent]:
        start = len(self.fake.calls)
        await self.dispatcher.feed_update(self.bot, update)
        return self._sent_since(start)

    def message_update(self, user_id: int, text: str) -> Update:
        return Update(
            update_id=next(_update_ids),
            message=Message(
                message_id=next(_update_ids) % 1_000_000,
                date=datetime.now(UTC),
                chat=Chat(id=user_id, type="private"),
                from_user=self._user(user_id),
                text=text,
            ),
        )

    async def say(self, user_id: int, text: str) -> list[Sent]:
        return await self.feed(self.message_update(user_id, text))

    async def click(self, user_id: int, data: str) -> list[Sent]:
        return await self.feed(
            Update(
                update_id=next(_update_ids),
                callback_query=CallbackQuery(
                    id=str(next(_update_ids)),
                    from_user=self._user(user_id),
                    chat_instance="ci",
                    data=data,
                    message=Message(
                        message_id=1,
                        date=datetime.now(UTC),
                        chat=Chat(id=user_id, type="private"),
                        text="…",
                    ),
                ),
            )
        )


def _bot_settings(**overrides: Any) -> Any:
    return make_settings(
        telegram_bot_token=SecretStr("123456:TEST-TOKEN"),
        telegram_bot_username=BOT_USERNAME,
        telegram_webhook_secret=SecretStr("webhook-secret"),
        **overrides,
    )


@pytest.fixture
async def redis() -> AsyncGenerator[Redis, None]:
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
async def tg(db: Database, redis: Redis) -> Telegram:
    fake = FakeTelegram()
    settings = _bot_settings()
    bot = create_bot(settings, session=fake)
    dispatcher = create_dispatcher(
        db=db, redis=redis, settings=settings, bot_username=BOT_USERNAME, storage=MemoryStorage()
    )
    return Telegram(dispatcher, bot, fake)


async def _owner(
    db: Database, tg: Telegram, name: str = "Zone Wifi Niamey"
) -> tuple[uuid.UUID, int]:
    org_id, invitation = await organizations.bootstrap_organization_with_claim(
        db,
        name=name,
        slug=new_slug(),
        owner_display_name="Samir",
        ttl=timedelta(days=1),
        request_id="test",
    )
    owner_tg = new_telegram_id()
    replies = await tg.say(owner_tg, f"/start {invitation.token}")
    assert "propriétaire" in replies[-1].text
    return org_id, owner_tg


async def _events(db: Database, org_id: uuid.UUID, topic: str) -> list[Event]:
    async with db.system() as session:
        rows = (
            await session.execute(
                select(OutboxEvent)
                .where(OutboxEvent.organization_id == org_id, OutboxEvent.topic == topic)
                .order_by(OutboxEvent.id)
            )
        ).scalars()
        return [
            Event(
                r.id,
                r.organization_id,
                r.topic,
                r.aggregate_type,
                r.aggregate_id,
                r.payload,
                r.created_at,
            )
            for r in rows
        ]


async def _new_reseller(tg: Telegram, owner_tg: int, name: str = "Boutique Kalley") -> int:
    await tg.say(owner_tg, "/reseller_add")
    created = await tg.say(owner_tg, name)
    match = re.search(rf"https://t\.me/{BOT_USERNAME}\?start=([A-Za-z0-9_-]+)", created[-1].text)
    assert match, created[-1].text
    reseller_tg = new_telegram_id()
    welcome = await tg.say(reseller_tg, f"/start {match.group(1)}")
    assert "revendeur" in welcome[-1].text
    return reseller_tg


# ----------------------------------------------------------------------------- tests


async def test_owner_claims_the_organization_once(db: Database, tg: Telegram) -> None:
    org_id, invitation = await organizations.bootstrap_organization_with_claim(
        db,
        name="Zone Wifi Niamey",
        slug=new_slug(),
        owner_display_name="Samir",
        ttl=timedelta(days=1),
        request_id="test",
    )
    owner_tg = new_telegram_id()
    replies = await tg.say(owner_tg, f"/start {invitation.token}")
    assert "Bienvenue dans <b>Zone Wifi Niamey</b> en tant que propriétaire" in replies[0].text
    assert "/reseller_add" in (await tg.say(owner_tg, "/help"))[0].text
    intruder = await tg.say(new_telegram_id(), f"/start {invitation.token}")
    assert "Lien non valable" in intruder[0].text
    assert org_id


async def test_unlinked_user_is_guided(tg: Telegram) -> None:
    stranger = new_telegram_id()
    assert "n'est rattaché à aucune" in (await tg.say(stranger, "/balance"))[0].text
    assert "n'est rattaché à aucune" in (await tg.say(stranger, "/start"))[0].text
    assert "Je n'ai pas compris" in (await tg.say(stranger, "bonjour"))[0].text


async def test_reseller_declares_payment_owner_validates(db: Database, tg: Telegram) -> None:
    org_id, owner_tg = await _owner(db, tg)
    reseller_tg = await _new_reseller(tg, owner_tg)
    assert "Solde : <b>" + F(0) + "</b>" in (await tg.say(reseller_tg, "/balance"))[0].text

    await tg.say(reseller_tg, "/pay")
    assert "Montant invalide" in (await tg.say(reseller_tg, "dix mille"))[0].text
    await tg.say(reseller_tg, "10 000")
    recap = (await tg.say(reseller_tg, "AIRTEL-TX-123"))[0]
    assert F(10000) in recap.text
    done = await tg.click(reseller_tg, recap.button("Confirmer"))
    assert "Déclaration envoyée" in done[-1].text

    # Le worker prévient le propriétaire, avec les boutons de décision.
    notifier = FakeNotifier()
    for event in await _events(db, org_id, "reseller.topup_declared"):
        await notifications.topup_declared(db, notifier, event)
    alert = notifier.to(owner_tg)[0]
    assert "AIRTEL-TX-123" in alert.text
    recap = (await tg.click(owner_tg, alert.button("Valider")))[-1]
    credited = await tg.click(owner_tg, recap.button("Confirmer"))
    assert "Rechargement validé : +" + F(10000) in credited[-1].text

    for event in await _events(db, org_id, "reseller.topped_up"):
        await notifications.topped_up(db, notifier, event)
    assert "crédité de " + F(10000) in notifier.to(reseller_tg)[0].text
    balance = (await tg.say(reseller_tg, "/balance"))[0].text
    assert "Solde : <b>" + F(10000) + "</b>" in balance
    history = (await tg.say(reseller_tg, "/history"))[0].text
    assert "Rechargement : +" + F(10000) in history


async def test_owner_records_cash_and_can_cancel(db: Database, tg: Telegram) -> None:
    org_id, owner_tg = await _owner(db, tg)
    reseller_tg = await _new_reseller(tg, owner_tg)
    pick = (await tg.say(owner_tg, "/reseller_topup"))[0]
    await tg.click(owner_tg, pick.button("R-0001"))
    await tg.say(owner_tg, "5000")
    recap = (await tg.say(owner_tg, "espèces"))[0]
    assert "Annulé" not in recap.text
    assert texts_cancelled(await tg.click(owner_tg, recap.button("Annuler")))
    assert "Aucun paiement en attente" in (await tg.say(owner_tg, "/topups"))[0].text

    pick = (await tg.say(owner_tg, "/reseller_topup"))[0]
    await tg.click(owner_tg, pick.button("R-0001"))
    await tg.say(owner_tg, "5000")
    recap = (await tg.say(owner_tg, "reçu 0042"))[0]
    await tg.click(owner_tg, recap.button("Confirmer"))
    assert F(5000) in (await tg.say(reseller_tg, "/balance"))[0].text
    assert org_id


def texts_cancelled(replies: list[Sent]) -> bool:
    return any("Opération annulée" in r.text for r in replies)


async def test_suspension_and_credit_from_telegram(db: Database, tg: Telegram) -> None:
    _, owner_tg = await _owner(db, tg)
    reseller_tg = await _new_reseller(tg, owner_tg)

    pick = (await tg.say(owner_tg, "/reseller_credit"))[0]
    await tg.click(owner_tg, pick.button("R-0001"))
    recap = (await tg.say(owner_tg, "20000"))[0]
    assert "Nouveau plafond : <b>" + F(20000) + "</b>" in recap.text
    assert "Plafond de prêt fixé" in (await tg.click(owner_tg, recap.button("Confirmer")))[-1].text
    balance = (await tg.say(reseller_tg, "/balance"))[0].text
    assert "Disponible pour acheter : <b>" + F(20000) + "</b>" in balance

    pick = (await tg.say(owner_tg, "/reseller_suspend"))[0]
    await tg.click(owner_tg, pick.button("R-0001"))
    recap = (await tg.say(owner_tg, "Impayé"))[0]
    assert "suspendu" in (await tg.click(owner_tg, recap.button("Confirmer")))[-1].text
    assert "suspendu" in (await tg.say(reseller_tg, "/balance"))[0].text

    pick = (await tg.say(owner_tg, "/reseller_reactivate"))[0]
    assert "réactivé" in (await tg.click(owner_tg, pick.button("R-0001")))[-1].text


async def test_roles_are_enforced_server_side(db: Database, tg: Telegram) -> None:
    _, owner_tg = await _owner(db, tg)
    reseller_tg = await _new_reseller(tg, owner_tg)
    for command in ("/resellers", "/topups", "/reseller_add"):
        replies = await tg.say(reseller_tg, command)
        if command == "/reseller_add":  # la saisie est demandée, la création est refusée
            replies = await tg.say(reseller_tg, "Faux revendeur")
        assert "⛔" in replies[-1].text, command
    assert "réservée aux revendeurs" in (await tg.say(owner_tg, "/balance"))[0].text
    # Un bouton de confirmation appartient à son auteur.
    pick = (await tg.say(owner_tg, "/reseller_suspend"))[0]
    await tg.click(owner_tg, pick.button("R-0001"))
    recap = (await tg.say(owner_tg, "Test"))[0]
    stolen = await tg.click(reseller_tg, recap.button("Confirmer"))
    assert "Confirmation introuvable" in stolen[-1].text
    assert "suspendu" not in (await tg.say(reseller_tg, "/balance"))[0].text


async def test_second_person_approves_large_payment(db: Database, tg: Telegram) -> None:
    org_id, owner_tg = await _owner(db, tg)
    reseller_tg = await _new_reseller(tg, owner_tg)
    owner = await _actor(db, org_id, owner_tg)
    async with db.tenant(org_id) as session:
        invitation = await organizations.invite_member(
            session, owner, display_name="Gérant", role=Role.MANAGER, ttl=timedelta(hours=1)
        )
    manager_tg = new_telegram_id()
    await tg.say(manager_tg, f"/start {invitation.token}")
    async with db.tenant(org_id) as session:
        await organizations.grant_permission(
            session, owner, invitation.member_id, Permission.RESELLERS_TOPUP_APPROVE
        )
        await organizations.grant_permission(
            session, owner, invitation.member_id, Permission.RESELLERS_MANAGE
        )

    pick = (await tg.say(manager_tg, "/reseller_topup"))[0]
    await tg.click(manager_tg, pick.button("R-0001"))
    await tg.say(manager_tg, "100000")
    recap = (await tg.say(manager_tg, "Versement banque"))[0]
    waiting = await tg.click(manager_tg, recap.button("Confirmer"))
    assert "deuxième personne" in waiting[-1].text
    assert "Solde : <b>" + F(0) + "</b>" in (await tg.say(reseller_tg, "/balance"))[0].text

    notifier = FakeNotifier()
    for event in await _events(db, org_id, "approval.requested"):
        await notifications.approval_requested(db, notifier, event)
    assert notifier.to(manager_tg) == []  # le demandeur n'est pas sollicité
    alert = notifier.to(owner_tg)[0]
    recap = (await tg.click(owner_tg, alert.button("Approuver")))[-1]
    done = await tg.click(owner_tg, recap.button("Confirmer"))
    assert "Approuvé et crédité : +" + F(100000) in done[-1].text
    assert "Solde : <b>" + F(100000) + "</b>" in (await tg.say(reseller_tg, "/balance"))[0].text


async def _actor(db: Database, org_id: uuid.UUID, telegram_id: int) -> Any:
    async with db.tenant(org_id) as session:
        return await organizations.actor_for_telegram(
            session, org_id, telegram_id, channel="telegram", request_id="test"
        )


async def test_duplicates_and_flooding(db: Database, redis: Redis) -> None:
    fake = FakeTelegram()
    settings = _bot_settings(telegram_rate_limit_per_minute=3)
    bot = create_bot(settings, session=fake)
    dispatcher = create_dispatcher(
        db=db, redis=redis, settings=settings, bot_username=BOT_USERNAME, storage=MemoryStorage()
    )
    tg = Telegram(dispatcher, bot, fake)
    user = new_telegram_id()
    update = tg.message_update(user, "/help")
    assert len(await tg.feed(update)) == 1
    assert await tg.feed(update) == []  # même update_id : ignoré
    await tg.say(user, "/help")
    await tg.say(user, "/help")
    warning = await tg.say(user, "/help")
    assert "Trop de messages" in warning[0].text
    assert await tg.say(user, "/help") == []


async def test_member_of_two_organizations_chooses(
    db: Database, tg: Telegram, redis: Redis
) -> None:
    _, owner_a = await _owner(db, tg, "Zone Marché")
    reseller_tg = await _new_reseller(tg, owner_a)
    org_b, owner_b = await _owner(db, tg, "Zone Gare")
    owner = await _actor(db, org_b, owner_b)
    async with db.tenant(org_b) as session:
        created = await resellers.create_reseller(session, owner, display_name="Même personne")
    joined = await tg.say(reseller_tg, f"/start {created.invitation.token}")
    assert "Zone Gare" in joined[-1].text  # l'organisation rejointe devient l'active
    await redis.delete(f"mz:bot:org:{reseller_tg}")
    assert "plusieurs organisations" in (await tg.say(reseller_tg, "/balance"))[0].text
    choice = (await tg.say(reseller_tg, "/org"))[0]
    switched = await tg.click(reseller_tg, choice.button("Zone Marché"))
    assert "Organisation active : <b>Zone Marché</b>" in switched[-1].text
    assert "Mon portefeuille" in (await tg.say(reseller_tg, "/balance"))[0].text


async def test_webhook_requires_the_secret(db: Database, redis: Redis) -> None:
    fake = FakeTelegram()
    settings = _bot_settings()
    bot = create_bot(settings, session=fake)
    dispatcher = create_dispatcher(
        db=db, redis=redis, settings=settings, bot_username=BOT_USERNAME, storage=MemoryStorage()
    )
    from mikrozone.bot.factory import webhook_secret_token  # noqa: PLC0415

    runtime = TelegramRuntime(bot, dispatcher, webhook_secret_token(settings), BOT_USERNAME)
    app = create_app(settings, telegram_runtime=runtime)
    body = (
        Telegram(dispatcher, bot, fake).message_update(new_telegram_id(), "/help").model_dump_json()
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            denied = await client.post("/telegram/webhook", content=body)
            wrong = await client.post(
                "/telegram/webhook",
                content=body,
                headers={"X-Telegram-Bot-Api-Secret-Token": "faux"},
            )
            accepted = await client.post(
                "/telegram/webhook",
                content=body,
                headers={"X-Telegram-Bot-Api-Secret-Token": runtime.secret_token or ""},
            )
    assert (denied.status_code, wrong.status_code, accepted.status_code) == (401, 401, 200)
    assert any(c.__api_method__ == "sendMessage" for c in fake.calls)


async def test_network_errors_never_reveal_the_token() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"impossible de joindre {request.url}")

    session = HttpxSession(transport=httpx.MockTransport(refuse))
    bot = Bot("123456:SECRET-TOKEN-VALUE", session=session)
    with pytest.raises(TelegramNetworkError) as error:
        await bot.get_me()
    assert "SECRET-TOKEN-VALUE" not in str(error.value)
    assert "SECRET-TOKEN-VALUE" not in repr(error.value)
    await session.close()


async def test_status_and_rejection_notifications(db: Database, tg: Telegram) -> None:
    org_id, owner_tg = await _owner(db, tg)
    reseller_tg = await _new_reseller(tg, owner_tg)
    notifier = FakeNotifier()
    for event in await _events(db, org_id, "reseller.activated"):
        await notifications.reseller_status(db, notifier, event)
    assert "a rejoint MikroZone" in notifier.to(owner_tg)[0].text

    # Déclaration du revendeur refusée : il est prévenu.
    await tg.say(reseller_tg, "/pay")
    await tg.say(reseller_tg, "2500")
    recap = (await tg.say(reseller_tg, "ORANGE-77"))[0]
    await tg.click(reseller_tg, recap.button("Confirmer"))
    pending = (await tg.say(owner_tg, "/topups"))[0]
    assert "Refusé" in (await tg.click(owner_tg, pending.button("Refuser")))[-1].text
    # Saisie du gérant annulée : le revendeur n'est pas dérangé.
    pick = (await tg.say(owner_tg, "/reseller_topup"))[0]
    await tg.click(owner_tg, pick.button("R-0001"))
    await tg.say(owner_tg, "1000")
    recap = (await tg.say(owner_tg, "erreur"))[0]
    await tg.click(owner_tg, recap.button("Annuler"))
    for event in await _events(db, org_id, "reseller.topup_rejected"):
        await notifications.topup_rejected(db, notifier, event)
    rejected = [s for s in notifier.to(reseller_tg) if "n'a pas été validée" in s.text]
    assert len(rejected) == 1
    assert "ORANGE-77" in rejected[0].text

    pick = (await tg.say(owner_tg, "/reseller_suspend"))[0]
    await tg.click(owner_tg, pick.button("R-0001"))
    recap = (await tg.say(owner_tg, "Contrôle"))[0]
    await tg.click(owner_tg, recap.button("Confirmer"))
    for event in await _events(db, org_id, "reseller.suspended"):
        await notifications.reseller_status(db, notifier, event)
    assert any("suspendu" in s.text for s in notifier.to(reseller_tg))


async def test_wallet_list_and_cancel_from_telegram(db: Database, tg: Telegram) -> None:
    _, owner_tg = await _owner(db, tg)
    await _new_reseller(tg, owner_tg, "Cabine Gare")
    assert "R-0001 Cabine Gare — actif" in (await tg.say(owner_tg, "/resellers"))[0].text
    pick = (await tg.say(owner_tg, "/reseller_wallet"))[0]
    shown = (await tg.click(owner_tg, pick.button("R-0001")))[-1].text
    assert "Aucune opération" in shown
    await tg.say(owner_tg, "/reseller_add")
    assert "Opération annulée" in (await tg.say(owner_tg, "/cancel"))[0].text
    assert "Je n'ai pas compris" in (await tg.say(owner_tg, "Cabine fantôme"))[0].text
    assert "Aucune validation" in (await tg.say(owner_tg, "/approvals"))[0].text
    assert "Aucune règle" in (await tg.say(owner_tg, "/commission_rules"))[0].text


# ----------------------------------------------------------- lot 3 : tickets, ventes


def _worker(db: Database, fake_router: FakeRouterGateway) -> tuple[Deps, FakeNotifier]:
    notifier = FakeNotifier()
    vault = SecretVault.from_settings(_bot_settings())
    return Deps(db, notifier, vault, GatewayFactory(make_settings(), fake=fake_router)), notifier


async def test_owner_sets_up_a_zone_sells_at_the_counter(db: Database, tg: Telegram) -> None:
    org_id, owner_tg = await _owner(db, tg)
    router = FakeRouterGateway()
    deps, notifier = _worker(db, router)

    assert (
        "Zone « Quartier Plateau » créée"
        in (await tg.say(owner_tg, "/zone_add") and await tg.say(owner_tg, "Quartier Plateau"))[
            0
        ].text
    )
    await tg.say(owner_tg, "/offer_add")
    await tg.say(owner_tg, "1 heure")
    await tg.say(owner_tg, "200")
    assert "Durée non comprise" in (await tg.say(owner_tg, "une heure"))[0].text
    await tg.say(owner_tg, "1h")
    assert "Débit non compris" in (await tg.say(owner_tg, "rapide"))[0].text
    await tg.say(owner_tg, "2M")
    assert "Prix de gros invalide" in (await tg.say(owner_tg, "300"))[0].text
    recap = (await tg.say(owner_tg, "150"))[0]
    assert "1 heure" in recap.text
    assert F(200) in recap.text
    assert F(150) in recap.text
    done = await tg.click(owner_tg, recap.button("Confirmer"))
    assert "Forfait « 1 heure » créé" in done[-1].text
    assert "1 h de connexion, débit 2M" in (await tg.say(owner_tg, "/zones"))[0].text

    # Lot de stock : récapitulatif, confirmation, installation par le worker, PDF.
    menu = (await tg.say(owner_tg, "/vouchers"))[0]
    pick = (await tg.click(owner_tg, menu.button("Générer un lot")))[-1]
    await tg.click(owner_tg, pick.button("1 heure"))
    recap = (await tg.say(owner_tg, "5"))[0]
    assert "Lot de 5 tickets" in recap.text
    started = await tg.click(owner_tg, recap.button("Confirmer"))
    assert "en cours d'installation" in started[-1].text
    await drain(deps, org_id)
    assert [c for c, _, _ in notifier.documents] == [owner_tg]
    assert any("Lot prêt : 5 tickets" in s.text for s in notifier.to(owner_tg))
    menu = (await tg.say(owner_tg, "/vouchers"))[0]
    assert "<b>5</b>" in menu.text
    pdf = await tg.click(owner_tg, menu.button("(A4)"))
    assert pdf[-1].text.startswith("📎 tickets-")

    # Vente au comptoir : le code remis au client existe sur le routeur.
    pick = (await tg.say(owner_tg, "/sell"))[0]
    recap = (await tg.click(owner_tg, pick.button("1 heure")))[-1]
    assert "Encaissé : <b>" + F(200) in recap.text
    sold = (await tg.click(owner_tg, recap.button("Confirmer")))[-1].text
    code = re.search(r"<code>([A-Z0-9]{8})</code>", sold)
    assert code is not None, sold
    [users] = [state.users for state in router._routers.values()]
    assert code.group(1) in users


async def _zone_and_funded_reseller(
    db: Database, tg: Telegram
) -> tuple[uuid.UUID, int, int, FakeRouterGateway, Deps, FakeNotifier]:
    """Zone « Marché Katako », forfait « Journée » (500, gros 400), revendeur crédité de 5 000."""
    org_id, owner_tg = await _owner(db, tg)
    router = FakeRouterGateway()
    deps, notifier = _worker(db, router)
    await tg.say(owner_tg, "/zone_add")
    await tg.say(owner_tg, "Marché Katako")
    for answer in ("/offer_add", "Journée", "500", "24h", "non"):
        await tg.say(owner_tg, answer)
    recap = (await tg.say(owner_tg, "400"))[0]
    await tg.click(owner_tg, recap.button("Confirmer"))
    reseller_tg = await _new_reseller(tg, owner_tg)
    pick = (await tg.say(owner_tg, "/reseller_topup"))[0]
    await tg.click(owner_tg, pick.button("R-0001"))
    await tg.say(owner_tg, "5000")
    recap = (await tg.say(owner_tg, "RECU-42"))[0]
    await tg.click(owner_tg, recap.button("Confirmer"))
    return org_id, owner_tg, reseller_tg, router, deps, notifier


async def test_reseller_buys_a_lot_and_declares_a_sale(db: Database, tg: Telegram) -> None:
    org_id, owner_tg, reseller_tg, router, deps, notifier = await _zone_and_funded_reseller(db, tg)
    catalogue = (await tg.say(reseller_tg, "/packages"))[0].text
    assert "vous payez " + F(400) in catalogue
    assert "prix conseillé " + F(500) in catalogue
    pick = (await tg.say(reseller_tg, "/buy_lot"))[0]
    await tg.click(reseller_tg, pick.button("Journée"))
    assert "Solde insuffisant" in (await tg.say(reseller_tg, "20"))[0].text
    await tg.click(reseller_tg, pick.button("Journée"))
    recap = (await tg.say(reseller_tg, "10"))[0]
    assert "Total : <b>" + F(4000) in recap.text
    bought = (await tg.click(reseller_tg, recap.button("Confirmer")))[-1].text
    assert F(4000) + " bloqués" in bought
    await drain(deps, org_id)
    assert [c for c, _, _ in notifier.documents] == [reseller_tg]
    mine = (await tg.say(reseller_tg, "/my_vouchers"))[0]
    assert "Journée : 10 disponibles" in mine.text
    assert (await tg.click(reseller_tg, mine.button("(A4)")))[-1].text.startswith("📎")
    assert "Solde : <b>" + F(1000) in (await tg.say(reseller_tg, "/balance"))[0].text

    # Commission de 10 % pour tous, puis vente déclarée par le revendeur.
    rules = (await tg.say(owner_tg, "/commission_rules"))[0]
    await tg.click(owner_tg, rules.button("Pour tous"))
    assert "Valeur non comprise" in (await tg.say(owner_tg, "beaucoup"))[0].text
    recap = (await tg.say(owner_tg, "10%"))[0]
    assert "10 % du prix de vente" in recap.text
    await tg.click(owner_tg, recap.button("Confirmer"))
    assert "Tous les revendeurs : 10 %" in (await tg.say(owner_tg, "/commission_rules"))[0].text

    code = next(iter(next(iter(router._routers.values())).users))
    menu = (await tg.say(reseller_tg, "/my_sales"))[0]
    await tg.click(reseller_tg, menu.button("Déclarer une vente"))
    recap = (await tg.say(reseller_tg, code.lower()))[0]
    assert "Prix de vente : " + F(500) in recap.text
    done = (await tg.click(reseller_tg, recap.button("Confirmer")))[-1].text
    assert "Vente enregistrée" in done
    assert "Commission ajoutée à votre solde : " + F(50) in done
    report = (await tg.say(reseller_tg, "/my_report"))[0].text
    assert "Journée : 9 disponibles, 1 vendus" in report
    assert "Ventes déclarées : 1" in report
    assert "Solde : <b>" + F(1050) in report
    menu = (await tg.say(reseller_tg, "/my_sales"))[0]
    await tg.click(reseller_tg, menu.button("Déclarer une vente"))
    assert "déjà déclaré" in (await tg.say(reseller_tg, code))[0].text

    # Chacun ses commandes : le revendeur ne vend pas au comptoir ni ne génère de stock.
    assert "⛔" in (await tg.say(reseller_tg, "/sell"))[0].text
    assert "⛔" in (await tg.say(reseller_tg, "/vouchers"))[0].text
    assert "⛔" in (await tg.say(reseller_tg, "/offer_add"))[0].text
    assert "⛔" in (await tg.say(owner_tg, "/buy_lot"))[0].text
    assert "réservée aux revendeurs" in (await tg.say(owner_tg, "/my_vouchers"))[0].text
