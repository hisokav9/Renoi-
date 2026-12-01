"""Routeurs et Wi-Fi Zones (lot 0 : inventaire, identifiants chiffrés, garde-fous).

L'enrôlement WireGuard, la validation de connexion et les opérations réseau arrivent au lot 4.
"""

from __future__ import annotations

import uuid

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ConflictError, NotFoundError
from mikrozone.infra.outbox import add_event
from mikrozone.infra.secrets import SecretPurpose, SecretVault
from mikrozone.mikrotik.types import RouterTarget, check_name
from mikrozone.modules.audit import service as audit
from mikrozone.modules.network.models import Hotspot, Router
from mikrozone.tenancy import ActorContext, Permission


async def _router(session: AsyncSession, router_id: uuid.UUID, *, lock: bool = False) -> Router:
    stmt = select(Router).where(Router.id == router_id)
    if lock:
        stmt = stmt.with_for_update()
    router = (await session.execute(stmt)).scalar_one_or_none()
    if router is None:  # y compris un routeur d'une autre organisation (RLS)
        raise NotFoundError("Routeur introuvable")
    return router


async def register_router(session: AsyncSession, ctx: ActorContext, *, name: str) -> Router:
    ctx.require(Permission.NETWORK_APPROVE)
    router = Router(organization_id=ctx.organization_id, name=name.strip())
    try:
        # Point de sauvegarde : un doublon n'annule que cette insertion, pas la transaction.
        async with ctx.bind(session).begin_nested():
            session.add(router)
    except IntegrityError as exc:
        raise ConflictError("Un routeur porte déjà ce nom") from exc
    audit.record(session, ctx, "router.register", "router", router.id, name=router.name)
    add_event(session, ctx.organization_id, "router.registered", ("router", router.id), {})
    return router


async def list_routers(session: AsyncSession, ctx: ActorContext) -> list[Router]:
    ctx.require(Permission.NETWORK_READ)
    rows = await ctx.bind(session).execute(select(Router).order_by(Router.name))
    return list(rows.scalars())


async def get_router(session: AsyncSession, ctx: ActorContext, router_id: uuid.UUID) -> Router:
    ctx.require(Permission.NETWORK_READ)
    return await _router(ctx.bind(session), router_id)


async def set_router_credentials(
    session: AsyncSession,
    ctx: ActorContext,
    router_id: uuid.UUID,
    *,
    username: str,
    password: SecretStr,
    vault: SecretVault,
) -> None:
    """Enregistre l'identifiant API du routeur. Le mot de passe n'existe en base que chiffré."""
    ctx.require(Permission.NETWORK_APPROVE)
    router = await _router(ctx.bind(session), router_id, lock=True)
    check_name(username, "Identifiant API")
    plaintext = password.get_secret_value().encode()
    if not plaintext:
        raise ValueError("Mot de passe vide")
    if router.api_credential_secret_id is None:
        router.api_credential_secret_id = await vault.put(
            session, ctx.organization_id, SecretPurpose.ROUTER_API_PASSWORD, plaintext
        )
    else:
        await vault.replace(
            session, router.api_credential_secret_id, SecretPurpose.ROUTER_API_PASSWORD, plaintext
        )
    router.api_username = username
    audit.record(session, ctx, "router.credentials_set", "router", router.id)


async def router_target(
    session: AsyncSession, ctx: ActorContext, router_id: uuid.UUID, *, vault: SecretVault
) -> RouterTarget:
    """Cible déchiffrée pour la passerelle : réservée aux opérations réseau (workers)."""
    ctx.require(Permission.NETWORK_OPERATE)
    router = await _router(ctx.bind(session), router_id)
    password = None
    if router.api_credential_secret_id is not None:
        raw = await vault.get(
            session, router.api_credential_secret_id, SecretPurpose.ROUTER_API_PASSWORD
        )
        password = SecretStr(raw.decode())
    return RouterTarget(
        router_id=router.id,
        address=None,  # adresse du tunnel : lot 4
        api_port=router.api_port,
        username=router.api_username,
        password=password,
        tls_cert_sha256=router.tls_cert_sha256,
        routeros_version=router.routeros_version,
        active=router.status == "active",
        connection_approved=router.connection_approved_at is not None,
    )


async def disable_router(
    session: AsyncSession, ctx: ActorContext, router_id: uuid.UUID, *, reason: str
) -> Router:
    ctx.require(Permission.NETWORK_APPROVE)
    router = await _router(ctx.bind(session), router_id, lock=True)
    if router.status == "decommissioned":
        raise ConflictError("Routeur retiré du service")
    previous, router.status = router.status, "disabled"
    audit.record(
        session, ctx, "router.disable", "router", router.id, previous=previous, reason=reason
    )
    add_event(session, ctx.organization_id, "router.disabled", ("router", router.id), {})
    return router


async def create_hotspot(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    router_id: uuid.UUID,
    name: str,
    ros_server_name: str,
    ros_profile_name: str,
) -> Hotspot:
    ctx.require(Permission.NETWORK_APPROVE)
    await _router(ctx.bind(session), router_id)
    hotspot = Hotspot(
        organization_id=ctx.organization_id,
        router_id=router_id,
        name=name.strip(),
        ros_server_name=check_name(ros_server_name, "Serveur Hotspot"),
        ros_profile_name=check_name(ros_profile_name, "Profil Hotspot"),
    )
    try:
        async with session.begin_nested():
            session.add(hotspot)
    except IntegrityError as exc:
        raise ConflictError("Ce serveur Hotspot est déjà déclaré sur ce routeur") from exc
    audit.record(session, ctx, "hotspot.create", "hotspot", hotspot.id, router_id=str(router_id))
    add_event(session, ctx.organization_id, "hotspot.created", ("hotspot", hotspot.id), {})
    return hotspot


async def list_hotspots(session: AsyncSession, ctx: ActorContext) -> list[Hotspot]:
    """Zones visibles par l'acteur (limitées à son périmètre s'il en a un)."""
    ctx.require(Permission.NETWORK_READ)
    stmt = select(Hotspot).order_by(Hotspot.name)
    if ctx.hotspot_scope is not None:
        stmt = stmt.where(Hotspot.id.in_(ctx.hotspot_scope))
    return list((await ctx.bind(session).execute(stmt)).scalars())


async def add_zone(session: AsyncSession, ctx: ActorContext, *, name: str) -> Hotspot:
    """Raccourci du bot : déclare un routeur et sa zone (serveur Hotspot ``hotspot1``).

    Le routeur reste « en attente d'enrôlement » : tant que sa connexion n'est pas validée
    (lot 4), les opérations vont au routeur simulé et aucun équipement réel n'est contacté."""
    name = name.strip()
    if not 2 <= len(name) <= 60:
        raise ValueError("Nom de zone : 2 à 60 caractères")
    router = await register_router(session, ctx, name=name)
    return await create_hotspot(
        session,
        ctx,
        router_id=router.id,
        name=name,
        ros_server_name="hotspot1",
        ros_profile_name="hsprof1",
    )


async def get_hotspot(session: AsyncSession, ctx: ActorContext, hotspot_id: uuid.UUID) -> Hotspot:
    hotspot = (
        await ctx.bind(session).execute(select(Hotspot).where(Hotspot.id == hotspot_id))
    ).scalar_one_or_none()
    if hotspot is None or not ctx.may_access_hotspot(hotspot.id):
        raise NotFoundError("Zone introuvable")
    return hotspot
