"""Grand livre : équilibre, idempotence, ajout seul, soldes protégés, concurrence."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from mikrozone.core.errors import ConflictError, InsufficientFundsError, NotFoundError
from mikrozone.infra.db import Database
from mikrozone.modules.ledger import service as ledger
from mikrozone.modules.ledger.models import LedgerAccountBalance
from mikrozone.modules.ledger.service import AccountKind, Posting, TxType, transfer
from mikrozone.tenancy import ActorContext
from tests.conftest import Org

pytestmark = pytest.mark.integration


async def _setup(
    db: Database, org: Org, funds: int = 1_000
) -> tuple[ActorContext, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Un portefeuille crédité de ``funds``, sa réserve et le compte d'encaissement."""
    ctx = ActorContext.system(org.id, task="test", request_id="t")
    owner = ("reseller", uuid.uuid4())
    async with db.tenant(org.id) as session:
        wallet = await ledger.account(session, ctx, AccountKind.RESELLER_WALLET, owner=owner)
        reserved = await ledger.account(session, ctx, AccountKind.RESELLER_RESERVED, owner=owner)
        cash = await ledger.account(session, ctx, AccountKind.CASH_CLEARING)
        if funds:
            await ledger.post(
                session,
                ctx,
                Posting(TxType.TOPUP, transfer(cash.id, wallet.id, funds), f"seed:{uuid.uuid4()}"),
            )
    return ctx, wallet.id, reserved.id, cash.id


async def _balance(db: Database, org: Org, account_id: uuid.UUID) -> int:
    ctx = ActorContext.system(org.id, task="test", request_id="t")
    async with db.tenant(org.id) as session:
        return (await ledger.balances(session, ctx, [account_id]))[account_id].balance_minor


async def test_accounts_are_idempotent_and_get_their_balance_row(db: Database, org_a: Org) -> None:
    ctx = ActorContext.system(org_a.id, task="test", request_id="t")
    owner = ("reseller", uuid.uuid4())
    async with db.tenant(org_a.id) as session:
        first = await ledger.account(session, ctx, AccountKind.RESELLER_WALLET, owner=owner)
        again = await ledger.account(session, ctx, AccountKind.RESELLER_WALLET, owner=owner)
        cash = await ledger.account(session, ctx, AccountKind.CASH_CLEARING)
        found = await ledger.balances(session, ctx, [first.id, cash.id])
    assert first.id == again.id
    assert (found[first.id].balance_minor, found[first.id].floor_minor) == (0, 0)
    assert found[cash.id].floor_minor is None  # compte technique : pas de plancher


async def test_posting_replay_and_conflicting_reuse(db: Database, org_a: Org) -> None:
    ctx, wallet, reserved, cash = await _setup(db, org_a, funds=0)
    posting = Posting(TxType.TOPUP, transfer(cash, wallet, 500), "topup:recu-17")
    async with db.tenant(org_a.id) as session:
        first = await ledger.post(session, ctx, posting)
        replay = await ledger.post(session, ctx, posting)
        assert not first.replayed
        assert replay.replayed
        assert replay.transaction.id == first.transaction.id
        with pytest.raises(ConflictError, match="idempotence"):
            await ledger.post(
                session,
                ctx,
                Posting(TxType.ADJUSTMENT, transfer(cash, wallet, 1), "topup:recu-17", memo="x"),
            )
    assert await _balance(db, org_a, wallet) == 500  # crédité une seule fois
    assert reserved != wallet


def test_invalid_postings_are_refused_before_the_database() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    with pytest.raises(ValueError, match="deux écritures"):
        ledger._validate([ledger.Line(a, "debit", 1)])
    with pytest.raises(ValueError, match="déséquilibrée"):
        ledger._validate([ledger.Line(a, "debit", 2), ledger.Line(b, "credit", 1)])
    with pytest.raises(ValueError, match="positifs"):
        ledger._validate([ledger.Line(a, "debit", 0), ledger.Line(b, "credit", 0)])


async def test_no_overdraft_and_clear_error(db: Database, org_a: Org) -> None:
    ctx, wallet, reserved, _ = await _setup(db, org_a, funds=1_000)
    with pytest.raises(InsufficientFundsError) as error:
        async with db.tenant(org_a.id) as session:
            await ledger.post(
                session,
                ctx,
                Posting(TxType.RESERVE, transfer(wallet, reserved, 1_500), f"r:{uuid.uuid4()}"),
            )
    assert error.value.extra["available_minor"] == 1_000
    assert await _balance(db, org_a, wallet) == 1_000


async def test_reversal_once_and_never_of_a_reversal(db: Database, org_a: Org) -> None:
    ctx, wallet, _, _ = await _setup(db, org_a, funds=700)
    async with db.tenant(org_a.id) as session:
        seed = (await ledger.statement(session, ctx, wallet))[0]
        tx_id = (
            await session.execute(
                text("SELECT transaction_id FROM ledger_entries WHERE id = :id"),
                {"id": seed.entry_id},
            )
        ).scalar_one()
        reversal = await ledger.reverse(
            session, ctx, tx_id, reason="Erreur de saisie", idempotency_key=f"rev:{tx_id}"
        )
        with pytest.raises(ConflictError, match="déjà annulée"):
            await ledger.reverse(
                session, ctx, tx_id, reason="Encore", idempotency_key=f"rev2:{tx_id}"
            )
        with pytest.raises(ConflictError, match="ne s'annule pas"):
            await ledger.reverse(
                session, ctx, reversal.transaction.id, reason="x", idempotency_key=f"rev3:{tx_id}"
            )
        lines = await ledger.statement(session, ctx, wallet)
    assert await _balance(db, org_a, wallet) == 0
    assert [(line.type, line.amount_minor, line.balance_after_minor) for line in lines] == [
        ("reversal", -700, 0),
        ("topup", 700, 700),
    ]


