"""Journal d'audit : écrit dans la même transaction que l'action auditée."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from mikrozone.core.logging import SENSITIVE_KEYS
from mikrozone.modules.audit.models import AuditLog
from mikrozone.tenancy import ActorContext

# Noms exacts de SENSITIVE_KEYS, plus tout nom contenant l'un de ces fragments.
_FORBIDDEN_FRAGMENTS = (
    "password",
    "secret",
    "token",
    "msisdn",
    "phone",
    "private_key",
    "voucher_code",
)


def _clean(metadata: dict[str, Any]) -> dict[str, Any]:
    """Refuse toute métadonnée dont le nom évoque un secret ou un code de ticket."""
    for name in metadata:
        lowered = name.lower()
        if lowered in SENSITIVE_KEYS or any(f in lowered for f in _FORBIDDEN_FRAGMENTS):
            raise ValueError(f"Métadonnée d'audit interdite : {name}")
    return metadata


def record(
    session: AsyncSession,
    ctx: ActorContext,
    action: str,
    resource_type: str,
    resource_id: object | None,
    /,
    **metadata: Any,
) -> AuditLog:
    """Paramètres positionnels uniquement : toute clé de métadonnée reste possible
    (y compris « action »)."""
    entry = AuditLog(
        organization_id=ctx.organization_id,
        actor_type=ctx.actor_type,
        actor_member_id=ctx.member_id,
        actor_ref=ctx.system_task,
        channel=ctx.channel,
        action=action,
        resource_type=resource_type,
        resource_id=None if resource_id is None else str(resource_id),
        metadata_=_clean(dict(metadata)),
        request_id=ctx.request_id,
    )
    ctx.bind(session).add(entry)
    return entry
