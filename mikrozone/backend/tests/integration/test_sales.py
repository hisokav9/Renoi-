"""Lot 3 : ventes au comptoir, ventes déclarées par les revendeurs, commissions, annulations."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import func, select

from mikrozone.core.errors import (
    ConflictError,
    ForbiddenError,
    InsufficientFundsError,
    NotFoundError,
)
from mikrozone.infra.db import Database
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.mikrotik.fake import FakeRouterGateway
from mikrozone.modules.ledger import service as ledger
from mikrozone.modules.ledger.service import AccountKind
from mikrozone.modules.organizations.org_settings import update_organization_settings
from mikrozone.modules.resellers import commissions, prices
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.resellers.commissions import RuleType, Trigger
from mikrozone.modules.resellers.models import CommissionAccrual
from mikrozone.modules.sales import service as sales
from mikrozone.modules.sales.models import Sale
from mikrozone.modules.vouchers import service as vouchers
from mikrozone.modules.vouchers.models import Voucher
from mikrozone.tenancy import ActorContext, Role
from tests.conftest import (
    Deps,
    Org,
    ResellerFixture,
    Zone,
    add_member,
    add_reseller,
    add_zone,
    credit,
    drain,
    make_settings,
)

pytestmark = pytest.mark.integration


@dataclass
class Notifier:
    sent: list[tuple[int, str]] = field(default_factory=list)
    documents: list[tuple[int, str, bytes]] = field(default_factory=list)

    async def send(
        self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup | None = None
    ) -> None:
        self.sent.append((chat_id, text))

    async def send_document(
        self, chat_id: int, filename: str, content: bytes, caption: str | None = None
    ) -> None:
        self.documents.append((chat_id, filename, content))


@pytest.fixture
def fake() -> FakeRouterGateway:
    return FakeRouterGateway()


@pytest.fixture
def deps(db: Database, vault: SecretVault, fake: FakeRouterGateway) -> Deps:
    return Deps(db, Notifier(), vault, GatewayFactory(make_settings(), fake=fake))


async def _stock(
    db: Database, org: Org, zone: Zone, vault: SecretVault, deps: Deps, n: int
) -> None:
    owner = await org.owner(db)
    async with db.tenant(org.id) as session:
        confirmation, _ = await vouchers.preview_stock(
            session, owner, offer_id=zone.offer_id, quantity=n
        )
        await vouchers.generate_stock(
            session,
            owner,
            offer_id=zone.offer_id,
            quantity=n,
            confirmation_id=confirmation.id,
            vault=vault,
        )
    await drain(deps, org.id)


async def _sell(
    db: Database, org: Org, actor: ActorContext, zone: Zone, vault: SecretVault
) -> sales.CounterSale:
    async with db.tenant(org.id) as session:
        confirmation, _ = await sales.preview_counter_sale(session, actor, offer_id=zone.offer_id)
    async with db.tenant(org.id) as session:
        return await sales.sell_counter(
            session, actor, offer_id=zone.offer_id, confirmation_id=confirmation.id, vault=vault
        )


async def _balance(db: Database, org: Org, kind: AccountKind) -> int:
    owner = await org.owner(db)
    async with db.tenant(org.id) as session:
        account = await ledger.account(session, owner, kind)
        balances = await ledger.balances(session, owner, [account.id])
    return balances[account.id].balance_minor


async def _lot(
    db: Database, org: Org, zone: Zone, vault: SecretVault, deps: Deps, n: int = 5
) -> tuple[ResellerFixture, list[str]]:
    """Revendeur qui a acheté un lot de n tickets ; renvoie ses codes."""
    reseller = await add_reseller(db, org)
    await credit(db, org, reseller.id, 5_000)
    actor = await org.actor(db, reseller.telegram_id)
    async with db.tenant(org.id) as session:
        confirmation, _ = await vouchers.preview_buy_lot(
            session, actor, offer_id=zone.offer_id, quantity=n
        )
        batch = await vouchers.buy_lot(
            session,
            actor,
            offer_id=zone.offer_id,
            quantity=n,
            confirmation_id=confirmation.id,
            vault=vault,
        )
    await drain(deps, org.id)
    async with db.tenant(org.id) as session:
        printable = await vouchers.printable_batch(session, actor, batch.id, vault=vault)
    return reseller, [c.code for c in printable.codes]


async def _rule(
    db: Database, org: Org, rule_type: RuleType, value: int, **scope: uuid.UUID | None
) -> None:
    owner = await org.owner(db)
    async with db.tenant(org.id) as session:
        confirmation = await commissions.preview_rule(
            session, owner, rule_type=rule_type, rule_value=value, **scope
        )
        await commissions.set_rule(
            session,
            owner,
            confirmation_id=confirmation.id,
            rule_type=rule_type,
            rule_value=value,
            **scope,
        )


async def _declare(
    db: Database, org: Org, reseller: ResellerFixture, code: str, vault: SecretVault
) -> sales.DeclaredSale:
    actor = await org.actor(db, reseller.telegram_id)
    async with db.tenant(org.id) as session:
        confirmation, _, _ = await sales.preview_declared_sale(
            session, actor, code=code, vault=vault
        )
    voucher_id = uuid.UUID(confirmation.payload["voucher_id"])
    assert code.upper() not in str(confirmation.payload)  # le code n'est pas conservé
    async with db.tenant(org.id) as session:
        return await sales.declare_reseller_sale(
            session, actor, voucher_id=voucher_id, confirmation_id=confirmation.id
        )


async def _wallet(db: Database, org: Org, reseller_id: uuid.UUID) -> resellers.WalletView:
    owner = await org.owner(db)
    async with db.tenant(org.id) as session:
        return await resellers.wallet(session, owner, reseller_id)


# ---------------------------------------------------------------------- comptoir


async def test_counter_sale_records_cash_and_hands_out_a_code(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps, fake: FakeRouterGateway
) -> None:
    zone = await add_zone(db, org_a)
    _, seller_tg = await add_member(db, org_a, Role.SELLER)
    seller = await org_a.actor(db, seller_tg)
    with pytest.raises(ConflictError, match="Plus de ticket"):
        async with db.tenant(org_a.id) as session:
            await sales.preview_counter_sale(session, seller, offer_id=zone.offer_id)
    await _stock(db, org_a, zone, vault, deps, 3)
    revenue_before = await _balance(db, org_a, AccountKind.SALES_REVENUE)

    first = await _sell(db, org_a, seller, zone, vault)
    second = await _sell(db, org_a, seller, zone, vault)
    assert first.code != second.code
    assert {first.code, second.code} <= set(fake.state(zone.router_id).users)
    assert (first.sale.channel, first.sale.amount_minor) == ("counter", 200)
    assert await _balance(db, org_a, AccountKind.SALES_REVENUE) == revenue_before + 400
    async with db.tenant(org_a.id) as session:
        sold = (
            await session.execute(select(Voucher.status).where(Voucher.id == first.sale.voucher_id))
        ).scalar_one()
        stock = await vouchers.stock(session, seller)
    assert sold == "sold"
    assert [s.available for s in stock if s.offer_id == zone.offer_id] == [1]

    # Un revendeur n'a pas accès au comptoir.
    reseller = await add_reseller(db, org_a)
    actor = await org_a.actor(db, reseller.telegram_id)
    with pytest.raises(ForbiddenError):
        async with db.tenant(org_a.id) as session:
            await sales.preview_counter_sale(session, actor, offer_id=zone.offer_id)


async def test_concurrent_counter_sales_never_share_a_ticket(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    await _stock(db, org_a, zone, vault, deps, 4)
    owner = await org_a.owner(db)
    confirmations = []
    for _ in range(4):
        async with db.tenant(org_a.id) as session:
            confirmation, _ = await sales.preview_counter_sale(
                session, owner, offer_id=zone.offer_id
            )
            confirmations.append(confirmation.id)

    async def sell(confirmation_id: uuid.UUID) -> str:
        async with db.tenant(org_a.id) as session:
            sale = await sales.sell_counter(
                session, owner, offer_id=zone.offer_id, confirmation_id=confirmation_id, vault=vault
            )
        return sale.code

    sold = await asyncio.gather(*(sell(c) for c in confirmations))
    assert len(set(sold)) == 4


# ------------------------------------------------------------------ revendeurs


async def test_reseller_declares_a_sale_and_earns_a_commission(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    reseller, codes = await _lot(db, org_a, zone, vault, deps, n=5)
    balance = (await _wallet(db, org_a, reseller.id)).balance_minor
    await _rule(db, org_a, RuleType.PERCENT, 1_000)  # 10 % pour tous

    declared = await _declare(db, org_a, reseller, codes[0].lower(), vault)  # saisie tolérante
    assert (declared.sale.channel, declared.sale.amount_minor) == ("reseller", 200)
    assert declared.sale.ledger_transaction_id is None  # le lot était déjà payé
    assert declared.commission_minor == 20
    assert (await _wallet(db, org_a, reseller.id)).balance_minor == balance + 20
    await drain(deps, org_a.id)
    notifier: Notifier = deps.notifier
    assert any("Commission de 20" in t for c, t in notifier.sent if c == reseller.telegram_id)

    # Un ticket ne se vend qu'une fois ; le ticket d'un autre n'existe pas pour lui.
    with pytest.raises(ConflictError):
        await _declare(db, org_a, reseller, codes[0], vault)
    other, other_codes = await _lot(db, org_a, zone, vault, deps, n=1)
    with pytest.raises(NotFoundError):
        await _declare(db, org_a, reseller, other_codes[0], vault)
    with pytest.raises(NotFoundError):
        await _declare(db, org_a, reseller, "ZZZZ", vault)
    del other

    actor = await org_a.actor(db, reseller.telegram_id)
    async with db.tenant(org_a.id) as session:
        summary = await sales.reseller_summary(session, actor)
        mine = await vouchers.reseller_stock(session, actor)
    assert (summary.count, summary.amount_minor, summary.commission_minor) == (1, 200, 20)
    assert [(s.available, s.sold) for s in mine] == [(4, 1)]


async def test_most_specific_commission_rule_applies(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    reseller, codes = await _lot(db, org_a, zone, vault, deps, n=3)
    other, other_codes = await _lot(db, org_a, zone, vault, deps, n=1)
    await _rule(db, org_a, RuleType.FIXED, 10)
    await _rule(db, org_a, RuleType.FIXED, 15, offer_id=zone.offer_id)
    await _rule(db, org_a, RuleType.FIXED, 25, reseller_id=reseller.id)
    assert (await _declare(db, org_a, reseller, codes[0], vault)).commission_minor == 25
    assert (await _declare(db, org_a, other, other_codes[0], vault)).commission_minor == 15
    # Remplacer une règle archive l'ancienne : une seule règle par portée.
    await _rule(db, org_a, RuleType.FIXED, 30, reseller_id=reseller.id)
    assert (await _declare(db, org_a, reseller, codes[1], vault)).commission_minor == 30
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        rules = await commissions.list_rules(session, owner)
    assert sorted(r.rule_value for r in rules) == [10, 15, 30]
    # Commission ramenée à 0 pour ce revendeur : plus rien à la vente.
    await _rule(db, org_a, RuleType.FIXED, 0, reseller_id=reseller.id)
    assert (await _declare(db, org_a, reseller, codes[2], vault)).commission_minor == 0


async def test_activation_commission_and_validity(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    _reseller, codes = await _lot(db, org_a, zone, vault, deps, n=2)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        confirmation = await commissions.preview_rule(
            session, owner, rule_type=RuleType.FIXED, rule_value=12, trigger=Trigger.ACTIVATION
        )
        await commissions.set_rule(
            session,
            owner,
            confirmation_id=confirmation.id,
            rule_type=RuleType.FIXED,
            rule_value=12,
            trigger=Trigger.ACTIVATION,
        )
    system = ActorContext.system(org_a.id, task="hotspot.sessions", request_id="t")
    async with db.tenant(org_a.id) as session:
        voucher = await vouchers.find_by_code(session, system, codes[0], vault=vault)
        at = datetime.now(UTC)
        assert await vouchers.mark_activated(session, system, voucher.id, at=at) is True
    async with db.tenant(org_a.id) as session:
        assert await vouchers.mark_activated(session, system, voucher.id, at=at) is False
        accrual = (
            await session.execute(
                select(CommissionAccrual).where(CommissionAccrual.voucher_id == voucher.id)
            )
        ).scalar_one()
        refreshed = (
            await session.execute(select(Voucher).where(Voucher.id == voucher.id))
        ).scalar_one()
    assert (accrual.trigger_event, accrual.amount_minor) == ("activation", 12)
    assert refreshed.status == "activated"
    assert refreshed.expires_at is None


async def test_commission_can_be_kept_aside_instead_of_wallet(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await update_organization_settings(session, owner, commission_settlement="payable")
    zone = await add_zone(db, org_a)
    reseller, codes = await _lot(db, org_a, zone, vault, deps, n=1)
    before = await _wallet(db, org_a, reseller.id)
    await _rule(db, org_a, RuleType.FIXED, 40)
    await _declare(db, org_a, reseller, codes[0], vault)
    async with db.tenant(org_a.id) as session:
        payable = await ledger.account(
            session, owner, AccountKind.COMMISSION_PAYABLE, owner=("reseller", reseller.id)
        )
        balances = await ledger.balances(session, owner, [payable.id])
    assert balances[payable.id].balance_minor == 40
    assert (await _wallet(db, org_a, reseller.id)).balance_minor == before.balance_minor


# ------------------------------------------------------------------- annulation


async def test_cancelling_a_sale_reverses_money_commission_and_ticket(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps, fake: FakeRouterGateway
) -> None:
    zone = await add_zone(db, org_a)
    owner = await org_a.owner(db)
    # Vente au comptoir annulée : encaissement repris, ticket désactivé sur le routeur.
    await _stock(db, org_a, zone, vault, deps, 1)
    revenue = await _balance(db, org_a, AccountKind.SALES_REVENUE)
    counter = await _sell(db, org_a, owner, zone, vault)
    async with db.tenant(org_a.id) as session:
        confirmation = await sales.preview_cancel(
            session, owner, counter.sale.id, reason="erreur de caisse"
        )
        await sales.cancel_sale(
            session,
            owner,
            counter.sale.id,
            reason="erreur de caisse",
            confirmation_id=confirmation.id,
        )
    assert await _balance(db, org_a, AccountKind.SALES_REVENUE) == revenue
    await drain(deps, org_a.id)
    assert fake.state(zone.router_id).users[counter.code].user.disabled is True

    # Vente déclarée annulée : commission reprise sur le solde du revendeur.
    reseller, codes = await _lot(db, org_a, zone, vault, deps, n=2)
    await _rule(db, org_a, RuleType.FIXED, 50)
    declared = await _declare(db, org_a, reseller, codes[0], vault)
    with_commission = (await _wallet(db, org_a, reseller.id)).balance_minor
    async with db.tenant(org_a.id) as session:
        confirmation = await sales.preview_cancel(
            session, owner, declared.sale.id, reason="client remboursé"
        )
        cancelled = await sales.cancel_sale(
            session,
            owner,
            declared.sale.id,
            reason="client remboursé",
            confirmation_id=confirmation.id,
        )
    assert cancelled.status == "cancelled"
    assert (await _wallet(db, org_a, reseller.id)).balance_minor == with_commission - 50
    async with db.tenant(org_a.id) as session:
        accrual = (
            await session.execute(
                select(CommissionAccrual).where(CommissionAccrual.sale_id == declared.sale.id)
            )
        ).scalar_one()
        voucher_status = (
            await session.execute(
                select(Voucher.status).where(Voucher.id == declared.sale.voucher_id)
            )
        ).scalar_one()
    assert accrual.status == "reversed"
    assert voucher_status == "revoked"
    with pytest.raises(ConflictError):
        async with db.tenant(org_a.id) as session:
            await sales.preview_cancel(session, owner, declared.sale.id, reason="encore")
    # Le revendeur ne peut pas annuler.
    actor = await org_a.actor(db, reseller.telegram_id)
    with pytest.raises(ForbiddenError):
        async with db.tenant(org_a.id) as session:
            await sales.preview_cancel(session, actor, declared.sale.id, reason="x")


async def test_cancel_refused_if_commission_already_spent(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a, wholesale_minor=100)
    reseller, codes = await _lot(db, org_a, zone, vault, deps, n=1)
    await _rule(db, org_a, RuleType.FIXED, 4_900)  # commission exceptionnelle
    declared = await _declare(db, org_a, reseller, codes[0], vault)
    # Le revendeur dépense tout son solde (lot de 99 tickets à 100).
    wallet = await _wallet(db, org_a, reseller.id)
    assert wallet.balance_minor == 5_000 - 100 + 4_900
    actor = await org_a.actor(db, reseller.telegram_id)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await resellers.set_limits(session, owner, reseller.id, max_lot_quantity=500)
    async with db.tenant(org_a.id) as session:
        confirmation, _ = await vouchers.preview_buy_lot(
            session, actor, offer_id=zone.offer_id, quantity=98
        )
        await vouchers.buy_lot(
            session,
            actor,
            offer_id=zone.offer_id,
            quantity=98,
            confirmation_id=confirmation.id,
            vault=vault,
        )
    with pytest.raises(InsufficientFundsError, match="déjà dépensé"):
        async with db.tenant(org_a.id) as session:
            confirmation = await sales.preview_cancel(
                session, owner, declared.sale.id, reason="erreur"
            )
            await sales.cancel_sale(
                session, owner, declared.sale.id, reason="erreur", confirmation_id=confirmation.id
            )
    async with db.tenant(org_a.id) as session:
        status = (
            await session.execute(select(Sale.status).where(Sale.id == declared.sale.id))
        ).scalar_one()
    assert status == "confirmed"  # rien n'a bougé


async def test_price_grid_per_reseller_and_history(db: Database, org_a: Org) -> None:
    zone = await add_zone(db, org_a, wholesale_minor=150, retail_minor=200)
    reseller = await add_reseller(db, org_a)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await prices.set_price(
            session,
            owner,
            zone.offer_id,
            wholesale_minor=120,
            retail_minor=200,
            reseller_id=reseller.id,
        )
        own = await prices.price_for(session, owner, zone.offer_id, reseller.id)
        general = await prices.price_for(session, owner, zone.offer_id, None)
        # Nouveau prix général : l'ancien est fermé, pas effacé.
        await prices.set_price(session, owner, zone.offer_id, wholesale_minor=160, retail_minor=250)
    async with db.tenant(org_a.id) as session:
        later = await prices.price_for(session, owner, zone.offer_id, None)
        yesterday = await prices.price_for(
            session, owner, zone.offer_id, None, at=datetime.now(UTC) - timedelta(days=1)
        )
        from mikrozone.modules.resellers.models import ResellerPrice  # noqa: PLC0415

        rows = (
            await session.execute(
                select(func.count()).where(ResellerPrice.offer_id == zone.offer_id)
            )
        ).scalar_one()
    assert own is not None
    assert own.wholesale_minor == 120
    assert general is not None
    assert general.wholesale_minor == 150
    assert later is not None
    assert (later.wholesale_minor, later.retail_minor) == (160, 250)
    assert yesterday is None
    assert rows == 3
    with pytest.raises(ValueError, match="au moins égal"):
        async with db.tenant(org_a.id) as session:
            await prices.set_price(
                session, owner, zone.offer_id, wholesale_minor=300, retail_minor=200
            )
