"""Textes du bot (français) et mise en forme. Tout texte saisi par un utilisateur est échappé."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from typing import Any

from mikrozone.core.errors import AppError, InsufficientFundsError
from mikrozone.tenancy import ActorContext, Permission, Role

MAX_AMOUNT = 10_000_000
_NBSP = " "  # espace fine insécable (séparateur de milliers)


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def fcfa(amount_minor: int) -> str:
    sign = "−" if amount_minor < 0 else ""
    # Espaces insécables : « FCFA » ne passe jamais seul à la ligne.
    return f"{sign}{abs(amount_minor):,}".replace(",", _NBSP) + "\u00a0FCFA"


def parse_amount(text: str) -> int | None:
    """« 10000 », « 10 000 », « 10.000 » → 10000. Refuse le reste (décimales, lettres)."""
    cleaned = re.sub(r"[\s.  ]", "", text.strip().lower().removesuffix("fcfa").strip())
    if not cleaned.isdigit():
        return None
    value = int(cleaned)
    return value if 0 < value <= MAX_AMOUNT else None


STATUS = {
    "pending": "en attente de rattachement",
    "active": "actif",
    "suspended": "suspendu",
    "closed": "fermé",
}
ROLE = {
    Role.OWNER: "propriétaire",
    Role.MANAGER: "gestionnaire",
    Role.SELLER: "vendeur",
    Role.RESELLER: "revendeur",
    Role.SUPPORT: "support",
}
OPERATION = {
    "topup": "Rechargement",
    "reserve": "Achat (réservé)",
    "release": "Achat annulé",
    "capture": "Achat confirmé",
    "adjustment": "Correction",
    "reversal": "Annulation",
    "commission_accrual": "Commission",
}

NOT_LINKED = (
    "Votre compte Telegram n'est rattaché à aucune Wi-Fi Zone.\n"
    "Ouvrez le lien d'invitation reçu de votre gestionnaire pour commencer."
)
CHOOSE_ORG = "Vous appartenez à plusieurs organisations. Choisissez-en une avec /org."
RESELLERS_ONLY = "Cette commande est réservée aux revendeurs."
COMING_SOON = "Cette fonction arrive avec la gestion des tickets (prochaine étape du projet)."
CANCELLED = "Opération annulée."
ASK_AMOUNT = "Montant en FCFA ? (ex. 10000)"
BAD_AMOUNT = f"Montant invalide. Indiquez un nombre entier entre 1 et {fcfa(MAX_AMOUNT)}."
ASK_REFERENCE = "Référence du paiement ? (numéro de transaction Mobile Money, numéro de reçu…)"
CONFIRM_HINT = "Vérifiez puis confirmez (valable 5 minutes)."


def help_text(actor: ActorContext | None) -> str:
    lines = ["<b>MikroZone</b> — commandes disponibles :", ""]
    if actor is None:
        return "\n".join(
            [*lines, "/start — rattacher votre compte avec votre lien", "/help — aide"]
        )
    if Permission.RESELLERS_BUY_LOT in actor.permissions:
        lines += [
            "/balance — mon solde, mon crédit, ma dette",
            "/pay — déclarer un paiement à mon gestionnaire",
            "/history — mes dernières opérations",
        ]
    if actor.has(Permission.RESELLERS_MANAGE) or actor.has(Permission.RESELLERS_WALLET_READ_ANY):
        lines += [
            "/resellers — liste des revendeurs",
            "/reseller_wallet — portefeuille d'un revendeur",
        ]
    if actor.has(Permission.RESELLERS_MANAGE):
        lines += [
            "/reseller_add — ajouter un revendeur",
            "/reseller_credit — fixer le prêt d'un revendeur",
            "/reseller_suspend — suspendre un revendeur",
            "/reseller_reactivate — réactiver un revendeur",
        ]
    if actor.has(Permission.RESELLERS_TOPUP_APPROVE):
        lines += [
            "/reseller_topup — enregistrer un paiement reçu",
            "/topups — paiements déclarés à valider",
        ]
    lines += [
        "/approvals — validations qui m'attendent",
        "/org — changer d'organisation",
        "/cancel — annuler l'opération en cours",
    ]
    return "\n".join(lines)


def welcome(organization: str, role: Role) -> str:
    return (
        f"Bienvenue dans <b>{esc(organization)}</b> en tant que {ROLE[role]}.\n"
        "Tapez /help pour voir ce que vous pouvez faire."
    )


def wallet(view: Any, *, title: str | None = None) -> str:
    lines = [title or f"<b>{esc(view.code)}</b> — {STATUS.get(view.status, view.status)}"]
    if title and view.status != "active":
        lines.append(f"Statut : <b>{STATUS.get(view.status, view.status)}</b>")
    lines.append(f"Solde : <b>{fcfa(view.balance_minor)}</b>")
    if view.debt_minor:
        lines.append(f"Dette (prêt utilisé) : {fcfa(view.debt_minor)}")
    if view.credit_limit_minor:
        lines.append(f"Prêt autorisé : {fcfa(view.credit_limit_minor)}")
    if view.reserved_minor:
        lines.append(f"Bloqué par un achat en cours : {fcfa(view.reserved_minor)}")
    lines.append(f"Disponible pour acheter : <b>{fcfa(view.spendable_minor)}</b>")
    return "\n".join(lines)


def statement(lines: Sequence[Any]) -> str:
    if not lines:
        return "Aucune opération pour l'instant."
    out = ["<b>Dernières opérations</b>"]
    for line in lines:
        label = OPERATION.get(line.type, line.type)
        sign = "+" if line.amount_minor > 0 else ""
        out.append(
            f"{line.created_at:%d/%m %H:%M} · {label} : {sign}{fcfa(line.amount_minor)}"
            f" → {fcfa(line.balance_after_minor)}"
        )
    return "\n".join(out)


def resellers_list(items: Sequence[Any]) -> str:
    if not items:
        return "Aucun revendeur. Ajoutez-en un avec /reseller_add."
    out = ["<b>Revendeurs</b>"]
    for r in items:
        credit = f" · prêt {fcfa(r.credit_limit_minor)}" if r.credit_limit_minor else ""
        out.append(
            f"{esc(r.code)} {esc(r.display_name)} — {STATUS.get(r.status, r.status)} — "
            f"{fcfa(r.balance_minor)}{credit}"
        )
    return "\n".join(out)


def topup_line(topup: Any) -> str:
    return (
        f"<b>{esc(topup.reseller_code)}</b> {esc(topup.reseller_name)} : "
        f"{fcfa(topup.amount_minor)} — réf. <code>{esc(topup.external_reference or '-')}</code>"
    )


def error(exc: Exception) -> str:
    if isinstance(exc, InsufficientFundsError):
        available = exc.extra.get("available_minor")
        detail = f" Disponible : {fcfa(int(available))}." if available is not None else ""
        return f"⚠️ Solde insuffisant.{detail}"
    if isinstance(exc, AppError):
        if exc.status_code == 403 and exc.detail == exc.title:
            return "⛔ Vous n'êtes pas autorisé à faire cela."
        return f"⚠️ {esc(exc.detail)}"
    return "⚠️ Une erreur inattendue s'est produite. Réessayez dans un instant."
