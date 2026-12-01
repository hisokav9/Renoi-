"""Importe tous les modèles : métadonnées complètes pour Alembic et pour les tests de schéma."""

from mikrozone.infra.db import Base
from mikrozone.infra.idempotency import IdempotencyRecord
from mikrozone.infra.outbox import OutboxEvent
from mikrozone.infra.secrets import Secret
from mikrozone.modules.audit.models import AuditLog
from mikrozone.modules.hotspot.models import HotspotUser, HotspotUserProfile, Offer
from mikrozone.modules.ledger.models import (
    LedgerAccount,
    LedgerAccountBalance,
    LedgerEntry,
    LedgerTransaction,
)
from mikrozone.modules.network.models import (
    Hotspot,
    Router,
    RouterOperation,
    RouterOperationEvent,
)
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
    CommissionAccrual,
    CommissionRule,
    Reseller,
    ResellerHotspot,
    ResellerPayout,
    ResellerPrice,
    TopupRequest,
)
from mikrozone.modules.sales.models import Sale
from mikrozone.modules.vouchers.models import (
    Voucher,
    VoucherAssignment,
    VoucherBatch,
    VoucherEvent,
    VoucherPrintJob,
)

__all__ = [
    "ActionConfirmation",
    "ApprovalRequest",
    "AuditLog",
    "Base",
    "CommissionAccrual",
    "CommissionRule",
    "Hotspot",
    "HotspotUser",
    "HotspotUserProfile",
    "IdempotencyRecord",
    "LedgerAccount",
    "LedgerAccountBalance",
    "LedgerEntry",
    "LedgerTransaction",
    "Member",
    "MemberHotspotScope",
    "MemberInvitation",
    "MemberPermission",
    "Offer",
    "Organization",
    "OutboxEvent",
    "PlatformStaff",
    "Reseller",
    "ResellerHotspot",
    "ResellerPayout",
    "ResellerPrice",
    "Router",
    "RouterOperation",
    "RouterOperationEvent",
    "Sale",
    "Secret",
    "SupportAccessGrant",
    "TopupRequest",
    "Voucher",
    "VoucherAssignment",
    "VoucherBatch",
    "VoucherEvent",
    "VoucherPrintJob",
]
