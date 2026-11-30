"""Contexte d'acteur : qui agit, pour quelle organisation, avec quels droits.

Toute méthode de service le reçoit en premier argument et vérifie elle-même ses permissions.
Masquer une commande Telegram n'est jamais un contrôle d'accès.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ForbiddenError
from mikrozone.infra.db import session_tenant
from mikrozone.tenancy.permissions import Permission, Role

ActorType = Literal["member", "platform_staff", "system"]
Channel = Literal["telegram", "api", "worker", "webhook", "cli"]


@dataclass(frozen=True, slots=True)
class ActorContext:
    organization_id: uuid.UUID
    actor_type: ActorType
    channel: Channel
    request_id: str
    member_id: uuid.UUID | None = None
    role: Role | None = None
    permissions: frozenset[Permission] = field(default_factory=frozenset)
    hotspot_scope: frozenset[uuid.UUID] | None = None  # None = toutes les zones
    system_task: str | None = None

    @classmethod
    def system(
        cls, organization_id: uuid.UUID, *, task: str, request_id: str, channel: Channel = "worker"
    ) -> ActorContext:
        """Acteur technique (tâche planifiée, réaction à un événement). Toutes permissions,
        mais toujours limité à une organisation."""
        return cls(
            organization_id=organization_id,
            actor_type="system",
            channel=channel,
            request_id=request_id,
            permissions=frozenset(Permission),
            system_task=task,
        )

    def has(self, permission: Permission) -> bool:
        return permission in self.permissions

    def require(self, permission: Permission, *, hotspot_id: uuid.UUID | None = None) -> None:
        if permission not in self.permissions:
            raise ForbiddenError(extra={"permission": permission.value})
        if hotspot_id is not None and not self.may_access_hotspot(hotspot_id):
            raise ForbiddenError("Zone hors de votre périmètre")

    def may_access_hotspot(self, hotspot_id: uuid.UUID) -> bool:
        return self.hotspot_scope is None or hotspot_id in self.hotspot_scope

    def bind(self, session: AsyncSession) -> AsyncSession:
        """Vérifie que la session appartient bien à l'organisation de l'acteur."""
        if session_tenant(session) != self.organization_id:
            raise RuntimeError("Session ouverte pour une autre organisation que l'acteur")
        return session
