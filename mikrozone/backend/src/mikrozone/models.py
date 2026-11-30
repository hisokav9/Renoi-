"""Importe tous les modèles : métadonnées complètes pour Alembic et pour les tests de schéma."""

from mikrozone.infra.db import Base
from mikrozone.infra.idempotency import IdempotencyRecord
from mikrozone.infra.outbox import OutboxEvent
from mikrozone.infra.secrets import Secret
from mikrozone.modules.audit.models import AuditLog
from mikrozone.modules.ledger.models import (
    LedgerAccount,
    LedgerAccountBalance,
    LedgerEntry,
    LedgerTransaction,
)
from mikrozone.modules.network.models import Hotspot, Router
from mikrozone.modules.organizations.models import (
    ActionConfirmation,
    ApprovalRequest,
    Member,
    MemberHotspotScope,
    MemberInvitation,
    MemberPermission,
    Organization,
    PlatformStaff,
    SupportAccessGrant,
)
from mikrozone.modules.resellers.models import (
    Reseller,
    ResellerHotspot,
    ResellerPayout,
    TopupRequest,
)

__all__ = [
    "ActionConfirmation",
    "ApprovalRequest",
    "AuditLog",
    "Base",
    "Hotspot",
    "IdempotencyRecord",
    "LedgerAccount",
    "LedgerAccountBalance",
    "LedgerEntry",
    "LedgerTransaction",
    "Member",
    "MemberHotspotScope",
    "MemberInvitation",
    "MemberPermission",
    "Organization",
    "OutboxEvent",
    "PlatformStaff",
    "Reseller",
    "ResellerHotspot",
    "ResellerPayout",
    "Router",
    "Secret",
    "SupportAccessGrant",
    "TopupRequest",
]
