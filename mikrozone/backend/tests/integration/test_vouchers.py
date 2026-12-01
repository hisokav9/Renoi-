"""Lot 3 : opérations routeur, lots de tickets (stock et revendeurs), saga, impression."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import func, select, text

from mikrozone.core.errors import (
    ConfirmationError,
    ConflictError,
    ForbiddenError,
    InsufficientFundsError,
    NotFoundError,
)
from mikrozone.infra.db import Database
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.mikrotik.fake import FakeRouterGateway
from mikrozone.mikrotik.types import RosUserSpec, RouterError, RouterTarget
from mikrozone.modules.audit.models import AuditLog
from mikrozone.modules.hotspot.models import HotspotUser
from mikrozone.modules.network import operations
from mikrozone.modules.network.models import RouterOperation, RouterOperationEvent
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.vouchers import actions, codes
from mikrozone.modules.vouchers import service as vouchers
from mikrozone.modules.vouchers.models import Voucher, VoucherAssignment, VoucherBatch
from mikrozone.tenancy import ActorContext, Role
from mikrozone.worker.consumers import operation_runner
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


async def _buy(
    db: Database,
    org: Org,
    reseller: ResellerFixture,
    zone: Zone,
    vault: SecretVault,
    quantity: int = 20,
) -> uuid.UUID:
    actor = await org.actor(db, reseller.telegram_id)
    async with db.tenant(org.id) as session:
        confirmation, quote = await vouchers.preview_buy_lot(
            session, actor, offer_id=zone.offer_id, quantity=quantity
        )
    assert quote.total_minor == quantity * quote.unit_price_minor
    async with db.tenant(org.id) as session:
        batch = await vouchers.buy_lot(
            session,
            actor,
            offer_id=zone.offer_id,
            quantity=quantity,
            confirmation_id=confirmation.id,
            vault=vault,
        )
    return batch.id


async def _wallet(db: Database, org: Org, reseller_id: uuid.UUID) -> resellers.WalletView:
    owner = await org.owner(db)
    async with db.tenant(org.id) as session:
        return await resellers.wallet(session, owner, reseller_id)


async def _batch(db: Database, org: Org, batch_id: uuid.UUID) -> VoucherBatch:
    async with db.tenant(org.id) as session:
        return (
            await session.execute(select(VoucherBatch).where(VoucherBatch.id == batch_id))
        ).scalar_one()


async def _statuses(db: Database, org: Org, batch_id: uuid.UUID) -> dict[str, int]:
    async with db.tenant(org.id) as session:
        rows = (
            await session.execute(
                select(Voucher.status, func.count())
                .where(Voucher.batch_id == batch_id)
                .group_by(Voucher.status)
            )
        ).all()
    return dict(rows)


# --------------------------------------------------------------- achat d'un lot


async def test_reseller_buys_a_lot_end_to_end(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps, fake: FakeRouterGateway
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 10_000)
    actor = await org_a.actor(db, reseller.telegram_id)
    async with db.tenant(org_a.id) as session:
        catalogue = await vouchers.lot_catalogue(session, actor)
    assert [(c.offer.id, c.wholesale_minor, c.retail_minor) for c in catalogue] == [
        (zone.offer_id, 150, 200)
    ]

    batch_id = await _buy(db, org_a, reseller, zone, vault, quantity=20)
    # Montant bloqué, tickets créés, rien encore sur le routeur.
    wallet = await _wallet(db, org_a, reseller.id)
    assert (wallet.balance_minor, wallet.reserved_minor) == (7_000, 3_000)
    assert await _statuses(db, org_a, batch_id) == {"created": 20}
    assert fake.state(zone.router_id).users == {}

    topics = await drain(deps, org_a.id)
    assert [t for t in topics if t.startswith("router.operation")] == [
        "router.operation.queued",
        "router.operation.finished",
    ]
    assert "voucher.batch.ready" in topics

    # Le routeur a le profil du forfait et les 20 comptes (identifiant = mot de passe).
    state = fake.state(zone.router_id)
    assert state.profiles["MZ-F01"].spec.rate_limit == "1M/2M"
    assert len(state.users) == 20
    user = next(iter(state.users.values()))
    assert user.user.profile == "MZ-F01"
    assert user.user.limit_uptime_s == 3600
    assert user.password.get_secret_value() == user.user.name

    # Débit définitif, tickets attribués au revendeur.
    wallet = await _wallet(db, org_a, reseller.id)
    assert (wallet.balance_minor, wallet.reserved_minor) == (7_000, 0)
    batch = await _batch(db, org_a, batch_id)
    assert (batch.status, batch.router_sync_status) == ("assigned", "synced")
    assert batch.capture_tx_id is not None
    assert batch.release_tx_id is None
    assert await _statuses(db, org_a, batch_id) == {"assigned": 20}
    async with db.tenant(org_a.id) as session:
        assignments = (
            await session.execute(
                select(func.count()).where(VoucherAssignment.batch_id == batch_id)
            )
        ).scalar_one()
        accounts = (
            await session.execute(select(func.count()).select_from(HotspotUser))
        ).scalar_one()
    assert (assignments, accounts) == (20, 20)

    # Le revendeur reçoit l'avis puis le PDF (document protégé).
    notifier: Notifier = deps.notifier
    assert any("Lot prêt : 20 tickets" in t for c, t in notifier.sent if c == reseller.telegram_id)
    [(chat_id, filename, pdf)] = notifier.documents
    assert chat_id == reseller.telegram_id
    assert filename.endswith("-A4.pdf")
    assert pdf.startswith(b"%PDF")

    # Un client peut se connecter avec un code du lot (routeur simulé).
    session_ = fake.simulate_login(
        zone.router_id, user.user.name, user.user.name, mac="AA:BB:CC:00:00:01", address="10.5.50.2"
    )
    assert session_.user == user.user.name


async def test_codes_are_never_stored_in_clear(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps, fake: FakeRouterGateway
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 5_000)
    batch_id = await _buy(db, org_a, reseller, zone, vault, quantity=5)
    await drain(deps, org_a.id)
    names = set(fake.state(zone.router_id).users)
    assert all(codes.normalize(n) == n for n in names)
    async with db.tenant(org_a.id) as session:
        rows = (
            await session.execute(
                select(Voucher.id, Voucher.code_hint, Voucher.code_ciphertext).where(
                    Voucher.batch_id == batch_id
                )
            )
        ).all()
        dumped = (
            await session.execute(
                text("SELECT string_agg(row_to_json(v)::text, '') FROM vouchers v")
            )
        ).scalar_one()
        audit_dump = (
            await session.execute(text("SELECT string_agg(metadata::text, '') FROM audit_logs"))
        ).scalar_one()
        operations_dump = (
            await session.execute(
                text(
                    "SELECT string_agg(params::text || coalesce(result::text, ''), '') "
                    "FROM router_operations"
                )
            )
        ).scalar_one()
    for name in names:
        assert name not in dumped
        assert name not in audit_dump
        assert name not in operations_dump
    for voucher_id, hint, sealed in rows:
        code = vault.open_sealed(org_a.id, codes.CODE_DOMAIN, voucher_id, sealed).decode()
        assert code in names
        assert hint == f"…{code[-4:]}"
        # Le chiffré est lié à sa ligne : recopié sur un autre ticket, il ne s'ouvre plus.
        with pytest.raises(Exception, match="altéré"):
            vault.open_sealed(org_a.id, codes.CODE_DOMAIN, uuid.uuid4(), sealed)


async def test_failed_push_revokes_tickets_and_refunds(
    db: Database,
    org_a: Org,
    vault: SecretVault,
    deps: Deps,
    fake: FakeRouterGateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 40_000)
    # Le routeur accepte les 200 premiers comptes puis refuse : la compensation les retire.
    calls = 0
    original = FakeRouterGateway.upsert_users

    async def flaky(self: FakeRouterGateway, target: RouterTarget, users: Any) -> list[Any]:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RouterError("not enough space")
        return await original(self, target, users)

    monkeypatch.setattr(FakeRouterGateway, "upsert_users", flaky)
    async with db.tenant(org_a.id) as session:
        await resellers.set_limits(
            session, await org_a.owner(db), reseller.id, max_lot_quantity=300
        )
    batch_id = await _buy(db, org_a, reseller, zone, vault, quantity=250)
    topics = await drain(deps, org_a.id)
    assert "voucher.batch.failed" in topics
    assert fake.state(zone.router_id).users == {}  # compensation : rien ne reste
    batch = await _batch(db, org_a, batch_id)
    assert (batch.status, batch.router_sync_status) == ("failed", "failed")
    assert batch.release_tx_id is not None
    assert batch.capture_tx_id is None
    assert await _statuses(db, org_a, batch_id) == {"revoked": 250}
    wallet = await _wallet(db, org_a, reseller.id)
    assert (wallet.balance_minor, wallet.reserved_minor) == (40_000, 0)
    notifier: Notifier = deps.notifier
    assert any("revenu sur votre solde" in t for _, t in notifier.sent)
    assert notifier.documents == []


async def test_unreachable_router_retries_then_fails(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps, fake: FakeRouterGateway
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 5_000)
    fake.state(zone.router_id).online = False
    batch_id = await _buy(db, org_a, reseller, zone, vault, quantity=4)
    await drain(deps, org_a.id)
    async with db.tenant(org_a.id) as session:
        op = (
            await session.execute(
                select(RouterOperation).where(RouterOperation.router_id == zone.router_id)
            )
        ).scalar_one()
    assert (op.status, op.attempts, op.error_code) == ("queued", 1, "router_unreachable")
    assert op.not_before is not None

    runner = operation_runner(db, deps.gateways, vault)
    # Pas avant l'heure : rien ne se passe.
    assert await runner.run(org_a.id, op.id) == "queued"
    # Le routeur revient au deuxième essai : le lot aboutit.
    fake.state(zone.router_id).online = True
    later = datetime.now(UTC) + timedelta(minutes=1)
    assert await runner.run(org_a.id, op.id, now=later) == "succeeded"
    await drain(deps, org_a.id)
    assert (await _batch(db, org_a, batch_id)).status == "assigned"

    # Autre lot, routeur définitivement injoignable : échec après 5 essais, montant rendu.
    fake.state(zone.router_id).online = False
    batch_id = await _buy(db, org_a, reseller, zone, vault, quantity=4)
    await drain(deps, org_a.id)
    now = datetime.now(UTC)
    for minute in range(1, 40):
        await runner.run_due(now=now + timedelta(minutes=minute))
    await drain(deps, org_a.id)
    batch = await _batch(db, org_a, batch_id)
    assert batch.status == "failed"
    assert batch.failure_reason == "router_unreachable"
    wallet = await _wallet(db, org_a, reseller.id)
    assert (wallet.balance_minor, wallet.reserved_minor) == (5_000 - 4 * 150, 0)
    async with db.tenant(org_a.id) as session:
        kinds = list(
            (
                await session.execute(
                    select(RouterOperationEvent.kind)
                    .join(RouterOperation, RouterOperation.id == RouterOperationEvent.operation_id)
                    .where(RouterOperation.params["batch_id"].astext == str(batch_id))
                    .order_by(RouterOperationEvent.id)
                )
            ).scalars()
        )
    assert kinds.count("retry") == 4
    assert kinds[-1] == "failed"


async def test_saga_steps_are_replay_safe(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 5_000)
    batch_id = await _buy(db, org_a, reseller, zone, vault, quantity=3)
    await drain(deps, org_a.id)
    system = ActorContext.system(org_a.id, task="test", request_id="replay")
    async with db.tenant(org_a.id) as session:
        again = await vouchers.on_push_finished(
            session, system, batch_id=batch_id, succeeded=False, error_code="late"
        )
    assert (again.status, again.changed) == ("assigned", False)
    wallet = await _wallet(db, org_a, reseller.id)
    assert (wallet.balance_minor, wallet.reserved_minor) == (5_000 - 450, 0)


async def test_lot_purchase_guards(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    actor = await org_a.actor(db, reseller.telegram_id)
    # Solde insuffisant : refusé dès le récapitulatif.
    with pytest.raises(InsufficientFundsError):
        async with db.tenant(org_a.id) as session:
            await vouchers.preview_buy_lot(session, actor, offer_id=zone.offer_id, quantity=2)
    await credit(db, org_a, reseller.id, 1_000)
    # Taille de lot limitée par le gestionnaire.
    with pytest.raises(ForbiddenError, match="Entre 1 et 200"):
        async with db.tenant(org_a.id) as session:
            await vouchers.preview_buy_lot(session, actor, offer_id=zone.offer_id, quantity=201)
    # Forfait sans prix revendeur : pas achetable.
    bare = await add_zone(db, org_a, wholesale_minor=None)
    with pytest.raises(ConflictError, match="prix revendeur"):
        async with db.tenant(org_a.id) as session:
            await vouchers.preview_buy_lot(session, actor, offer_id=bare.offer_id, quantity=1)
    # Zone non attribuée (dès qu'une liste de zones existe) : introuvable.
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await resellers.set_hotspots(session, owner, reseller.id, [bare.hotspot_id])
    with pytest.raises(NotFoundError):
        async with db.tenant(org_a.id) as session:
            await vouchers.preview_buy_lot(session, actor, offer_id=zone.offer_id, quantity=1)
    async with db.tenant(org_a.id) as session:
        await resellers.set_hotspots(session, owner, reseller.id, [])
    # Confirmation à usage unique : un double clic n'achète pas deux lots.
    async with db.tenant(org_a.id) as session:
        confirmation, _ = await vouchers.preview_buy_lot(
            session, actor, offer_id=zone.offer_id, quantity=2
        )
    async with db.tenant(org_a.id) as session:
        await vouchers.buy_lot(
            session,
            actor,
            offer_id=zone.offer_id,
            quantity=2,
            confirmation_id=confirmation.id,
            vault=vault,
        )
    with pytest.raises(ConfirmationError):
        async with db.tenant(org_a.id) as session:
            await vouchers.buy_lot(
                session,
                actor,
                offer_id=zone.offer_id,
                quantity=2,
                confirmation_id=confirmation.id,
                vault=vault,
            )
    # Un gérant ne peut pas acheter « pour » un revendeur, ni voir ses lots sans droit.
    _, seller_tg = await add_member(db, org_a, Role.SELLER)
    seller = await org_a.actor(db, seller_tg)
    with pytest.raises(ForbiddenError):
        async with db.tenant(org_a.id) as session:
            await vouchers.lot_catalogue(session, seller)
    # Revendeur suspendu : achat refusé.
    async with db.tenant(org_a.id) as session:
        confirmation = await resellers.preview(
            session, owner, resellers.ResellerAction.SUSPEND, reseller.id, reason="test"
        )
        await resellers.suspend(
            session, owner, reseller.id, reason="test", confirmation_id=confirmation.id
        )
    actor = await org_a.actor(db, reseller.telegram_id)
    with pytest.raises(ForbiddenError):
        async with db.tenant(org_a.id) as session:
            await vouchers.preview_buy_lot(session, actor, offer_id=zone.offer_id, quantity=1)


async def test_two_concurrent_purchases_never_overdraw(
    db: Database, org_a: Org, vault: SecretVault
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 3_000)  # de quoi payer un seul lot de 20
    actor = await org_a.actor(db, reseller.telegram_id)
    confirmations = []
    for _ in range(2):
        async with db.tenant(org_a.id) as session:
            confirmation, _ = await vouchers.preview_buy_lot(
                session, actor, offer_id=zone.offer_id, quantity=20
            )
            confirmations.append(confirmation.id)

    async def buy(confirmation_id: uuid.UUID) -> str:
        try:
            async with db.tenant(org_a.id) as session:
                await vouchers.buy_lot(
                    session,
                    actor,
                    offer_id=zone.offer_id,
                    quantity=20,
                    confirmation_id=confirmation_id,
                    vault=vault,
                )
        except InsufficientFundsError:
            return "refused"
        return "bought"

    results = await asyncio.gather(*(buy(c) for c in confirmations))
    assert sorted(results) == ["bought", "refused"]
    wallet = await _wallet(db, org_a, reseller.id)
    assert (wallet.balance_minor, wallet.reserved_minor) == (0, 3_000)


async def test_one_configuration_change_at_a_time_per_router(
    db: Database, org_a: Org, vault: SecretVault, fake: FakeRouterGateway
) -> None:
    zone = await add_zone(db, org_a)
    gate = asyncio.Event()
    started = asyncio.Event()

    class SlowPush(actions.PushVouchers):
        async def apply(self, gateway: Any, target: RouterTarget, prepared: Any) -> Any:
            started.set()
            await gate.wait()
            return await super().apply(gateway, target, prepared)

    owner = await org_a.owner(db)
    ops = []
    for quantity in (2, 3):
        async with db.tenant(org_a.id) as session:
            confirmation, _ = await vouchers.preview_stock(
                session, owner, offer_id=zone.offer_id, quantity=quantity
            )
            batch = await vouchers.generate_stock(
                session,
                owner,
                offer_id=zone.offer_id,
                quantity=quantity,
                confirmation_id=confirmation.id,
                vault=vault,
            )
        async with db.tenant(org_a.id) as session:
            ops.append(
                (
                    await session.execute(
                        select(RouterOperation.id).where(
                            RouterOperation.params["batch_id"].astext == str(batch.id)
                        )
                    )
                ).scalar_one()
            )
    gateways = GatewayFactory(make_settings(), fake=fake)
    registry = operations.ActionRegistry([SlowPush(vault), actions.DisableVouchers(vault)])
    first = operations.OperationRunner(db, gateways, vault, registry, lease_owner="w1")
    second = operations.OperationRunner(db, gateways, vault, registry, lease_owner="w2")
    task = asyncio.create_task(first.run(org_a.id, ops[0]))
    await asyncio.wait_for(started.wait(), 10)
    assert await second.run(org_a.id, ops[1]) == "busy"  # le routeur est déjà en modification
    gate.set()
    assert await task == "succeeded"
    assert await second.run(org_a.id, ops[1]) == "succeeded"
    assert len(fake.state(zone.router_id).users) == 5


async def test_expired_lease_is_taken_over(
    db: Database, org_a: Org, vault: SecretVault, fake: FakeRouterGateway, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 1_000)
    batch_id = await _buy(db, org_a, reseller, zone, vault, quantity=2)
    async with db.tenant(org_a.id) as session:
        op = (
            await session.execute(
                select(RouterOperation).where(
                    RouterOperation.params["batch_id"].astext == str(batch_id)
                )
            )
        ).scalar_one()
        # Un worker a pris le bail puis s'est arrêté net.
        op.status, op.lease_owner, op.attempts = "running", "dead-worker", 1
        op.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        op_id = op.id
    runner = operation_runner(db, deps.gateways, vault)
    assert await runner.run_due() >= 1
    await drain(deps, org_a.id)
    async with db.tenant(org_a.id) as session:
        assert (
            await session.execute(select(RouterOperation.status).where(RouterOperation.id == op_id))
        ).scalar_one() == "succeeded"
    assert (await _batch(db, org_a, batch_id)).status == "assigned"


# ------------------------------------------------------------------- stock, lecture


async def test_stock_batch_for_counter_sales(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps, fake: FakeRouterGateway
) -> None:
    zone = await add_zone(db, org_a)
    owner = await org_a.owner(db)
    _, seller_tg = await add_member(db, org_a, Role.SELLER)
    seller = await org_a.actor(db, seller_tg)
    with pytest.raises(ForbiddenError):
        async with db.tenant(org_a.id) as session:
            await vouchers.preview_stock(session, seller, offer_id=zone.offer_id, quantity=5)
    async with db.tenant(org_a.id) as session:
        confirmation, offer = await vouchers.preview_stock(
            session, owner, offer_id=zone.offer_id, quantity=5
        )
        batch = await vouchers.generate_stock(
            session,
            owner,
            offer_id=zone.offer_id,
            quantity=5,
            confirmation_id=confirmation.id,
            vault=vault,
        )
    assert offer.price_minor == 200
    assert batch.total_amount_minor == 1_000
    async with db.tenant(org_a.id) as session:
        stock = await vouchers.stock(session, seller)
    assert [s.available for s in stock if s.offer_id == zone.offer_id] == [0]  # pas encore installé
    await drain(deps, org_a.id)
    async with db.tenant(org_a.id) as session:
        stock = await vouchers.stock(session, seller)
        view = await vouchers.get_batch(session, owner, batch.id)
    assert [s.available for s in stock if s.offer_id == zone.offer_id] == [5]
    assert (view.status, view.available, view.sold) == ("completed", 5, 0)
    notifier: Notifier = deps.notifier
    assert [c for c, _, _ in notifier.documents] == [org_a.owner_telegram_id]
    # Lecture des codes : tracée.
    async with db.tenant(org_a.id) as session:
        printable = await vouchers.printable_batch(session, owner, batch.id, vault=vault)
        logged = (
            await session.execute(
                select(func.count()).where(
                    AuditLog.action == "voucher.codes_read",
                    AuditLog.resource_id == str(batch.id),
                )
            )
        ).scalar_one()
    assert {c.code for c in printable.codes} == set(fake.state(zone.router_id).users)
    assert logged == 2  # notification + cette lecture
    # Le vendeur ne lit pas les codes d'un lot (il vend un ticket à la fois).
    with pytest.raises(NotFoundError):
        async with db.tenant(org_a.id) as session:
            await vouchers.printable_batch(session, seller, batch.id, vault=vault)


async def test_tickets_are_isolated_between_organizations(
    db: Database, org_a: Org, org_b: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 1_000)
    batch_id = await _buy(db, org_a, reseller, zone, vault, quantity=2)
    await drain(deps, org_a.id)
    owner_a = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        printable = await vouchers.printable_batch(session, owner_a, batch_id, vault=vault)
    owner_b = await org_b.owner(db)
    async with db.tenant(org_b.id) as session:
        with pytest.raises(NotFoundError):
            await vouchers.get_batch(session, owner_b, batch_id)
        with pytest.raises(NotFoundError):
            await vouchers.find_by_code(session, owner_b, printable.codes[0].code, vault=vault)
        assert (await session.execute(select(func.count()).select_from(Voucher))).scalar_one() == 0
    # Le revendeur ne voit que ses propres lots.
    other = await add_reseller(db, org_a, name="Autre")
    other_actor = await org_a.actor(db, other.telegram_id)
    async with db.tenant(org_a.id) as session:
        assert await vouchers.list_batches(session, other_actor) == []
        with pytest.raises(NotFoundError):
            await vouchers.printable_batch(session, other_actor, batch_id, vault=vault)


async def test_voucher_events_are_append_only(
    db: Database, org_a: Org, vault: SecretVault, deps: Deps
) -> None:
    zone = await add_zone(db, org_a)
    reseller = await add_reseller(db, org_a)
    await credit(db, org_a, reseller.id, 1_000)
    await _buy(db, org_a, reseller, zone, vault, quantity=1)
    await drain(deps, org_a.id)
    with pytest.raises(Exception, match=r"ajout seul|permission denied"):
        async with db.tenant(org_a.id) as session:
            await session.execute(text("UPDATE voucher_events SET to_status = 'sold'"))
    with pytest.raises(Exception, match=r"ajout seul|permission denied"):
        async with db.tenant(org_a.id) as session:
            await session.execute(text("DELETE FROM router_operation_events"))


def test_ros_user_spec_rejects_unsafe_names() -> None:
    with pytest.raises(ValueError, match="invalide"):
        RosUserSpec(name="a b;/system reset", password=None, profile="MZ-F01")  # type: ignore[arg-type]
