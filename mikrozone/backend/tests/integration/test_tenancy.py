"""Isolation multi-tenant de bout en bout, à travers les services et le rôle applicatif."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from mikrozone.core.errors import NotFoundError
from mikrozone.infra.db import Database
from mikrozone.modules.audit.models import AuditLog
from mikrozone.modules.network import service as network
from mikrozone.modules.organizations.models import Member, MemberPermission, Organization
from tests.conftest import Org, make_settings

pytestmark = pytest.mark.integration


async def test_without_tenant_context_nothing_is_visible(db: Database, org_a: Org) -> None:
    async with db.anonymous() as session:
        for model in (Organization, Member, AuditLog):
            count = (await session.execute(select(func.count()).select_from(model))).scalar()
            assert count == 0, model.__tablename__


async def test_one_organization_never_sees_another(db: Database, org_a: Org, org_b: Org) -> None:
    owner_b = await org_b.owner(db)
    async with db.tenant(org_b.id) as session:
        router_b = await network.register_router(session, owner_b, name="hAP-B")

    async with db.tenant(org_a.id) as session:
        orgs = (await session.execute(select(Organization.id))).scalars().all()
        members = (await session.execute(select(Member.organization_id))).scalars().all()
        audit = (await session.execute(select(AuditLog.organization_id))).scalars().all()
        assert orgs == [org_a.id]
        assert set(members) == {org_a.id}
        assert set(audit) == {org_a.id}
        # Cibler explicitement B ne change rien : la ligne n'existe pas pour A.
        owner_a = await org_a.owner(db)
        with pytest.raises(NotFoundError):
            await network.get_router(session, owner_a, router_b.id)


async def test_writes_into_another_organization_are_refused(
    db: Database, org_a: Org, org_b: Org
) -> None:
    with pytest.raises(DBAPIError, match="row-level security"):
        async with db.tenant(org_a.id) as session:
            session.add(Member(organization_id=org_b.id, display_name="Intrus", role="manager"))
            await session.flush()

    async with db.tenant(org_a.id) as session:
        changed = await session.execute(
            update(Member).where(Member.organization_id == org_b.id).values(display_name="Piraté")
        )
        deleted = await session.execute(delete(Member).where(Member.organization_id == org_b.id))
        assert changed.rowcount == 0
        assert deleted.rowcount == 0
    async with db.tenant(org_b.id) as session:
        names = (await session.execute(select(Member.display_name))).scalars().all()
        assert "Piraté" not in names
        assert names


async def test_composite_keys_block_cross_tenant_references(
    db: Database, org_a: Org, org_b: Org
) -> None:
    """Même avec le bon tenant, une ligne de A ne peut pas pointer vers un membre de B."""
    with pytest.raises(IntegrityError, match="foreign key"):
        async with db.tenant(org_a.id) as session:
            session.add(
                MemberPermission(
                    organization_id=org_a.id,
                    member_id=org_b.owner_id,
                    permission="network.operate",
                    granted_by=org_a.owner_id,
                )
            )
            await session.flush()


async def test_session_and_actor_must_match(db: Database, org_a: Org, org_b: Org) -> None:
    owner_a = await org_a.owner(db)
    with pytest.raises(RuntimeError, match="autre organisation"):
        async with db.tenant(org_b.id) as session:
            await network.list_routers(session, owner_a)


async def test_tenant_setting_is_scoped_to_the_transaction(db: Database, org_a: Org) -> None:
    async with db.tenant(org_a.id) as session:
        value = (await session.execute(text("SELECT current_setting('app.org_id', true)"))).scalar()
        assert value == str(org_a.id)
    async with db.anonymous() as session:
        value = (await session.execute(text("SELECT current_setting('app.org_id', true)"))).scalar()
        assert value in ("", None)


async def test_application_refuses_a_role_that_bypasses_rls(db: Database) -> None:
    await db.assert_application_role_is_restricted()  # mz_app : correct
    settings = make_settings()
    wrong = Database.from_settings(
        make_settings(database_url=settings.database_system_url)  # mz_system : BYPASSRLS
    )
    try:
        with pytest.raises(RuntimeError, match="contourne la RLS"):
            await wrong.assert_application_role_is_restricted()
    finally:
        await wrong.dispose()


async def test_unknown_member_lookups_do_not_leak(db: Database, org_a: Org) -> None:
    async with db.tenant(org_a.id) as session:
        found = (
            await session.execute(select(Member).where(Member.id == uuid.uuid4()))
        ).scalar_one_or_none()
        assert found is None