async def test_application_cannot_forge_or_rewrite_balances(db: Database, org_a: Org) -> None:
    ctx, wallet, _, _ = await _setup(db, org_a, funds=100)
    for statement in (
        "UPDATE ledger_account_balances SET balance_minor = 1000000",
        "UPDATE ledger_entries SET amount_minor = 1",
        "DELETE FROM ledger_transactions",
    ):
        with pytest.raises(DBAPIError, match=r"permission denied|ajout seul"):
            async with db.tenant(org_a.id) as session:
                await session.execute(text(statement))
    with pytest.raises(DBAPIError, match="permission denied"):
        async with db.tenant(org_a.id) as session:
            await session.execute(
                text(
                    "INSERT INTO ledger_account_balances (account_id, organization_id, "
                    "balance_minor) VALUES (:a, :o, 1000000)"
                ),
                {"a": uuid.uuid4(), "o": org_a.id},
            )
    async with db.tenant(org_a.id) as session:  # le plancher (ligne de crédit) reste modifiable
        await ledger.set_floor(session, ctx, wallet, -5_000)
        floor = (
            await session.execute(
                select(LedgerAccountBalance.floor_minor).where(
                    LedgerAccountBalance.account_id == wallet
                )
            )
        ).scalar_one()
    assert floor == -5_000
    async with db.system() as session:
        assert await ledger.drift_count(session) == 0


async def test_floor_cannot_be_raised_above_current_balance(db: Database, org_a: Org) -> None:
    ctx, wallet, reserved, _ = await _setup(db, org_a, funds=0)
    async with db.tenant(org_a.id) as session:
        await ledger.set_floor(session, ctx, wallet, -300)
        await ledger.post(
            session,
            ctx,
            Posting(TxType.RESERVE, transfer(wallet, reserved, 200), f"r:{uuid.uuid4()}"),
        )
    with pytest.raises(ConflictError, match="plancher"):
        async with db.tenant(org_a.id) as session:
            await ledger.set_floor(session, ctx, wallet, 0)  # dette de 200 : refusé
    assert await _balance(db, org_a, wallet) == -200


async def test_closed_account_refuses_entries(db: Database, org_a: Org) -> None:
    ctx, wallet, reserved, _ = await _setup(db, org_a, funds=100)
    async with db.tenant(org_a.id) as session:
        await ledger.set_status(session, ctx, [wallet], "closed")
    with pytest.raises(ConflictError, match="fermé"):
        async with db.tenant(org_a.id) as session:
            await ledger.post(
                session,
                ctx,
                Posting(TxType.RESERVE, transfer(wallet, reserved, 10), f"r:{uuid.uuid4()}"),
            )


async def test_other_organization_accounts_are_unreachable(
    db: Database, org_a: Org, org_b: Org
) -> None:
    _, wallet_a, _, _ = await _setup(db, org_a, funds=100)
    ctx_b, _, reserved_b, _ = await _setup(db, org_b, funds=0)
    with pytest.raises(NotFoundError):
        async with db.tenant(org_b.id) as session:
            await ledger.post(
                session,
                ctx_b,
                Posting(TxType.RESERVE, transfer(wallet_a, reserved_b, 10), f"r:{uuid.uuid4()}"),
            )


async def test_concurrent_purchases_never_spend_twice(db: Database, org_a: Org) -> None:
    """20 achats simultanés de 100 sur un portefeuille de 1 000 : exactement 10 passent."""
    ctx, wallet, reserved, _ = await _setup(db, org_a, funds=1_000)

    async def buy() -> bool:
        try:
            async with db.tenant(org_a.id) as session:
                await ledger.post(
                    session,
                    ctx,
                    Posting(TxType.RESERVE, transfer(wallet, reserved, 100), f"lot:{uuid.uuid4()}"),
                )
        except InsufficientFundsError:
            return False
        return True

    results = await asyncio.gather(*(buy() for _ in range(20)))
    assert results.count(True) == 10
    assert await _balance(db, org_a, wallet) == 0
    assert await _balance(db, org_a, reserved) == 1_000


async def test_opposite_transfers_do_not_deadlock(db: Database, org_a: Org) -> None:
    """Transferts croisés simultanés A→B et B→A : l'ordre fixe des verrous évite l'interblocage."""
    ctx, wallet, reserved, _ = await _setup(db, org_a, funds=1_000)
    async with db.tenant(org_a.id) as session:
        await ledger.post(
            session,
            ctx,
            Posting(TxType.RESERVE, transfer(wallet, reserved, 500), f"r:{uuid.uuid4()}"),
        )

    async def move(source: uuid.UUID, target: uuid.UUID) -> None:
        async with db.tenant(org_a.id) as session:
            await ledger.post(
                session,
                ctx,
                Posting(
                    TxType.RELEASE if source == reserved else TxType.RESERVE,
                    transfer(source, target, 1),
                    f"m:{uuid.uuid4()}",
                ),
            )
            await asyncio.sleep(0.01)  # garde les verrous ouverts pour provoquer le croisement

    await asyncio.wait_for(
        asyncio.gather(
            *(move(wallet, reserved) if i % 2 else move(reserved, wallet) for i in range(30))
        ),
        timeout=30,
    )
    assert await _balance(db, org_a, wallet) + await _balance(db, org_a, reserved) == 1_000
