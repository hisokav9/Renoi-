"""Rôles et permissions (docs/v2/02-architecture.md §6.2).

Le code vérifie des **permissions**, jamais des noms de rôles. Chaque rôle a des permissions par
défaut ; certaines peuvent être accordées en plus, membre par membre (``member_permissions``),
mais seulement dans la liste « accordable » du rôle. Le support n'obtient jamais l'accès aux
soldes, aux secrets ni aux codes de tickets.
"""

from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    OWNER = "owner"
    MANAGER = "manager"
    SELLER = "seller"
    RESELLER = "reseller"
    SUPPORT = "support"


# Rang hiérarchique : on ne gère que des membres de rang strictement inférieur.
ROLE_RANK: dict[Role, int] = {
    Role.OWNER: 3,
    Role.MANAGER: 2,
    Role.SELLER: 1,
    Role.RESELLER: 1,
    Role.SUPPORT: 1,
}


class Permission(StrEnum):
    ORG_MANAGE = "org.manage"
    MEMBERS_MANAGE = "members.manage"
    NETWORK_READ = "network.read"
    NETWORK_OPERATE = "network.operate"
    NETWORK_APPROVE = "network.approve"
    OFFERS_MANAGE = "offers.manage"
    VOUCHERS_GENERATE = "vouchers.generate"
    VOUCHERS_READ_OWN = "vouchers.read_own"
    VOUCHERS_READ_ANY = "vouchers.read_any"
    VOUCHERS_REVOKE = "vouchers.revoke"
    SALES_RECORD_COUNTER = "sales.record_counter"
    RESELLERS_MANAGE = "resellers.manage"
    RESELLERS_WALLET_READ_ANY = "resellers.wallet.read_any"
    RESELLERS_TOPUP_APPROVE = "resellers.topup.approve"
    RESELLERS_BUY_LOT = "resellers.buy_lot"
    LEDGER_ADJUST = "ledger.adjust"
    COMMISSIONS_MANAGE = "commissions.manage"
    PAYMENTS_MANAGE = "payments.manage"
    PAYMENTS_REFUND = "payments.refund"
    PORTAL_EDIT = "portal.edit"
    PORTAL_PUBLISH = "portal.publish"
    MIKHMON_IMPORT = "mikhmon.import"
    REPORTS_ORG = "reports.org"
    REPORTS_OWN = "reports.own"


P = Permission

DEFAULT_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.OWNER: frozenset(P) - {P.RESELLERS_BUY_LOT},
    Role.MANAGER: frozenset(
        {
            P.NETWORK_READ,
            P.OFFERS_MANAGE,
            P.VOUCHERS_GENERATE,
            P.VOUCHERS_READ_OWN,
            P.VOUCHERS_READ_ANY,
            P.VOUCHERS_REVOKE,
            P.SALES_RECORD_COUNTER,
            P.RESELLERS_WALLET_READ_ANY,
            P.PORTAL_EDIT,
            P.REPORTS_ORG,
            P.REPORTS_OWN,
        }
    ),
    Role.SELLER: frozenset({P.VOUCHERS_READ_OWN, P.SALES_RECORD_COUNTER, P.REPORTS_OWN}),
    Role.RESELLER: frozenset({P.VOUCHERS_READ_OWN, P.RESELLERS_BUY_LOT, P.REPORTS_OWN}),
    Role.SUPPORT: frozenset({P.NETWORK_READ, P.PORTAL_EDIT}),
}

GRANTABLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.OWNER: frozenset(),
    Role.MANAGER: frozenset(
        {
            P.MEMBERS_MANAGE,
            P.NETWORK_OPERATE,
            P.RESELLERS_MANAGE,
            P.RESELLERS_TOPUP_APPROVE,
            P.COMMISSIONS_MANAGE,
            P.PAYMENTS_REFUND,
            P.PORTAL_PUBLISH,
            # Permet une seconde validation des ajustements, sinon réservés au seul propriétaire.
            P.LEDGER_ADJUST,
        }
    ),
    Role.SELLER: frozenset({P.VOUCHERS_READ_ANY}),
    Role.RESELLER: frozenset(),
    Role.SUPPORT: frozenset({P.NETWORK_OPERATE, P.MIKHMON_IMPORT}),
}

# Garde-fou indépendant des deux tables ci-dessus : jamais pour le support.
NEVER_FOR_SUPPORT: frozenset[Permission] = frozenset(
    {
        P.RESELLERS_WALLET_READ_ANY,
        P.RESELLERS_TOPUP_APPROVE,
        P.LEDGER_ADJUST,
        P.PAYMENTS_MANAGE,
        P.PAYMENTS_REFUND,
        P.VOUCHERS_READ_ANY,
        P.VOUCHERS_READ_OWN,
        P.ORG_MANAGE,
    }
)


def effective_permissions(role: Role, granted: frozenset[Permission]) -> frozenset[Permission]:
    """Permissions par défaut + accordées valides. Une permission accordée hors de la liste
    accordable du rôle (donnée incohérente) est ignorée, jamais honorée."""
    permissions = DEFAULT_PERMISSIONS[role] | (granted & GRANTABLE_PERMISSIONS[role])
    if role is Role.SUPPORT:
        permissions -= NEVER_FOR_SUPPORT
    return permissions


def can_grant(role: Role, permission: Permission) -> bool:
    if role is Role.SUPPORT and permission in NEVER_FOR_SUPPORT:
        return False
    return permission in GRANTABLE_PERMISSIONS[role]


def outranks(actor: Role, target: Role) -> bool:
    return ROLE_RANK[actor] > ROLE_RANK[target]
