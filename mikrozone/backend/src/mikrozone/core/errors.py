"""Erreurs métier et leur traduction HTTP (RFC 9457, ``application/problem+json``).

Chaque erreur a un ``code`` stable que le bot et l'API utilisent pour choisir un message.
Une ressource d'une autre organisation, ou d'un autre revendeur, répond « introuvable » :
on ne révèle pas son existence.
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    status_code: int = 400
    code: str = "bad_request"
    title: str = "Requête invalide"

    def __init__(self, detail: str | None = None, *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(detail or self.title)
        self.detail = detail or self.title
        self.extra = extra or {}


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    title = "Ressource introuvable"


class UnauthorizedError(AppError):
    status_code = 401
    code = "unauthorized"
    title = "Authentification requise"


class ForbiddenError(AppError):
    status_code = 403
    code = "forbidden"
    title = "Accès refusé"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"
    title = "Conflit"


class ConfirmationError(AppError):
    """Confirmation absente, expirée, déjà utilisée ou ne correspondant pas à l'action."""

    status_code = 409
    code = "confirmation_invalid"
    title = "Confirmation invalide"


class ApprovalError(AppError):
    status_code = 409
    code = "approval_invalid"
    title = "Validation invalide"


class RouterNetworkDisabledError(AppError):
    """Garde-fou : aucune connexion à un routeur réel sans activation et validation explicites."""

    status_code = 503
    code = "router_network_disabled"
    title = "Connexion aux routeurs désactivée"


class RouterNotApprovedError(AppError):
    status_code = 409
    code = "router_not_approved"
    title = "Connexion au routeur non validée"


class InsufficientFundsError(AppError):
    """Solde (crédit autorisé compris) insuffisant pour l'opération."""

    status_code = 409
    code = "wallet.insufficient_funds"
    title = "Solde insuffisant"
