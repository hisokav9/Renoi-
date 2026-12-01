"""Organisations et membres : création, invitations, statut, permissions, périmètre.

Règles (spécification V2.1 §1.2–1.3, architecture §6.2) :

* un membre ne gère que des membres de rang strictement inférieur (propriétaire > manager >
  autres) et jamais lui-même ;
* le propriétaire ne s'invite pas et ne se suspend pas : le transfert de propriété est une
  procédure à part ;
* une permission supplémentaire n'est accordée que si elle figure dans la liste accordable du
  rôle (jamais l'accès aux soldes ou aux codes pour le support) ;
* le rattachement d'un compte Telegram passe par un lien d'invitation à usage unique.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.errors import ConflictError, ForbiddenError, NotFoundError, UnauthorizedError
from mikrozone.core.ids import uuid7
from mikrozone.infra.db import Database
from mikrozone.infra.outbox import add_event
from mikrozone.modules.audit import service as audit
from mikrozone.modules.organizations.models import (
    Member,
    MemberHotspotScope,
    MemberInvitation,
    MemberPermission,
    Organization,
)
from mikrozone.tenancy import ActorContext, Channel, Permission, Role
from mikrozone.tenancy.permissions import can_grant, effective_permissions, outranks

MemberStatus = Literal["active", "suspended", "removed"]

_PERMISSIONS = frozenset(p.value for p in Permission)

_ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "invited": {"removed"},
    "active": {"suspended", "removed"},
    "suspended": {"active", "removed"},
    "removed": set(),
}


@dataclass(frozen=True, slots=True)
class Membership:
    organization_id: uuid.UUID
    member_id: uuid.UUID
    role: Role
    member_status: str
    organization_name: str


@dataclass(frozen=True, slots=True)
class Invitation:
    member_id: uuid.UUID
    token: str  # à transmettre une seule fois (lien t.me/<bot>?start=<token>), jamais stocké
    expires_at: datetime


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def _token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _acting_member(ctx: ActorContext) -> tuple[uuid.UUID, Role]:
    if ctx.member_id is None or ctx.role is None:
        raise ForbiddenError("Action réservée à un membre de l'organisation")
    return ctx.member_id, ctx.role


async def _member(session: AsyncSession, member_id: uuid.UUID, *, lock: bool = False) -> Member:
    stmt = select(Member).where(Member.id == member_id)
    if lock:
        stmt = stmt.with_for_update()
    member = (await session.execute(stmt)).scalar_one_or_none()
    if member is None:  # y compris un membre d'une autre organisation (RLS)
        raise NotFoundError("Membre introuvable")
    return member


def _check_can_manage(ctx: ActorContext, target: Member) -> None:
    actor_id, actor_role = _acting_member(ctx)
    if target.id == actor_id:
        raise ForbiddenError("Vous ne pouvez pas modifier votre propre compte")
    if not outranks(actor_role, Role(target.role)):
        raise ForbiddenError("Ce membre a un rôle égal ou supérieur au vôtre")


# --------------------------------------------------------------------------------- création


async def bootstrap_organization(
    db: Database,
    *,
    name: str,
    slug: str,
    owner_display_name: str,
    owner_telegram_user_id: int,
    request_id: str,
    channel: Channel = "cli",
) -> tuple[uuid.UUID, uuid.UUID]:
    """Crée une organisation et son propriétaire (opération de plateforme, auditée)."""
    organization_id, owner_id = uuid7(), uuid7()
    try:
        async with db.tenant(organization_id) as session:
            session.add(Organization(id=organization_id, name=name, slug=slug))
            await session.flush()
            session.add(
                Member(
                    id=owner_id,
                    organization_id=organization_id,
                    telegram_user_id=owner_telegram_user_id,
                    display_name=owner_display_name,
                    role=Role.OWNER.value,
                    status="active",
                )
            )
            ctx = ActorContext.system(
                organization_id,
                task="organizations.bootstrap",
                request_id=request_id,
                channel=channel,
            )
            audit.record(
                session, ctx, "organization.create", "organization", organization_id, slug=slug
            )
            add_event(
                session,
                organization_id,
                "organization.created",
                ("organization", organization_id),
                {"slug": slug},
            )
    except IntegrityError as exc:
        raise ConflictError("Identifiant d'organisation déjà utilisé") from exc
    return organization_id, owner_id


# ------------------------------------------------------------------ identité et contexte


async def memberships_for_telegram(db: Database, telegram_user_id: int) -> list[Membership]:
    """Organisations auxquelles appartient un compte Telegram (point d'entrée avant tenant)."""
    async with db.anonymous() as session:
        rows = (
            await session.execute(
                text("SELECT * FROM iam_memberships_for_telegram(:tg)"), {"tg": telegram_user_id}
            )
        ).all()
    return [
        Membership(
            organization_id=row.organization_id,
            member_id=row.member_id,
            role=Role(row.role),
            member_status=row.member_status,
            organization_name=row.organization_name,
        )
        for row in rows
    ]


async def actor_for_telegram(
    session: AsyncSession,
    organization_id: uuid.UUID,
    telegram_user_id: int,
    *,
    channel: Channel,
    request_id: str,
) -> ActorContext:
    """Construit le contexte d'un membre, relu en base à chaque requête (révocation immédiate)."""
    organization = (
        await session.execute(select(Organization).where(Organization.id == organization_id))
    ).scalar_one_or_none()
    member = (
        await session.execute(select(Member).where(Member.telegram_user_id == telegram_user_id))
    ).scalar_one_or_none()
    if organization is None or member is None or member.organization_id != organization_id:
        raise UnauthorizedError("Compte non rattaché à cette organisation")
    if organization.status != "active":
        raise ForbiddenError("Organisation suspendue ou fermée")
    if member.status != "active":
        raise ForbiddenError("Compte suspendu")
    granted = frozenset(
        Permission(p)
        for p in (
            await session.execute(
                select(MemberPermission.permission).where(MemberPermission.member_id == member.id)
            )
        ).scalars()
        if p in _PERMISSIONS
    )
    scopes = frozenset(
        (
            await session.execute(
                select(MemberHotspotScope.hotspot_id).where(
                    MemberHotspotScope.member_id == member.id
                )
            )
        ).scalars()
    )
    role = Role(member.role)
    return ActorContext(
        organization_id=organization_id,
        actor_type="member",
        channel=channel,
        request_id=request_id,
        member_id=member.id,
        role=role,
        permissions=effective_permissions(role, granted),
        # Pas de restriction enregistrée = toutes les zones. Le propriétaire n'est jamais limité.
        hotspot_scope=scopes if scopes and role is not Role.OWNER else None,
    )


# ------------------------------------------------------------------------------ invitations


async def _invite(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    display_name: str,
    role: Role,
    ttl: timedelta,
    now: datetime | None,
) -> Invitation:
    actor_id, actor_role = _acting_member(ctx)
    if role is Role.OWNER:
        raise ForbiddenError("Le propriétaire ne s'invite pas : utilisez le transfert de propriété")
    if not outranks(actor_role, role):
        raise ForbiddenError("Vous ne pouvez inviter qu'un rôle inférieur au vôtre")
    member = Member(
        id=uuid7(),
        organization_id=ctx.organization_id,
        display_name=display_name.strip(),
        role=role.value,
        status="invited",
    )
    ctx.bind(session).add(member)
    await session.flush()
    token = secrets.token_urlsafe(24)  # 32 caractères, compatible avec /start de Telegram
    expires_at = _now(now) + ttl
    session.add(
        MemberInvitation(
            organization_id=ctx.organization_id,
            member_id=member.id,
            token_sha256=_token_digest(token),
            expires_at=expires_at,
            created_by=actor_id,
        )
    )
    audit.record(session, ctx, "member.invite", "member", member.id, role=role.value)
    add_event(
        session, ctx.organization_id, "member.invited", ("member", member.id), {"role": role.value}
    )
    return Invitation(member_id=member.id, token=token, expires_at=expires_at)


async def invite_member(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    display_name: str,
    role: Role,
    ttl: timedelta,
    now: datetime | None = None,
) -> Invitation:
    ctx.require(Permission.MEMBERS_MANAGE)
    return await _invite(session, ctx, display_name=display_name, role=role, ttl=ttl, now=now)


async def invite_reseller_member(
    session: AsyncSession,
    ctx: ActorContext,
    *,
    display_name: str,
    ttl: timedelta,
    now: datetime | None = None,
) -> Invitation:
    """Invitation d'un revendeur : ouverte à qui gère les revendeurs, pas forcément les membres."""
    ctx.require(Permission.RESELLERS_MANAGE)
    return await _invite(
        session, ctx, display_name=display_name, role=Role.RESELLER, ttl=ttl, now=now
    )


async def eligible_approvers(
    session: AsyncSession, ctx: ActorContext, permission: Permission
) -> list[uuid.UUID]:
    """Membres actifs, autres que l'acteur, qui détiennent la permission (rôle ou accord)."""
    members = (
        await ctx.bind(session).execute(
            select(Member.id, Member.role).where(Member.status == "active")
        )
    ).all()
    grants: dict[uuid.UUID, set[str]] = {}
    for member_id, value in (
        await session.execute(select(MemberPermission.member_id, MemberPermission.permission))
    ).all():
        grants.setdefault(member_id, set()).add(value)
    eligible = []
    for member_id, role in members:
        if member_id == ctx.member_id:
            continue
        granted = frozenset(Permission(p) for p in grants.get(member_id, ()) if p in _PERMISSIONS)
        if permission in effective_permissions(Role(role), granted):
            eligible.append(member_id)
    return eligible


async def accept_invitation(
    db: Database,
    token: str,
    telegram_user_id: int,
    *,
    request_id: str,
    now: datetime | None = None,
) -> Membership:
    digest = _token_digest(token)
    async with db.anonymous() as session:
        found = (
            await session.execute(
                text("SELECT * FROM iam_resolve_invitation(:digest)"), {"digest": digest}
            )
        ).one_or_none()
    if found is None:
        raise NotFoundError("Invitation inconnue")
    current = _now(now)
    async with db.tenant(found.organization_id) as session:
        invitation = (
            await session.execute(
                select(MemberInvitation)
                .where(MemberInvitation.token_sha256 == digest)
                .with_for_update()
            )
        ).scalar_one()
        if invitation.used_at is not None:
            raise ConflictError("Invitation déjà utilisée")
        if invitation.expires_at <= current:
            raise ConflictError("Invitation expirée")
        member = await _member(session, invitation.member_id, lock=True)
        if member.status != "invited":
            raise ConflictError("Cette invitation n'est plus valable")
        already = (
            await session.execute(
                select(Member.id).where(Member.telegram_user_id == telegram_user_id)
            )
        ).scalar_one_or_none()
        if already is not None:
            raise ConflictError("Ce compte Telegram est déjà membre de cette organisation")
        member.telegram_user_id = telegram_user_id
        member.status = "active"
        invitation.used_at = current
        invitation.used_by_telegram_user_id = telegram_user_id
        role = Role(member.role)
        ctx = ActorContext(
            organization_id=found.organization_id,
            actor_type="member",
            channel="telegram",
            request_id=request_id,
            member_id=member.id,
            role=role,
        )
        audit.record(session, ctx, "member.join", "member", member.id, role=role.value)
        add_event(
            session,
            found.organization_id,
            "member.joined",
            ("member", member.id),
            {"role": role.value},
        )
        organization = (
            await session.execute(
                select(Organization).where(Organization.id == found.organization_id)
            )
        ).scalar_one()
        return Membership(
            organization_id=found.organization_id,
            member_id=member.id,
            role=role,
            member_status=member.status,
            organization_name=organization.name,
        )


# ------------------------------------------------------------------------- gestion


async def list_members(session: AsyncSession, ctx: ActorContext) -> list[Member]:
    ctx.require(Permission.MEMBERS_MANAGE)
    rows = await ctx.bind(session).execute(select(Member).order_by(Member.created_at))
    return list(rows.scalars())


async def change_member_status(
    session: AsyncSession,
    ctx: ActorContext,
    member_id: uuid.UUID,
    status: MemberStatus,
    *,
    reason: str,
) -> Member:
    """Suspension réversible, réactivation ou retrait. L'historique n'est jamais effacé."""
    ctx.require(Permission.MEMBERS_MANAGE)
    member = await _member(ctx.bind(session), member_id, lock=True)
    _check_can_manage(ctx, member)
    if status not in _ALLOWED_TRANSITIONS[member.status]:
        raise ConflictError(f"Passage de « {member.status} » à « {status} » impossible")
    previous = member.status
    member.status = status
    if status == "removed":
        # Le compte Telegram est détaché : il pourra être réinvité ; l'audit garde l'identifiant.
        member.telegram_user_id = None
    audit.record(
        session, ctx, f"member.{status}", "member", member.id, previous=previous, reason=reason
    )
    add_event(
        session,
        ctx.organization_id,
        "member.status_changed",
        ("member", member.id),
        {"from": previous, "to": status},
    )
    return member


async def grant_permission(
    session: AsyncSession, ctx: ActorContext, member_id: uuid.UUID, permission: Permission
) -> None:
    ctx.require(Permission.MEMBERS_MANAGE)
    actor_id, _ = _acting_member(ctx)
    member = await _member(ctx.bind(session), member_id, lock=True)
    _check_can_manage(ctx, member)
    if not can_grant(Role(member.role), permission):
        raise ForbiddenError(f"Permission « {permission.value} » non accordable à ce rôle")
    await session.execute(
        insert(MemberPermission)
        .values(
            organization_id=ctx.organization_id,
            member_id=member.id,
            permission=permission.value,
            granted_by=actor_id,
        )
        .on_conflict_do_nothing()
    )
    audit.record(
        session, ctx, "member.permission_grant", "member", member.id, permission=permission.value
    )


async def revoke_permission(
    session: AsyncSession, ctx: ActorContext, member_id: uuid.UUID, permission: Permission
) -> None:
    ctx.require(Permission.MEMBERS_MANAGE)
    member = await _member(ctx.bind(session), member_id, lock=True)
    _check_can_manage(ctx, member)
    await session.execute(
        delete(MemberPermission).where(
            MemberPermission.member_id == member.id,
            MemberPermission.permission == permission.value,
        )
    )
    audit.record(
        session, ctx, "member.permission_revoke", "member", member.id, permission=permission.value
    )


async def set_hotspot_scope(
    session: AsyncSession, ctx: ActorContext, member_id: uuid.UUID, hotspot_ids: Iterable[uuid.UUID]
) -> None:
    """Limite un membre à certaines zones (ensemble vide = toutes les zones)."""
    ctx.require(Permission.MEMBERS_MANAGE)
    member = await _member(ctx.bind(session), member_id, lock=True)
    _check_can_manage(ctx, member)
    wanted = set(hotspot_ids)
    try:
        # Point de sauvegarde : une zone refusée n'annule que ce remplacement.
        async with session.begin_nested():
            await session.execute(
                delete(MemberHotspotScope).where(MemberHotspotScope.member_id == member.id)
            )
            session.add_all(
                MemberHotspotScope(
                    organization_id=ctx.organization_id, member_id=member.id, hotspot_id=h
                )
                for h in sorted(wanted)
            )
    except IntegrityError as exc:  # zone inexistante ou d'une autre organisation
        raise NotFoundError("Zone introuvable") from exc
    audit.record(
        session,
        ctx,
        "member.scope_set",
        "member",
        member.id,
        hotspots=[str(h) for h in sorted(wanted)],
    )


async def bootstrap_organization_with_claim(
    db: Database,
    *,
    name: str,
    slug: str,
    owner_display_name: str,
    ttl: timedelta,
    request_id: str,
    now: datetime | None = None,
) -> tuple[uuid.UUID, Invitation]:
    """Crée une organisation dont le propriétaire se rattache par un lien Telegram à usage
    unique (on ne connaît pas encore son identifiant Telegram)."""
    organization_id, owner_id = uuid7(), uuid7()
    token = secrets.token_urlsafe(24)
    expires_at = _now(now) + ttl
    try:
        async with db.tenant(organization_id) as session:
            session.add(Organization(id=organization_id, name=name, slug=slug))
            await session.flush()
            session.add(
                Member(
                    id=owner_id,
                    organization_id=organization_id,
                    display_name=owner_display_name,
                    role=Role.OWNER.value,
                    status="invited",
                )
            )
            await session.flush()
            session.add(
                MemberInvitation(
                    organization_id=organization_id,
                    member_id=owner_id,
                    token_sha256=_token_digest(token),
                    expires_at=expires_at,
                    created_by=owner_id,
                )
            )
            ctx = ActorContext.system(
                organization_id,
                task="organizations.bootstrap",
                request_id=request_id,
                channel="cli",
            )
            audit.record(
                session,
                ctx,
                "organization.create",
                "organization",
                organization_id,
                slug=slug,
                owner="lien de rattachement",
            )
            add_event(
                session,
                organization_id,
                "organization.created",
                ("organization", organization_id),
                {"slug": slug},
            )
    except IntegrityError as exc:
        raise ConflictError("Identifiant d'organisation déjà utilisé") from exc
    return organization_id, Invitation(member_id=owner_id, token=token, expires_at=expires_at)


async def telegram_ids_with_permission(
    session: AsyncSession,
    ctx: ActorContext,
    permission: Permission,
    *,
    exclude_member_id: uuid.UUID | None = None,
) -> list[int]:
    """Comptes Telegram des membres actifs qui détiennent une permission (notifications)."""
    members = (
        await ctx.bind(session).execute(
            select(Member.id, Member.role, Member.telegram_user_id).where(
                Member.status == "active", Member.telegram_user_id.is_not(None)
            )
        )
    ).all()
    grants: dict[uuid.UUID, set[str]] = {}
    for member_id, value in (
        await session.execute(select(MemberPermission.member_id, MemberPermission.permission))
    ).all():
        grants.setdefault(member_id, set()).add(value)
    result = []
    for member_id, role, telegram_id in members:
        if member_id == exclude_member_id or telegram_id is None:
            continue
        granted = frozenset(Permission(p) for p in grants.get(member_id, ()) if p in _PERMISSIONS)
        if permission in effective_permissions(Role(role), granted):
            result.append(int(telegram_id))
    return result


async def member_telegram_id(
    session: AsyncSession, ctx: ActorContext, member_id: uuid.UUID
) -> int | None:
    value = (
        await ctx.bind(session).execute(
            select(Member.telegram_user_id).where(Member.id == member_id, Member.status == "active")
        )
    ).scalar_one_or_none()
    return int(value) if value is not None else None
