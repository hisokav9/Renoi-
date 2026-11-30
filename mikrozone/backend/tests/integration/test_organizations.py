"""Organisations, invitations, statut des membres, permissions accordées, périmètre."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from mikrozone.core.errors import ConflictError, ForbiddenError, NotFoundError, UnauthorizedError
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import OutboxEvent
from mikrozone.modules.audit.models import AuditLog
from mikrozone.modules.network import service as network
from mikrozone.modules.organizations import service as organizations
from mikrozone.modules.organizations.models import MemberInvitation, Organization
from mikrozone.tenancy import Permission, Role
from tests.conftest import Org, add_member, create_org, new_slug, new_telegram_id

pytestmark = pytest.mark.integration


async def test_bootstrap_creates_owner_audit_and_event(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    assert owner.role is Role.OWNER
    assert owner.hotspot_scope is None
    async with db.tenant(org_a.id) as session:
        actions = (await session.execute(select(AuditLog.action))).scalars().all()
        topics = (await session.execute(select(OutboxEvent.topic))).scalars().all()
    assert "organization.create" in actions
    assert "organization.created" in topics


async def test_slug_is_unique(db: Database) -> None:
    slug = new_slug()
    await organizations.bootstrap_organization(
        db,
        name="A",
        slug=slug,
        owner_display_name="X",
        owner_telegram_user_id=new_telegram_id(),
        request_id="t",
    )
    with pytest.raises(ConflictError):
        await organizations.bootstrap_organization(
            db,
            name="B",
            slug=slug,
            owner_display_name="Y",
            owner_telegram_user_id=new_telegram_id(),
            request_id="t",
        )


async def test_invitation_links_a_telegram_account_once(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        invitation = await organizations.invite_member(
            session,
            owner,
            display_name="Boutique Kalley",
            role=Role.RESELLER,
            ttl=timedelta(hours=1),
        )
        stored = (
            await session.execute(
                select(MemberInvitation).where(MemberInvitation.member_id == invitation.member_id)
            )
        ).scalar_one()
    assert invitation.token.encode() not in stored.token_sha256  # seule l'empreinte est stockée
    assert len(invitation.token) <= 64  # paramètre /start de Telegram

    telegram_id = new_telegram_id()
    membership = await organizations.accept_invitation(
        db, invitation.token, telegram_id, request_id="t"
    )
    assert membership.role is Role.RESELLER
    with pytest.raises(ConflictError, match="déjà utilisée"):
        await organizations.accept_invitation(
            db, invitation.token, new_telegram_id(), request_id="t"
        )
    reseller = await org_a.actor(db, telegram_id)
    assert reseller.permissions == frozenset(
        {Permission.VOUCHERS_READ_OWN, Permission.RESELLERS_BUY_LOT, Permission.REPORTS_OWN}
    )


async def test_invitation_errors(db: Database, org_a: Org) -> None:
    owner = await org_a.owner(db)
    with pytest.raises(NotFoundError):
        await organizations.accept_invitation(
            db, "jeton-inconnu", new_telegram_id(), request_id="t"
        )
    async with db.tenant(org_a.id) as session:
        expired = await organizations.invite_member(
            session,
            owner,
            display_name="Tard",
            role=Role.SELLER,
            ttl=timedelta(minutes=5),
            now=datetime.now(UTC) - timedelta(hours=1),
        )
        second = await organizations.invite_member(
            session, owner, display_name="Doublon", role=Role.SELLER, ttl=timedelta(hours=1)
        )
    with pytest.raises(ConflictError, match="expirée"):
        await organizations.accept_invitation(db, expired.token, new_telegram_id(), request_id="t")
    # Le propriétaire est déjà membre : son compte Telegram ne peut pas prendre une 2e identité.
    with pytest.raises(ConflictError, match="déjà membre"):
        await organizations.accept_invitation(
            db, second.token, org_a.owner_telegram_id, request_id="t"
        )


async def test_same_telegram_account_in_two_organizations(
    db: Database, org_a: Org, org_b: Org
) -> None:
    _, telegram_id = await add_member(db, org_a, Role.RESELLER)
    owner_b = await org_b.owner(db)
    async with db.tenant(org_b.id) as session:
        invitation = await organizations.invite_member(
            session,
            owner_b,
            display_name="Même personne",
            role=Role.MANAGER,
            ttl=timedelta(hours=1),
        )
    await organizations.accept_invitation(db, invitation.token, telegram_id, request_id="t")
    memberships = await organizations.memberships_for_telegram(db, telegram_id)
    assert {(m.organization_id, m.role) for m in memberships} == {
        (org_a.id, Role.RESELLER),
        (org_b.id, Role.MANAGER),
    }
    # Le contexte est propre à chaque organisation.
    assert (await org_a.actor(db, telegram_id)).role is Role.RESELLER
    assert (await org_b.actor(db, telegram_id)).role is Role.MANAGER


async def test_hierarchy_rules(db: Database, org_a: Org) -> None:
    manager_id, manager_tg = await add_member(db, org_a, Role.MANAGER)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await organizations.grant_permission(session, owner, manager_id, Permission.MEMBERS_MANAGE)
    manager = await org_a.actor(db, manager_tg)
    assert Permission.MEMBERS_MANAGE in manager.permissions

    async with db.tenant(org_a.id) as session:
        with pytest.raises(ForbiddenError, match="rôle inférieur"):
            await organizations.invite_member(
                session,
                manager,
                display_name="Autre manager",
                role=Role.MANAGER,
                ttl=timedelta(hours=1),
            )
        with pytest.raises(ForbiddenError, match="propriétaire"):
            await organizations.invite_member(
                session, owner, display_name="Second", role=Role.OWNER, ttl=timedelta(hours=1)
            )
        with pytest.raises(ForbiddenError, match="égal ou supérieur"):
            await organizations.change_member_status(
                session, manager, org_a.owner_id, "suspended", reason="test"
            )
        with pytest.raises(ForbiddenError, match="propre compte"):
            await organizations.change_member_status(
                session, owner, org_a.owner_id, "suspended", reason="test"
            )
    # Un manager habilité gère un vendeur.
    seller_id, _ = await add_member(db, org_a, Role.SELLER, inviter=manager)
    async with db.tenant(org_a.id) as session:
        member = await organizations.change_member_status(
            session, manager, seller_id, "suspended", reason="Absence"
        )
    assert member.status == "suspended"


async def test_suspension_is_effective_immediately_and_reversible(db: Database, org_a: Org) -> None:
    member_id, telegram_id = await add_member(db, org_a, Role.RESELLER)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await organizations.change_member_status(
            session, owner, member_id, "suspended", reason="Impayé"
        )
    with pytest.raises(ForbiddenError, match="suspendu"):
        await org_a.actor(db, telegram_id)
    async with db.tenant(org_a.id) as session:
        await organizations.change_member_status(
            session, owner, member_id, "active", reason="Régularisé"
        )
    assert (await org_a.actor(db, telegram_id)).role is Role.RESELLER
    async with db.tenant(org_a.id) as session:
        removed = await organizations.change_member_status(
            session, owner, member_id, "removed", reason="Fin"
        )
        assert removed.telegram_user_id is None  # compte Telegram détaché, historique conservé
        with pytest.raises(ConflictError):
            await organizations.change_member_status(
                session, owner, member_id, "active", reason="x"
            )
    with pytest.raises(UnauthorizedError):
        await org_a.actor(db, telegram_id)


async def test_only_grantable_permissions_can_be_granted(db: Database, org_a: Org) -> None:
    support_id, support_tg = await add_member(db, org_a, Role.SUPPORT)
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        await organizations.grant_permission(session, owner, support_id, Permission.NETWORK_OPERATE)
        for forbidden in (Permission.RESELLERS_WALLET_READ_ANY, Permission.LEDGER_ADJUST):
            with pytest.raises(ForbiddenError, match="non accordable"):
                await organizations.grant_permission(session, owner, support_id, forbidden)
    support = await org_a.actor(db, support_tg)
    assert Permission.NETWORK_OPERATE in support.permissions
    assert Permission.RESELLERS_WALLET_READ_ANY not in support.permissions
    async with db.tenant(org_a.id) as session:
        await organizations.revoke_permission(
            session, owner, support_id, Permission.NETWORK_OPERATE
        )
    assert Permission.NETWORK_OPERATE not in (await org_a.actor(db, support_tg)).permissions


async def test_hotspot_scope_limits_visible_zones(db: Database, org_a: Org, org_b: Org) -> None:
    owner = await org_a.owner(db)
    async with db.tenant(org_a.id) as session:
        router = await network.register_router(session, owner, name="hAP-centre")
        zone_1 = await network.create_hotspot(
            session,
            owner,
            router_id=router.id,
            name="Marché",
            ros_server_name="hotspot1",
            ros_profile_name="hsprof1",
        )
        await network.create_hotspot(
            session,
            owner,
            router_id=router.id,
            name="Gare",
            ros_server_name="hotspot2",
            ros_profile_name="hsprof2",
        )
    owner_b = await org_b.owner(db)
    async with db.tenant(org_b.id) as session:
        router_b = await network.register_router(session, owner_b, name="hAP-B")
        zone_b = await network.create_hotspot(
            session,
            owner_b,
            router_id=router_b.id,
            name="B",
            ros_server_name="hotspot1",
            ros_profile_name="hsprof1",
        )
    support_id, support_tg = await add_member(db, org_a, Role.SUPPORT)
    async with db.tenant(org_a.id) as session:
        await organizations.set_hotspot_scope(session, owner, support_id, [zone_1.id])
    support = await org_a.actor(db, support_tg)
    assert support.hotspot_scope == frozenset({zone_1.id})
    async with db.tenant(org_a.id) as session:
        visible = await network.list_hotspots(session, support)
        assert [z.name for z in visible] == ["Marché"]
        all_zones = await network.list_hotspots(session, owner)
        assert {z.name for z in all_zones} == {"Marché", "Gare"}
    with pytest.raises(NotFoundError, match="Zone"):
        async with db.tenant(org_a.id) as session:
            await organizations.set_hotspot_scope(session, owner, support_id, [zone_b.id])


async def test_suspended_organization_blocks_its_members(db: Database) -> None:
    org = await create_org(db)
    async with db.tenant(org.id) as session:
        await session.execute(
            update(Organization).where(Organization.id == org.id).values(status="suspended")
        )
    with pytest.raises(ForbiddenError, match="Organisation suspendue"):
        await org.owner(db)
    assert await organizations.memberships_for_telegram(db, org.owner_telegram_id) == []
