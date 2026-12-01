"""Paramètres commerciaux d'une organisation (colonne ``organizations.settings``).

Valeurs par défaut décidées par le client (questions Q2, Q3, Q5 de docs/v2/06-decisions.md) :

* prêt aux revendeurs autorisé (ligne de crédit, plafond fixé revendeur par revendeur, 0 par
  défaut) ;
* commissions ajoutées au solde du revendeur, utilisables pour acheter des tickets ;
* double validation au-delà de 50 000 FCFA, quand une seconde personne habilitée existe.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import NotFoundError
from mikrozone.modules.audit import service as audit
from mikrozone.modules.organizations.models import Organization
from mikrozone.tenancy import ActorContext, Permission


class OrganizationSettings(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    approval_threshold_minor: int = Field(default=50_000, ge=0)
    credit_lines_enabled: bool = True
    commission_settlement: Literal["wallet", "payable"] = "wallet"


async def _organization(session: AsyncSession, ctx: ActorContext) -> Organization:
    organization = (
        await ctx.bind(session).execute(
            select(Organization).where(Organization.id == ctx.organization_id)
        )
    ).scalar_one_or_none()
    if organization is None:
        raise NotFoundError("Organisation introuvable")
    return organization


async def organization_settings(session: AsyncSession, ctx: ActorContext) -> OrganizationSettings:
    return OrganizationSettings.model_validate((await _organization(session, ctx)).settings)


async def update_organization_settings(
    session: AsyncSession, ctx: ActorContext, **changes: Any
) -> OrganizationSettings:
    ctx.require(Permission.ORG_MANAGE)
    organization = await _organization(session, ctx)
    current = OrganizationSettings.model_validate(organization.settings)
    updated = OrganizationSettings.model_validate({**current.model_dump(), **changes})
    organization.settings = {**organization.settings, **updated.model_dump()}
    audit.record(
        session,
        ctx,
        "organization.settings_update",
        "organization",
        organization.id,
        changes={k: str(v) for k, v in changes.items()},
    )
    return updated


async def local_midnight(session: AsyncSession, ctx: ActorContext, now: datetime) -> datetime:
    """Début de la journée en cours dans le fuseau de l'organisation (Africa/Niamey par défaut)."""
    zone = ZoneInfo((await _organization(session, ctx)).timezone)
    local = now.astimezone(zone)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)
