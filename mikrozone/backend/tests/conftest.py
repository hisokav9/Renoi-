"""Fixtures communes.

Les tests d'intégration exigent PostgreSQL 16 et Redis avec les rôles mz_migrator, mz_app et
mz_system (``scripts/test-services.sh start`` en local, services de CI sinon). Sans
``MZ_TEST_DATABASE_URL``, ils sont ignorés avec un message explicite.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from mikrozone.infra.db import Database
from mikrozone.infra.secrets import SecretVault
from mikrozone.modules.organizations import service as organizations
from mikrozone.settings import Environment, Settings
from mikrozone.tenancy import ActorContext, Role

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_URL = os.environ.get("MZ_TEST_DATABASE_URL")
SYSTEM_URL = os.environ.get("MZ_TEST_SYSTEM_URL", "")
MIGRATOR_URL = os.environ.get("MZ_TEST_MIGRATOR_URL", "")
ADMIN_URL = os.environ.get("MZ_TEST_ADMIN_URL")
REDIS_URL = os.environ.get("MZ_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if APP_URL:
        return
    skip = pytest.mark.skip(
        reason="MZ_TEST_DATABASE_URL absent : lancez scripts/test-services.sh start"
    )
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": Environment.TEST,
        "database_url": APP_URL or "postgresql+asyncpg://mz_app@localhost/none",
        "database_system_url": SYSTEM_URL or "postgresql+asyncpg://mz_system@localhost/none",
        "database_migrator_url": MIGRATOR_URL or "postgresql+asyncpg://mz_migrator@localhost/none",
        "redis_url": REDIS_URL,
        "log_json": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def new_telegram_id() -> int:
    return 1_000_000_000 + secrets.randbelow(8_000_000_000)


def new_slug() -> str:
    return f"zone-{secrets.token_hex(5)}"


def alembic_config(url: str) -> Config:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    config.attributes["database_url"] = url
    config.attributes["configure_logger"] = False
    return config


@pytest.fixture(scope="session")
def settings() -> Settings:
    return make_settings()


@pytest.fixture(scope="session")
async def migrated(settings: Settings) -> None:
    """Base remise à zéro, puis migrations : montée, descente complète, remontée."""
    engine = create_async_engine(MIGRATOR_URL, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()
    config = alembic_config(MIGRATOR_URL)
    # Alembic lance sa propre boucle asyncio : exécution dans un fil séparé.
    await asyncio.to_thread(command.upgrade, config, "head")
    await asyncio.to_thread(command.downgrade, config, "base")
    await asyncio.to_thread(command.upgrade, config, "head")


@pytest.fixture(scope="session")
async def db(settings: Settings, migrated: None) -> AsyncIterator[Database]:
    database = Database.from_settings(settings)
    yield database
    await database.dispose()


@pytest.fixture(scope="session")
def vault(settings: Settings) -> SecretVault:
    return SecretVault.from_settings(settings)


@dataclass(frozen=True)
class Org:
    id: uuid.UUID
    owner_id: uuid.UUID
    owner_telegram_id: int

    async def actor(self, db: Database, telegram_user_id: int | None = None) -> ActorContext:
        async with db.tenant(self.id) as session:
            return await organizations.actor_for_telegram(
                session,
                self.id,
                telegram_user_id or self.owner_telegram_id,
                channel="telegram",
                request_id=f"test-{secrets.token_hex(4)}",
            )

    async def owner(self, db: Database) -> ActorContext:
        return await self.actor(db)


async def create_org(db: Database, name: str = "Zone Wifi") -> Org:
    telegram_id = new_telegram_id()
    org_id, owner_id = await organizations.bootstrap_organization(
        db,
        name=name,
        slug=new_slug(),
        owner_display_name="Propriétaire",
        owner_telegram_user_id=telegram_id,
        request_id="test-bootstrap",
    )
    return Org(org_id, owner_id, telegram_id)


@pytest.fixture
async def org_a(db: Database) -> Org:
    return await create_org(db, "Zone A")


@pytest.fixture
async def org_b(db: Database) -> Org:
    return await create_org(db, "Zone B")


async def add_member(
    db: Database, org: Org, role: Role, *, inviter: ActorContext | None = None
) -> tuple[uuid.UUID, int]:
    """Ajoute un membre par le vrai parcours : invitation puis acceptation par Telegram."""
    by = inviter or await org.owner(db)
    async with db.tenant(org.id) as session:
        invitation = await organizations.invite_member(
            session, by, display_name=f"Membre {role.value}", role=role, ttl=timedelta(hours=1)
        )
    telegram_id = new_telegram_id()
    await organizations.accept_invitation(db, invitation.token, telegram_id, request_id="test")
    return invitation.member_id, telegram_id


@dataclass(frozen=True)
class ResellerFixture:
    id: uuid.UUID
    member_id: uuid.UUID
    telegram_id: int
    code: str


async def add_reseller(
    db: Database, org: Org, *, by: ActorContext | None = None, name: str = "Boutique"
) -> ResellerFixture:
    """Revendeur complet : créé, invité, rattaché à Telegram puis activé (comme en vrai)."""
    from mikrozone.modules.resellers import service as resellers  # noqa: PLC0415

    creator = by or await org.owner(db)
    async with db.tenant(org.id) as session:
        created = await resellers.create_reseller(session, creator, display_name=name)
    telegram_id = new_telegram_id()
    await organizations.accept_invitation(
        db, created.invitation.token, telegram_id, request_id="test"
    )
    async with db.tenant(org.id) as session:
        system = ActorContext.system(org.id, task="test", request_id="test")
        await resellers.activate_for_member(session, system, created.reseller.member_id)
    return ResellerFixture(
        created.reseller.id, created.reseller.member_id, telegram_id, created.reseller.code
    )


async def credit(db: Database, org: Org, reseller_id: uuid.UUID, amount_minor: int) -> None:
    """Rechargement manuel validé par le propriétaire (déclaration, récapitulatif, confirmation)."""
    from mikrozone.modules.resellers import service as resellers  # noqa: PLC0415

    owner = await org.owner(db)
    async with db.tenant(org.id) as session:
        topup = await resellers.declare_topup(
            session,
            owner,
            reseller_id,
            amount_minor=amount_minor,
            method="manual_cash",
            external_reference=f"RECU-{secrets.token_hex(4)}",
            idempotency_key=f"test-{secrets.token_hex(6)}",
        )
        confirmation = await resellers.preview_topup(
            session, owner, topup.id, resellers.ResellerAction.TOPUP_APPROVE
        )
        outcome = await resellers.approve_topup(
            session, owner, topup.id, confirmation_id=confirmation.id
        )
    assert outcome.status == "approved"
