"""Base de données : modèles déclaratifs, moteurs par rôle et sessions liées à un tenant.

Isolation multi-tenant (docs/v2/02-architecture.md §6.1, DT-02) :

* les sessions applicatives se connectent avec le rôle ``mz_app``, soumis à la Row-Level
  Security ;
* chaque transaction d'une session « tenant » commence par
  ``set_config('app.org_id', <organisation>, true)`` (portée : la transaction). Le réglage est
  posé par un écouteur ``after_begin`` : aucune transaction ne peut l'oublier ;
* une session « anonyme » n'a aucun tenant : elle ne voit aucune ligne et ne peut qu'appeler les
  fonctions d'entrée ``SECURITY DEFINER`` ;
* une session « système » (rôle ``mz_system``, qui contourne la RLS) est réservée au relais de
  l'outbox et à la planification.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, MetaData, Text, Uuid, event, func, text
from sqlalchemy.dialects.postgresql import BYTEA, JSONB
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, SessionTransaction, mapped_column
from sqlalchemy.pool import NullPool

from mikrozone.core.ids import uuid7
from mikrozone.settings import Settings

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    # column_0_N_name : deux clés composites vers la même table restent distinctes.
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

JsonDict = dict[str, Any]
TENANT_KEY = "organization_id"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {  # noqa: RUF012 - convention SQLAlchemy
        str: Text(),  # « text » partout, comme le schéma de référence
        uuid.UUID: Uuid(),
        datetime: DateTime(timezone=True),
        JsonDict: JSONB(),
        bytes: BYTEA(),
    }


class UUIDPrimaryKey:
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7, sort_order=-100)


class CreatedAt:
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), sort_order=100)


class Timestamps(CreatedAt):
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), sort_order=101
    )


class TenantSession(Session):
    """Session dont chaque transaction porte l'organisation courante (``info[TENANT_KEY]``)."""


@event.listens_for(TenantSession, "after_begin")
def _set_tenant(session: Session, _transaction: SessionTransaction, connection: Connection) -> None:
    organization_id = session.info.get(TENANT_KEY)
    connection.execute(
        text("SELECT set_config('app.org_id', :org, true)"),
        {"org": str(organization_id) if organization_id else ""},
    )


def session_tenant(session: AsyncSession) -> uuid.UUID | None:
    value = session.info.get(TENANT_KEY)
    return value if isinstance(value, uuid.UUID) else None


class Database:
    """Possède les moteurs et les fabriques de sessions d'un processus."""

    def __init__(self, app_engine: AsyncEngine, system_engine: AsyncEngine) -> None:
        self.app_engine = app_engine
        self.system_engine = system_engine
        self._app_sessions = async_sessionmaker(
            app_engine, expire_on_commit=False, sync_session_class=TenantSession
        )
        self._system_sessions = async_sessionmaker(system_engine, expire_on_commit=False)

    @classmethod
    def from_settings(cls, settings: Settings, *, worker: bool = False) -> Database:
        kwargs: dict[str, Any] = {"pool_pre_ping": True}
        if worker:
            # Processus Celery : une boucle par processus, pas de connexion partagée entre forks.
            kwargs["poolclass"] = NullPool
        else:
            kwargs["pool_size"] = settings.database_pool_size
            kwargs["max_overflow"] = settings.database_max_overflow
        system_kwargs: dict[str, Any] = {"pool_pre_ping": True, "poolclass": NullPool}
        return cls(
            create_async_engine(settings.database_url, **kwargs),
            create_async_engine(settings.database_system_url, **system_kwargs),
        )

    @asynccontextmanager
    async def tenant(self, organization_id: uuid.UUID) -> AsyncIterator[AsyncSession]:
        """Unité de travail pour une organisation : une transaction, validée en sortie."""
        session = self._app_sessions(info={TENANT_KEY: organization_id})
        async with session, session.begin():
            yield session

    @asynccontextmanager
    async def anonymous(self) -> AsyncIterator[AsyncSession]:
        """Session sans tenant : aucune ligne visible, seules les fonctions d'entrée répondent."""
        session = self._app_sessions(info={TENANT_KEY: None})
        async with session, session.begin():
            yield session

    @asynccontextmanager
    async def system(self) -> AsyncIterator[AsyncSession]:
        """Session ``mz_system`` (contourne la RLS) : outbox et planification uniquement."""
        session = self._system_sessions()
        async with session, session.begin():
            yield session

    async def assert_application_role_is_restricted(self) -> None:
        """Refuse de servir si le rôle applicatif contourne la RLS (R-15)."""
        async with self.app_engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
                )
            ).one()
        if row.rolsuper or row.rolbypassrls:
            raise RuntimeError(
                "Le rôle de connexion applicatif contourne la RLS (superutilisateur ou "
                "BYPASSRLS) : utilisez mz_app."
            )

    async def ping(self) -> None:
        async with self.app_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        await self.app_engine.dispose()
        await self.system_engine.dispose()
