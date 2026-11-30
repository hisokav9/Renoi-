"""Confirmations d'actions sensibles et double validation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from mikrozone.core.errors import ApprovalError, ConfirmationError, ForbiddenError
from mikrozone.infra.db import Database
from mikrozone.modules.organizations import approvals, confirmations
from mikrozone.modules.organizations.models import ApprovalRequest
from mikrozone.tenancy import Permission, Role
from tests.conftest import Org, add_member

pytestmark = pytest.mark.integration

TTL = timedelta(minutes=5)
PAYLOAD = {"reseller": "R-0001", "amount_minor": 5000}


async def test_confirmation_happy_path_is_single_use(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        pending = await confirmations.request_confirmation(
            session, owner, "reseller.topup", PAYLOAD, ttl=TTL
        )
    async with db.tenant(org_a.id) as session:
        done = await confirmations.consume_confirmation(
            session,
            owner,
            pending.id,
            "reseller.topup",
            {"amount_minor": 5000, "reseller": "R-0001"},
        )
        assert done.status == "confirmed"
    with pytest.raises(ConfirmationError, match="déjà utilisée"):
        async with db.tenant(org_a.id) as session:
            await confirmations.consume_confirmation(
                session, owner, pending.id, "reseller.topup", PAYLOAD
            )


@pytest.mark.parametrize(
    ("action", "payload", "message"),
    [
        ("reseller.topup", {**PAYLOAD, "amount_minor": 50_000}, "ne correspond pas"),
        ("reseller.suspend", PAYLOAD, "ne correspond pas"),
    ],
)
async def test_confirmation_must_match_what_was_shown(
    db: Database, org_a: Org, action: str, payload: dict[str, object], message: str
) -> None:
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        pending = await confirmations.request_confirmation(
            session, owner, "reseller.topup", PAYLOAD, ttl=TTL
        )
    with pytest.raises(ConfirmationError, match=message):
        async with db.tenant(org_a.id) as session:
            await confirmations.consume_confirmation(session, owner, pending.id, action, payload)


async def test_confirmation_belongs_to_its_author_and_expires(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    _, manager_tg = await add_member(db, org_a, Role.MANAGER)
    manager = await org_a.actor(db, manager_tg)
    async with db.tenant(org_a.id) as session:
        pending = await confirmations.request_confirmation(session, owner, "x", PAYLOAD, ttl=TTL)
        old = await confirmations.request_confirmation(
            session, owner, "x", PAYLOAD, ttl=TTL, now=datetime.now(UTC) - timedelta(hours=1)
        )
    with pytest.raises(ConfirmationError, match="introuvable"):
        async with db.tenant(org_a.id) as session:
            await confirmations.consume_confirmation(session, manager, pending.id, "x", PAYLOAD)
    with pytest.raises(ConfirmationError, match="expirée"):
        async with db.tenant(org_a.id) as session:
            await confirmations.consume_confirmation(session, owner, old.id, "x", PAYLOAD)
    with pytest.raises(ConfirmationError, match="introuvable"):
        async with db.tenant(org_a.id) as session:
            await confirmations.consume_confirmation(session, owner, uuid.uuid4(), "x", PAYLOAD)


async def test_cancelled_confirmation_cannot_be_used(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        pending = await confirmations.request_confirmation(session, owner, "x", PAYLOAD, ttl=TTL)
        await confirmations.cancel_confirmation(session, owner, pending.id)
    with pytest.raises(ConfirmationError, match="annulée"):
        async with db.tenant(org_a.id) as session:
            await confirmations.consume_confirmation(session, owner, pending.id, "x", PAYLOAD)


async def test_four_eyes_approval(db: Database, org_a: Org) -> None:
    manager_id, manager_tg = await add_member(db, org_a, Role.MANAGER)
    owner = await org_a.owner(db)
    manager = await org_a.actor(db, manager_tg)
    subject = uuid.uuid4()
    async with db.tenant(org_a.id) as session:
        request = await approvals.request_approval(
            session,
            manager,
            action="ledger.adjustment",
            subject_type="reseller",
            subject_id=subject,
            amount_minor=75_000,
            reason="Double saisie du 28/11",
        )
    with pytest.raises(ApprovalError, match="autre personne"):
        async with db.tenant(org_a.id) as session:
            await approvals.decide_approval(session, manager, request.id, approve=True)
    async with db.tenant(org_a.id) as session:
        decided = await approvals.decide_approval(session, owner, request.id, approve=True)
        assert (decided.status, decided.decided_by) == ("approved", org_a.owner_id)
    with pytest.raises(ApprovalError, match="déjà traitée"):
        async with db.tenant(org_a.id) as session:
            await approvals.decide_approval(session, owner, request.id, approve=False)
    assert manager_id != org_a.owner_id


async def test_approver_needs_the_action_permission(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    _, manager_tg = await add_member(db, org_a, Role.MANAGER)
    manager = await org_a.actor(db, manager_tg)
    async with db.tenant(org_a.id) as session:
        request = await approvals.request_approval(
            session,
            owner,
            action="ledger.adjustment",
            subject_type="reseller",
            subject_id=uuid.uuid4(),
            reason="Correction",
        )
    assert Permission.LEDGER_ADJUST not in manager.permissions
    with pytest.raises(ForbiddenError):
        async with db.tenant(org_a.id) as session:
            await approvals.decide_approval(session, manager, request.id, approve=True)


async def test_database_enforces_four_eyes_too(db: Database, org_a: Org) -> None:
    with pytest.raises(IntegrityError, match="four_eyes"):
        async with db.tenant(org_a.id) as session:
            session.add(
                ApprovalRequest(
                    organization_id=org_a.id,
                    action="ledger.adjustment",
                    subject_type="x",
                    subject_id=uuid.uuid4(),
                    reason="r",
                    requested_by=org_a.owner_id,
                    decided_by=org_a.owner_id,
                    status="approved",
                    expires_at=datetime.now(UTC) + TTL,
                )
            )
            await session.flush()


async def test_expired_approval_and_unknown_action(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    _, manager_tg = await add_member(db, org_a, Role.MANAGER)
    manager = await org_a.actor(db, manager_tg)
    async with db.tenant(org_a.id) as session:
        request = await approvals.request_approval(
            session,
            manager,
            action="ledger.adjustment",
            subject_type="x",
            subject_id=uuid.uuid4(),
            reason="r",
            now=datetime.now(UTC) - timedelta(days=3),
        )
        with pytest.raises(ValueError, match="sans double validation"):
            await approvals.request_approval(
                session,
                manager,
                action="inconnue",
                subject_type="x",
                subject_id=uuid.uuid4(),
                reason="r",
            )
    with pytest.raises(ApprovalError, match="expirée"):
        async with db.tenant(org_a.id) as session:
            await approvals.decide_approval(session, owner, request.id, approve=True)
