"""Revendeurs : critères d'acceptation de la spécification V2.1 §6 et décisions du client
(prêt autorisé, commissions au solde, double validation à 50 000 FCFA)."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select

from mikrozone.bot.notifications import LogNotifier
from mikrozone.core.errors import (
    ConfirmationError,
    ConflictError,
    ForbiddenError,
    InsufficientFundsError,
    NotFoundError,
)
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import InMemoryDispatcher, OutboxRelay
from mikrozone.infra.secrets import SecretVault
from mikrozone.mikrotik.factory import GatewayFactory
from mikrozone.modules.audit.models import AuditLog
from mikrozone.modules.ledger import service as ledger
from mikrozone.modules.organizations import approvals
from mikrozone.modules.organizations import service as organizations
from mikrozone.modules.organizations.org_settings import update_organization_settings
from mikrozone.modules.resellers import service as resellers
from mikrozone.modules.resellers.service import ResellerAction
from mikrozone.tenancy import ActorContext, Permission, Role
from mikrozone.worker import dispatch
from tests.conftest import (
    Deps,
    Org,
    ResellerFixture,
    add_member,
    add_reseller,
    credit,
    make_settings,
    new_telegram_id,
)

pytestmark = pytest.mark.integration

LOT = "voucher_batch"


async def _wallet(db: Database, org: Org, reseller_id: uuid.UUID) -> resellers.WalletView:
    async with db.tenant(org.id) as session:
        return await resellers.wallet(session, await org.owner(db), reseller_id)


async def _reserve(db: Database, org: Org, r: ResellerFixture, amount: int) -> uuid.UUID:
    reference = uuid.uuid4()
    actor = await org.actor(db, r.telegram_id)
    async with db.tenant(org.id) as session:
        await resellers.reserve(
            session, actor, r.id, amount_minor=amount, reference=(LOT, reference)
        )
    return reference


async def _confirmed(
    db: Database,
    org: Org,
    actor: ActorContext,
    action: ResellerAction,
    reseller_id: uuid.UUID,
    **values: object,
) -> uuid.UUID:
    async with db.tenant(org.id) as session:
        return (await resellers.preview(session, actor, action, reseller_id, **values)).id


# ------------------------------------------------------------------ cycle de vie


async def test_reseller_is_pending_until_telegram_link_then_active(
    db: Database, org_a: Org, vault: SecretVault
) -> None:
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        first = await resellers.create_reseller(session, owner, display_name="Boutique Kalley")
        second = await resellers.create_reseller(session, owner, display_name="Cabine Gare")
    assert (first.reseller.code, second.reseller.code) == ("R-0001", "R-0002")
    assert first.reseller.status == "pending"

    await organizations.accept_invitation(
        db, first.invitation.token, new_telegram_id(), request_id="t"
    )
    # Le relais publie « member.joined » ; le consommateur active le revendeur.
    sink = InMemoryDispatcher()
    while await OutboxRelay(db, sink, batch_size=500).run_once():
        pass
    for event in sink.events:
        if event.topic == "member.joined" and event.organization_id == org_a.id:
            deps = Deps(db, LogNotifier(), vault, GatewayFactory(make_settings()))
            await dispatch.handle(deps, event)
            await dispatch.handle(deps, event)  # livré deux fois : sans effet de plus
    assert (await _wallet(db, org_a, first.reseller.id)).status == "active"
    assert (await _wallet(db, org_a, second.reseller.id)).status == "pending"


async def test_who_may_create_resellers(db: Database, org_a: Org) -> None:
    manager_id, manager_tg = await add_member(db, org_a, Role.MANAGER)
    _, seller_tg = await add_member(db, org_a, Role.SELLER)
    seller = await org_a.actor(db, seller_tg)
    with pytest.raises(ForbiddenError):
        async with db.tenant(org_a.id) as session:
            await resellers.create_reseller(session, seller, display_name="X")
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await organizations.grant_permission(
            session, owner, manager_id, Permission.RESELLERS_MANAGE
        )
    manager = await org_a.actor(db, manager_tg)
    reseller = await add_reseller(db, org_a, by=manager, name="Créé par le manager")
    assert reseller.code.startswith("R-")


# ------------------------------------------- « un revendeur ne voit que ses données »


async def test_reseller_sees_only_its_own_wallet(db: Database, org_a: Org, org_b: Org) -> None:
    alice = await add_reseller(db, org_a, name="Alice")
    bob = await add_reseller(db, org_a, name="Bob")
    await credit(db, org_a, alice.id, 2_000)
    alice_ctx = await org_a.actor(db, alice.telegram_id)
    _, support_tg = await add_member(db, org_a, Role.SUPPORT)
    support = await org_a.actor(db, support_tg)
    async with db.tenant(org_a.id) as session:
        own = await resellers.wallet_for_member(session, alice_ctx)
        assert own.balance_minor == 2_000
        for intruder, target in ((alice_ctx, bob.id), (support, alice.id)):
            with pytest.raises(NotFoundError):
                await resellers.wallet(session, intruder, target)
            with pytest.raises(NotFoundError):
                await resellers.statement(session, intruder, target)
    # Un propriétaire ne voit que les revendeurs de son organisation.
    with pytest.raises(NotFoundError):
        async with db.tenant(org_b.id) as session:
            await resellers.wallet(session, await org_b.owner(db), alice.id)


# ---------------------------------------------------------------------- rechargements


async def test_reseller_declares_owner_confirms(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    reseller = await org_a.actor(db, r.telegram_id)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        topup = await resellers.declare_topup(
            session,
            reseller,
            r.id,
            amount_minor=10_000,
            method="manual_transfer",
            external_reference="AIRTEL-TX-88123",
            idempotency_key="decl-1",
        )
        same = await resellers.declare_topup(
            session,
            reseller,
            r.id,
            amount_minor=10_000,
            method="manual_transfer",
            external_reference="AIRTEL-TX-88123",
            idempotency_key="decl-1",
        )
        assert same.id == topup.id  # message renvoyé deux fois : une seule déclaration
        with pytest.raises(ConflictError, match="déjà été déclarée"):
            await resellers.declare_topup(
                session,
                reseller,
                r.id,
                amount_minor=10_000,
                method="manual_transfer",
                external_reference="AIRTEL-TX-88123",
                idempotency_key="decl-2",
            )
        with pytest.raises(ForbiddenError):  # le revendeur ne valide pas lui-même
            await resellers.approve_topup(session, reseller, topup.id, confirmation_id=uuid.uuid4())
        confirmation = await resellers.preview_topup(
            session, owner, topup.id, ResellerAction.TOPUP_APPROVE
        )
        outcome = await resellers.approve_topup(
            session, owner, topup.id, confirmation_id=confirmation.id
        )
        assert outcome.status == "approved"
    with pytest.raises(ConflictError, match="déjà"):
        async with db.tenant(org_a.id) as session:
            again = await resellers.preview_topup(
                session, owner, topup.id, ResellerAction.TOPUP_APPROVE
            )
            await resellers.approve_topup(session, owner, topup.id, confirmation_id=again.id)
    assert (await _wallet(db, org_a, r.id)).balance_minor == 10_000


async def test_confirmation_must_match_the_topup(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        small = await resellers.declare_topup(
            session,
            owner,
            r.id,
            amount_minor=1_000,
            method="manual_cash",
            external_reference="R1",
            idempotency_key="k1",
        )
        large = await resellers.declare_topup(
            session,
            owner,
            r.id,
            amount_minor=9_000,
            method="manual_cash",
            external_reference="R2",
            idempotency_key="k2",
        )
        confirmation = await resellers.preview_topup(
            session, owner, small.id, ResellerAction.TOPUP_APPROVE
        )
    with pytest.raises(ConfirmationError, match="ne correspond pas"):
        async with db.tenant(org_a.id) as session:
            await resellers.approve_topup(session, owner, large.id, confirmation_id=confirmation.id)


async def test_second_person_required_above_threshold(db: Database, org_a: Org) -> None:
    manager_id, manager_tg = await add_member(db, org_a, Role.MANAGER)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await organizations.grant_permission(
            session, owner, manager_id, Permission.RESELLERS_TOPUP_APPROVE
        )
    manager = await org_a.actor(db, manager_tg)
    r = await add_reseller(db, org_a)
    async with db.tenant(org_a.id) as session:
        topup = await resellers.declare_topup(
            session,
            manager,
            r.id,
            amount_minor=100_000,
            method="manual_cash",
            external_reference="CAISSE-7",
            idempotency_key="big-1",
        )
        confirmation = await resellers.preview_topup(
            session, manager, topup.id, ResellerAction.TOPUP_APPROVE
        )
        pending = await resellers.approve_topup(
            session, manager, topup.id, confirmation_id=confirmation.id
        )
    assert pending.status == "awaiting_second_approval"
    assert (await _wallet(db, org_a, r.id)).balance_minor == 0  # rien n'est crédité

    async with db.tenant(org_a.id) as session:
        with pytest.raises(Exception, match="autre personne"):
            await approvals.decide_approval(
                session, manager, pending.approval_request_id, approve=True
            )
    async with db.tenant(org_a.id) as session:
        await approvals.decide_approval(session, owner, pending.approval_request_id, approve=True)
    async with db.tenant(org_a.id) as session:
        confirmation = await resellers.preview_topup(
            session, manager, topup.id, ResellerAction.TOPUP_APPROVE
        )
        done = await resellers.approve_topup(
            session,
            manager,
            topup.id,
            confirmation_id=confirmation.id,
            approval_request_id=pending.approval_request_id,
        )
    assert done.status == "approved"
    assert (await _wallet(db, org_a, r.id)).balance_minor == 100_000


async def test_single_approver_organization_is_waived_but_traced(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    await credit(db, org_a, r.id, 75_000)  # le propriétaire est seul habilité
    assert (await _wallet(db, org_a, r.id)).balance_minor == 75_000
    async with db.tenant(org_a.id) as session:
        waived = (
            (
                await session.execute(
                    select(AuditLog.action).where(AuditLog.action == "approval.waived")
                )
            )
            .scalars()
            .all()
        )
    assert waived == ["approval.waived"]


async def test_cancelling_a_topup_writes_the_inverse_entry(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        topup = await resellers.declare_topup(
            session,
            owner,
            r.id,
            amount_minor=3_000,
            method="manual_cash",
            external_reference="ERREUR",
            idempotency_key="err",
        )
        c = await resellers.preview_topup(session, owner, topup.id, ResellerAction.TOPUP_APPROVE)
        await resellers.approve_topup(session, owner, topup.id, confirmation_id=c.id)
        c = await resellers.preview_topup(session, owner, topup.id, ResellerAction.TOPUP_CANCEL)
        cancelled = await resellers.cancel_topup(
            session, owner, topup.id, reason="Mauvais revendeur", confirmation_id=c.id
        )
        assert cancelled.status == "cancelled"
        lines = await resellers.statement(session, owner, r.id)
    assert [(line.type, line.amount_minor) for line in lines] == [
        ("reversal", -3_000),
        ("topup", 3_000),
    ]
    assert (await _wallet(db, org_a, r.id)).balance_minor == 0


async def test_spent_topup_cannot_be_cancelled(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        topup = await resellers.declare_topup(
            session,
            owner,
            r.id,
            amount_minor=2_000,
            method="manual_cash",
            external_reference="R-SPENT",
            idempotency_key="spent",
        )
        c = await resellers.preview_topup(session, owner, topup.id, ResellerAction.TOPUP_APPROVE)
        await resellers.approve_topup(session, owner, topup.id, confirmation_id=c.id)
    await _reserve(db, org_a, r, 1_500)
    with pytest.raises(InsufficientFundsError):
        async with db.tenant(org_a.id) as session:
            c = await resellers.preview_topup(session, owner, topup.id, ResellerAction.TOPUP_CANCEL)
            await resellers.cancel_topup(session, owner, topup.id, reason="x", confirmation_id=c.id)


# ------------------------------------------------------------------ prêt (crédit)


async def test_credit_line_lets_reseller_buy_before_paying(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    owner = await org_a.owner(db)
    with pytest.raises(InsufficientFundsError):  # sans prêt : rien à dépenser
        await _reserve(db, org_a, r, 1_000)
    confirmation = await _confirmed(
        db, org_a, owner, ResellerAction.CREDIT_LIMIT, r.id, limit_minor=20_000
    )
    async with db.tenant(org_a.id) as session:
        outcome = await resellers.set_credit_limit(
            session, owner, r.id, limit_minor=20_000, confirmation_id=confirmation
        )
    assert outcome.status == "not_required"  # 20 000 < seuil de 50 000
    await _reserve(db, org_a, r, 15_000)
    view = await _wallet(db, org_a, r.id)
    assert (view.balance_minor, view.debt_minor, view.spendable_minor) == (-15_000, 15_000, 5_000)
    with pytest.raises(InsufficientFundsError):
        await _reserve(db, org_a, r, 6_000)  # au-delà du plafond
    # Plafond abaissé sous la dette : refusé.
    lower = await _confirmed(
        db, org_a, owner, ResellerAction.CREDIT_LIMIT, r.id, limit_minor=10_000
    )
    with pytest.raises(ConflictError, match="dette"):
        async with db.tenant(org_a.id) as session:
            await resellers.set_credit_limit(
                session, owner, r.id, limit_minor=10_000, confirmation_id=lower
            )
    await credit(db, org_a, r.id, 15_000)  # le revendeur rembourse
    view = await _wallet(db, org_a, r.id)
    assert (view.balance_minor, view.debt_minor, view.spendable_minor) == (0, 0, 20_000)


async def test_credit_can_be_disabled_for_the_organization(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await update_organization_settings(session, owner, credit_lines_enabled=False)
    confirmation = await _confirmed(
        db, org_a, owner, ResellerAction.CREDIT_LIMIT, r.id, limit_minor=5_000
    )
    with pytest.raises(ForbiddenError, match="désactivé"):
        async with db.tenant(org_a.id) as session:
            await resellers.set_credit_limit(
                session, owner, r.id, limit_minor=5_000, confirmation_id=confirmation
            )


# -------------------------------------------- achats : réservation, capture, libération


async def test_failed_lot_releases_and_capture_release_exclude(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    await credit(db, org_a, r.id, 5_000)
    owner = await org_a.owner(db)
    failed_lot = await _reserve(db, org_a, r, 2_000)
    assert (await _wallet(db, org_a, r.id)).reserved_minor == 2_000
    async with db.tenant(org_a.id) as session:
        await resellers.release(session, owner, r.id, reference=(LOT, failed_lot))
        with pytest.raises(ConflictError, match="libérée"):
            await resellers.capture(session, owner, r.id, reference=(LOT, failed_lot))
    view = await _wallet(db, org_a, r.id)
    assert (view.balance_minor, view.reserved_minor) == (5_000, 0)  # lot échoué : rien perdu

    good_lot = await _reserve(db, org_a, r, 3_000)
    async with db.tenant(org_a.id) as session:
        first = await resellers.capture(session, owner, r.id, reference=(LOT, good_lot))
        replay = await resellers.capture(session, owner, r.id, reference=(LOT, good_lot))
        assert replay.replayed
        assert replay.transaction.id == first.transaction.id
        with pytest.raises(ConflictError, match="capturée"):
            await resellers.release(session, owner, r.id, reference=(LOT, good_lot))
    view = await _wallet(db, org_a, r.id)
    assert (view.balance_minor, view.reserved_minor) == (2_000, 0)


async def test_concurrent_purchases_by_the_same_reseller(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    await credit(db, org_a, r.id, 1_000)
    actor = await org_a.actor(db, r.telegram_id)

    async def buy() -> bool:
        try:
            async with db.tenant(org_a.id) as session:
                await resellers.reserve(
                    session, actor, r.id, amount_minor=800, reference=(LOT, uuid.uuid4())
                )
        except InsufficientFundsError:
            return False
        return True

    assert sorted(await asyncio.gather(buy(), buy())) == [False, True]
    view = await _wallet(db, org_a, r.id)
    assert (view.balance_minor, view.reserved_minor) == (200, 800)


async def test_suspended_reseller_cannot_buy(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    await credit(db, org_a, r.id, 1_000)
    owner = await org_a.owner(db)
    confirmation = await _confirmed(db, org_a, owner, ResellerAction.SUSPEND, r.id, reason="Impayé")
    async with db.tenant(org_a.id) as session:
        await resellers.suspend(session, owner, r.id, reason="Impayé", confirmation_id=confirmation)
    with pytest.raises(ForbiddenError, match="suspended"):
        await _reserve(db, org_a, r, 100)
    async with db.tenant(org_a.id) as session:
        await resellers.reactivate(session, owner, r.id)
    await _reserve(db, org_a, r, 100)


async def test_daily_purchase_limit(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    await credit(db, org_a, r.id, 10_000)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await resellers.set_limits(session, owner, r.id, daily_purchase_limit_minor=3_000)
    await _reserve(db, org_a, r, 2_000)
    with pytest.raises(ForbiddenError, match="journalier") as error:
        await _reserve(db, org_a, r, 1_500)
    assert error.value.extra["remaining_minor"] == 1_000
    await _reserve(db, org_a, r, 1_000)


# ---------------------------------------------------------------- corrections, fermeture


async def test_adjustments_need_reason_permission_and_respect_balance(
    db: Database, org_a: Org
) -> None:
    r = await add_reseller(db, org_a)
    owner = await org_a.owner(db)
    _, manager_tg = await add_member(db, org_a, Role.MANAGER)
    manager = await org_a.actor(db, manager_tg)
    with pytest.raises(ForbiddenError):
        async with db.tenant(org_a.id) as session:
            await resellers.adjust_wallet(
                session, manager, r.id, amount_minor=500, reason="x", confirmation_id=uuid.uuid4()
            )
    plus = await _confirmed(
        db, org_a, owner, ResellerAction.ADJUST, r.id, amount_minor=500, reason="Geste commercial"
    )
    async with db.tenant(org_a.id) as session:
        await resellers.adjust_wallet(
            session, owner, r.id, amount_minor=500, reason="Geste commercial", confirmation_id=plus
        )
    minus = await _confirmed(
        db, org_a, owner, ResellerAction.ADJUST, r.id, amount_minor=-900, reason="Double saisie"
    )
    with pytest.raises(InsufficientFundsError):
        async with db.tenant(org_a.id) as session:
            await resellers.adjust_wallet(
                session,
                owner,
                r.id,
                amount_minor=-900,
                reason="Double saisie",
                confirmation_id=minus,
            )
    assert (await _wallet(db, org_a, r.id)).balance_minor == 500


async def test_closing_requires_a_settled_wallet(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    await credit(db, org_a, r.id, 700)
    owner = await org_a.owner(db)
    first = await _confirmed(db, org_a, owner, ResellerAction.CLOSE, r.id, reason="Fin de contrat")
    with pytest.raises(ConflictError, match="non soldé"):
        async with db.tenant(org_a.id) as session:
            await resellers.close(
                session, owner, r.id, reason="Fin de contrat", confirmation_id=first
            )
    payout = await _confirmed(
        db,
        org_a,
        owner,
        ResellerAction.ADJUST,
        r.id,
        amount_minor=-700,
        reason="Avoir reversé en espèces",
    )
    async with db.tenant(org_a.id) as session:
        await resellers.adjust_wallet(
            session,
            owner,
            r.id,
            amount_minor=-700,
            reason="Avoir reversé en espèces",
            confirmation_id=payout,
        )
    second = await _confirmed(db, org_a, owner, ResellerAction.CLOSE, r.id, reason="Fin de contrat")
    async with db.tenant(org_a.id) as session:
        closed = await resellers.close(
            session, owner, r.id, reason="Fin de contrat", confirmation_id=second
        )
    assert closed.status == "closed"
    with pytest.raises(ConflictError, match="fermé"):
        await credit(db, org_a, r.id, 100)


async def test_balances_always_recompute_from_the_ledger(db: Database) -> None:
    """Après tous les scénarios ci-dessus : soldes tenus = soldes recalculés, partout."""
    async with db.system() as session:
        assert await ledger.drift_count(session) == 0


# --------------------------------------------------------------- compléments de couverture


async def test_zones_limits_and_lifecycle_errors(db: Database, org_a: Org, org_b: Org) -> None:
    from mikrozone.modules.network import service as network  # noqa: PLC0415

    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        router = await network.register_router(session, owner, name="hAP-zones")
        zone = await network.create_hotspot(
            session,
            owner,
            router_id=router.id,
            name="Marché",
            ros_server_name="hotspot1",
            ros_profile_name="hsprof1",
        )
    owner_b = await org_b.owner(db)
    async with db.tenant(org_b.id) as session:
        router_b = await network.register_router(session, owner_b, name="hAP-b")
        zone_b = await network.create_hotspot(
            session,
            owner_b,
            router_id=router_b.id,
            name="B",
            ros_server_name="hotspot1",
            ros_profile_name="hsprof1",
        )
    r = await add_reseller(db, org_a)
    async with db.tenant(org_a.id) as session:
        await resellers.set_hotspots(session, owner, r.id, [zone.id])
        assert await resellers.hotspots(session, owner, r.id) == [zone.id]
        with pytest.raises(ValueError, match="≥ 1"):
            await resellers.set_limits(session, owner, r.id, max_lot_quantity=0)
        updated = await resellers.set_limits(session, owner, r.id, max_lot_quantity=50)
        assert updated.max_lot_quantity == 50
        with pytest.raises(ConflictError, match="suspendu"):
            await resellers.reactivate(session, owner, r.id)
    with pytest.raises(NotFoundError, match="Zone"):
        async with db.tenant(org_a.id) as session:
            await resellers.set_hotspots(session, owner, r.id, [zone_b.id])
    _, seller_tg = await add_member(db, org_a, Role.SELLER)
    with pytest.raises(NotFoundError, match="Aucun compte revendeur"):
        async with db.tenant(org_a.id) as session:
            await resellers.wallet_for_member(session, await org_a.actor(db, seller_tg))


async def test_rejected_topup_credits_nothing(db: Database, org_a: Org) -> None:
    r = await add_reseller(db, org_a)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        topup = await resellers.declare_topup(
            session,
            owner,
            r.id,
            amount_minor=4_000,
            method="manual_cash",
            external_reference="FAUX",
            idempotency_key="rej",
        )
        rejected = await resellers.reject_topup(session, owner, topup.id, reason="Reçu illisible")
        assert rejected.status == "rejected"
        with pytest.raises(ConflictError):
            await resellers.reject_topup(session, owner, topup.id, reason="encore")
        with pytest.raises(ValueError, match="Montant"):
            await resellers.declare_topup(
                session,
                owner,
                r.id,
                amount_minor=0,
                method="manual_cash",
                external_reference="Z",
                idempotency_key="zero",
            )
    assert (await _wallet(db, org_a, r.id)).balance_minor == 0


async def test_an_approval_serves_only_once(db: Database, org_a: Org) -> None:
    manager_id, manager_tg = await add_member(db, org_a, Role.MANAGER)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await organizations.grant_permission(
            session, owner, manager_id, Permission.RESELLERS_MANAGE
        )
    manager = await org_a.actor(db, manager_tg)
    r = await add_reseller(db, org_a)
    first = await _confirmed(
        db, org_a, manager, ResellerAction.CREDIT_LIMIT, r.id, limit_minor=60_000
    )
    async with db.tenant(org_a.id) as session:
        pending = await resellers.set_credit_limit(
            session, manager, r.id, limit_minor=60_000, confirmation_id=first
        )
    assert pending.status == "pending"  # 60 000 ≥ seuil, le propriétaire peut valider
    async with db.tenant(org_a.id) as session:
        await approvals.decide_approval(session, owner, pending.approval_request_id, approve=True)
    second = await _confirmed(
        db, org_a, manager, ResellerAction.CREDIT_LIMIT, r.id, limit_minor=60_000
    )
    async with db.tenant(org_a.id) as session:
        done = await resellers.set_credit_limit(
            session,
            manager,
            r.id,
            limit_minor=60_000,
            confirmation_id=second,
            approval_request_id=pending.approval_request_id,
        )
    assert done.status == "approved"
    assert (await _wallet(db, org_a, r.id)).credit_limit_minor == 60_000
    # La même validation ne couvre pas une autre opération (autre montant).
    third = await _confirmed(
        db, org_a, manager, ResellerAction.CREDIT_LIMIT, r.id, limit_minor=90_000
    )
    with pytest.raises(Exception, match="autre opération"):
        async with db.tenant(org_a.id) as session:
            await resellers.set_credit_limit(
                session,
                manager,
                r.id,
                limit_minor=90_000,
                confirmation_id=third,
                approval_request_id=pending.approval_request_id,
            )
