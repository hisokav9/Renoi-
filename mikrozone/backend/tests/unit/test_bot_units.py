"""Textes, session HTTP et notifications du bot (sans réseau ni base)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from mikrozone.bot import texts
from mikrozone.bot.notifications import BotNotifier, LogNotifier
from mikrozone.bot.session import HttpxSession
from mikrozone.core.errors import ConflictError, ForbiddenError, InsufficientFundsError
from mikrozone.tenancy import ActorContext, Permission, Role
from mikrozone.tenancy.permissions import effective_permissions


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("10000", 10_000),
        ("10 000", 10_000),
        ("10.000", 10_000),
        ("5000 FCFA", 5_000),
        ("0", None),
        ("-5", None),
        ("12,5", None),
        ("dix", None),
        ("99999999", None),
    ],
)
def test_parse_amount(raw: str, expected: int | None) -> None:
    assert texts.parse_amount(raw) == expected


def test_fcfa_never_breaks_before_the_currency() -> None:
    assert texts.fcfa(1_250_000) == "1 250 000 FCFA"
    assert texts.fcfa(-300) == "−300 FCFA"


def _actor(role: Role) -> ActorContext:
    return ActorContext(
        organization_id=uuid.uuid4(),
        actor_type="member",
        channel="telegram",
        request_id="r",
        member_id=uuid.uuid4(),
        role=role,
        permissions=effective_permissions(role, frozenset()),
    )


def test_help_shows_only_relevant_commands() -> None:
    reseller = texts.help_text(_actor(Role.RESELLER))
    owner = texts.help_text(_actor(Role.OWNER))
    assert "/balance" in reseller
    assert "/reseller_add" not in reseller
    assert "/reseller_add" in owner
    assert "/topups" in owner
    assert "/start" in texts.help_text(None)


def test_errors_are_explained_without_leaking_internals() -> None:
    assert "Disponible : 200" in texts.error(InsufficientFundsError(extra={"available_minor": 200}))
    assert "⛔" in texts.error(ForbiddenError(extra={"permission": Permission.LEDGER_ADJUST}))
    assert "<script>" not in texts.error(ConflictError("<script>x</script>"))
    assert "inattendue" in texts.error(RuntimeError("détail interne"))


def test_lists_and_statements() -> None:
    assert "Aucun revendeur" in texts.resellers_list([])
    assert "Aucune opération" in texts.statement([])
    line = SimpleNamespace(
        type="topup",
        amount_minor=500,
        balance_after_minor=500,
        created_at=datetime(2026, 12, 1, 9, 30, tzinfo=UTC),
    )
    assert "01/12 09:30 · Rechargement : +500" in texts.statement([line])
    view = SimpleNamespace(
        code="R-0001",
        status="suspended",
        balance_minor=-1500,
        debt_minor=1500,
        credit_limit_minor=5000,
        reserved_minor=200,
        spendable_minor=3500,
    )
    shown = texts.wallet(view, title="Mon portefeuille")
    assert "Statut : <b>suspendu</b>" in shown
    assert "Dette" in shown
    assert "Bloqué" in shown


async def test_httpx_session_talks_to_the_bot_api() -> None:
    seen: list[tuple[str, bytes]] = []

    def api(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.content))
        return httpx.Response(200, content=json.dumps({"ok": True, "result": True}))

    session = HttpxSession(transport=httpx.MockTransport(api))
    bot = Bot("123456:TOKEN", session=session)
    assert await bot.delete_webhook(drop_pending_updates=True) is True
    await session.close()
    assert seen[0][0] == "/bot123456:TOKEN/deleteWebhook"
    assert b"drop_pending_updates=true" in seen[0][1]


async def test_notifiers_survive_blocked_users() -> None:
    class BlockedBot:
        async def send_message(self, *args: object, **kwargs: object) -> None:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=1, text="x"), message="bot was blocked by the user"
            )

    await BotNotifier(BlockedBot()).send(1, "bonjour")  # type: ignore[arg-type]
    await LogNotifier().send(1, "bonjour")
