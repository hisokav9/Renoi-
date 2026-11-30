"""Le schéma produit par les migrations : RLS, droits, concordance avec les modèles et avec le
schéma de référence validé (docs/v2/schema/schema_v2.sql)."""

from __future__ import annotations

import uuid
from pathlib import Path

import asyncpg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from mikrozone.infra.db import Database
from mikrozone.models import Base
from tests.conftest import ADMIN_URL, MIGRATOR_URL

pytestmark = pytest.mark.integration

REFERENCE_SQL = Path(__file__).resolve().parents[3] / "docs" / "v2" / "schema" / "schema_v2.sql"
PLATFORM_TABLES = {"platform_staff", "alembic_version"}  # sans organisation, sans RLS


def _plain(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


async def test_every_tenant_table_has_forced_rls_and_a_policy(db: Database) -> None:
    async with db.system() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT c.relname,
                           c.relrowsecurity AND c.relforcerowsecurity AS forced,
                           EXISTS (SELECT 1 FROM pg_policies p
                                    WHERE p.tablename = c.relname
                                      AND p.policyname = 'tenant_isolation') AS policy
                      FROM pg_class c
                     WHERE c.relkind = 'r' AND c.relnamespace = 'public'::regnamespace
                    """
                )
            )
        ).all()
    unprotected = {r.relname for r in rows if not (r.forced and r.policy)}
    assert unprotected == PLATFORM_TABLES
    assert len(rows) == len(Base.metadata.tables) + 1  # + alembic_version


async def test_application_role_privileges(db: Database) -> None:
    async with db.system() as session:

        def has(table: str, privilege: str) -> object:
            return session.execute(
                text("SELECT has_table_privilege('mz_app', :t, :p)"), {"t": table, "p": privilege}
            )

        assert (await has("members", "UPDATE")).scalar() is True
        assert (await has("audit_logs", "INSERT")).scalar() is True
        for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
            assert (await has("audit_logs", privilege)).scalar() is False, privilege
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert (await has("platform_staff", privilege)).scalar() is False, privilege
        assert (await has("platform_staff", "SELECT")).scalar() is True
        public = (
            await session.execute(
                text(
                    "SELECT has_function_privilege('public', "
                    "'iam_memberships_for_telegram(bigint)', 'EXECUTE')"
                )
            )
        ).scalar()
        assert public is False  # fonction d'entrée : rôles MikroZone seulement


async def test_models_match_migrations(db: Database) -> None:
    engine = create_async_engine(MIGRATOR_URL, poolclass=NullPool)

    def diff(conn: Connection) -> list[object]:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        return list(compare_metadata(context, Base.metadata))

    async with engine.connect() as conn:
        differences = await conn.run_sync(diff)
    await engine.dispose()
    assert differences == []


@pytest.mark.skipif(ADMIN_URL is None, reason="MZ_TEST_ADMIN_URL requis (création d'une base)")
async def test_lot0_tables_conform_to_the_reference_schema(db: Database) -> None:
    """Colonnes, types et nullabilité identiques au schéma de référence validé."""
    assert ADMIN_URL is not None
    reference_db = f"mz_reference_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(_plain(ADMIN_URL))
    await admin.execute(f'CREATE DATABASE "{reference_db}"')
    try:
        ref = await asyncpg.connect(_plain(ADMIN_URL).rsplit("/", 1)[0] + f"/{reference_db}")
        try:
            await ref.execute(REFERENCE_SQL.read_text())
            tables = sorted(Base.metadata.tables)
            query = """
                SELECT table_name, column_name, data_type, udt_name, is_nullable,
                       character_maximum_length
                  FROM information_schema.columns
                 WHERE table_schema = 'public' AND table_name = ANY($1::text[])
                 ORDER BY table_name, column_name
            """
            expected = [tuple(r) for r in await ref.fetch(query, tables)]
        finally:
            await ref.close()
        mig = await asyncpg.connect(_plain(MIGRATOR_URL))
        try:
            actual = [tuple(r) for r in await mig.fetch(query, tables)]
        finally:
            await mig.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{reference_db}"')
        await admin.close()
    assert {t for t, *_ in expected} == set(tables)
    assert actual == expected
