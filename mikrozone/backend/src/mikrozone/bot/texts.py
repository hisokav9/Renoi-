"""Textes du bot (français) et mise en forme. Tout texte saisi par un utilisateur est échappé."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from typing import Any

from mikrozone.core.errors import AppError, InsufficientFundsError
from mikrozone.core.units import offer_limits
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
    "sale": "Vente",
}
BATCH_STATUS = {
    "draft": "en préparation",
    "reserved": "en préparation",
    "generating": "installation sur le routeur…",
    "assigned": "prêt",
    "completed": "prêt",
    "partially_used": "en cours d'utilisation",
    "failed": "échec (montant rendu)",
    "cancelled": "annulé",
}

NOT_LINKED = (
    "Votre compte Telegram n'est rattaché à aucune Wi-Fi Zone.\n"
    "Ouvrez le lien d'invitation reçu de votre gestionnaire pour commencer."
)
CHOOSE_ORG = "Vous appartenez à plusieurs organisations. Choisissez-en une avec /org."
RESELLERS_ONLY = "Cette commande est réservée aux revendeurs."
COMING_SOON = "Cette fonction arrive dans une prochaine étape du projet."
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
            "/packages — forfaits et prix revendeur",
            "/buy_lot — acheter un lot de tickets",
            "/my_vouchers — mes tickets (PDF à imprimer)",
            "/my_sales — déclarer une vente, mes commissions",
            "/my_report — mon bilan",
        ]
    if actor.has(Permission.OFFERS_MANAGE):
        lines += [
            "/zones — zones et forfaits",
            "/zone_add — ajouter une zone (Wi-Fi Zone)",
            "/offer_add — ajouter un forfait",
        ]
    if actor.has(Permission.VOUCHERS_GENERATE):
        lines.append("/vouchers — stock de tickets, générer un lot, PDF")
    if actor.has(Permission.SALES_RECORD_COUNTER):
        lines.append("/sell — vendre un ticket au comptoir")
    if actor.has(Permission.COMMISSIONS_MANAGE):
        lines.append("/commission_rules — commissions des revendeurs")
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
        if exc.detail != exc.title:
            return f"⚠️ {esc(exc.detail)}"
        available = exc.extra.get("available_minor", exc.extra.get("spendable_minor"))
        detail = f" Disponible : {fcfa(int(available))}." if available is not None else ""
        needed = exc.extra.get("needed_minor")
        if needed is not None:
            detail += f" Nécessaire : {fcfa(int(needed))}."
        return f"⚠️ Solde insuffisant.{detail}"
    if isinstance(exc, ValueError):  # saisie refusée par un service (message rédigé par nous)
        return f"⚠️ {esc(exc)}"
    if isinstance(exc, AppError):
        if exc.status_code == 403 and exc.detail == exc.title:
            return "⛔ Vous n'êtes pas autorisé à faire cela."
        return f"⚠️ {esc(exc.detail)}"
    return "⚠️ Une erreur inattendue s'est produite. Réessayez dans un instant."


# ------------------------------------------------------------------ lot 3 : tickets


def offer_label(offer: Any, *, price_minor: int | None = None) -> str:
    """« 1 heure — 200 FCFA » (texte de bouton : sans balise)."""
    return f"{offer.name} — {fcfa(offer.price_minor if price_minor is None else price_minor)}"


def offer_line(offer: Any) -> str:
    limits = offer_limits(offer.uptime_limit_s, offer.validity_s, offer.data_limit_bytes)
    speed = f", débit {esc(offer.rate_limit)}" if offer.rate_limit else ""
    return f"• <b>{esc(offer.name)}</b> — {fcfa(offer.price_minor)} ({limits}{speed})"


def offer_draft(name: str, price_minor: int, uptime_s: int, rate: str | None) -> str:
    limits = offer_limits(uptime_s, None, None)
    speed = f", débit {esc(rate)}" if rate else ""
    return f"• <b>{esc(name)}</b> — {fcfa(price_minor)} ({limits}{speed})"


def zones_and_offers(zones: Sequence[Any], offers: Sequence[Any]) -> str:
    if not zones:
        return "Aucune zone. Créez-en une avec /zone_add."
    out = ["<b>Zones et forfaits</b>"]
    for zone in zones:
        out.append("")
        out.append(f"📶 <b>{esc(zone.name)}</b>")
        mine = [o for o in offers if o.hotspot_id == zone.id]
        out += [offer_line(o) for o in mine] or ["  (aucun forfait : /offer_add)"]
    return "\n".join(out)


def catalogue(items: Sequence[Any]) -> str:
    if not items:
        return "Aucun forfait n'est encore proposé aux revendeurs. Voyez votre gestionnaire."
    out = ["<b>Forfaits disponibles</b>"]
    for item in items:
        offer = item.offer
        limits = offer_limits(offer.uptime_limit_s, offer.validity_s, offer.data_limit_bytes)
        out.append(
            f"• <b>{esc(offer.name)}</b> ({esc(offer.hotspot_name)}, {limits}) : "
            f"vous payez {fcfa(item.wholesale_minor)}, prix conseillé {fcfa(item.retail_minor)}"
        )
    out.append("\nAchetez un lot avec /buy_lot.")
    return "\n".join(out)


def lot_quote(quote: Any) -> str:
    after = quote.spendable_minor - quote.total_minor
    return (
        "<b>Achat d'un lot</b>\n"
        f"Forfait : {esc(quote.offer.name)} ({esc(quote.offer.hotspot_name)})\n"
        f"Quantité : {quote.quantity} tickets × {fcfa(quote.unit_price_minor)}\n"
        f"Total : <b>{fcfa(quote.total_minor)}</b>\n"
        f"Disponible après l'achat : {fcfa(after)}\n"
        f"Revente conseillée : {fcfa(quote.retail_minor)} le ticket\n" + CONFIRM_HINT
    )


def batches(items: Sequence[Any]) -> str:
    if not items:
        return "Aucun lot pour l'instant."
    out = ["<b>Derniers lots</b>"]
    for b in items:
        status = BATCH_STATUS.get(b.status, b.status)
        out.append(
            f"{b.created_at:%d/%m %H:%M} · {b.quantity} × {esc(b.offer_name)} — {status}"
            + (f" · {b.available} restants" if b.status in ("assigned", "completed") else "")
        )
    return "\n".join(out)


def batch_button(batch: Any) -> str:
    return f"{batch.quantity} × {batch.offer_name} ({batch.created_at:%d/%m})"


def stock(lines: Sequence[Any]) -> str:
    if not lines:
        return "Aucun forfait. Créez-en un avec /offer_add."
    out = ["<b>Stock de tickets (vente au comptoir)</b>"]
    out += [f"• {esc(s.offer_name)} ({esc(s.hotspot_name)}) : <b>{s.available}</b>" for s in lines]
    return "\n".join(out)


def reseller_report(wallet_view: Any, stock_lines: Sequence[Any], summary: Any) -> str:
    out = ["<b>Mon bilan</b>"]
    if stock_lines:
        out += [
            f"• {esc(s.offer_name)} : {s.available} disponibles, {s.sold} vendus"
            for s in stock_lines
        ]
    else:
        out.append("Aucun ticket. Achetez un lot avec /buy_lot.")
    out.append(f"Ventes déclarées : {summary.count} ({fcfa(summary.amount_minor)})")
    out.append(f"Commissions reçues : {fcfa(summary.commission_minor)}")
    out.append(f"Solde : <b>{fcfa(wallet_view.balance_minor)}</b>")
    return "\n".join(out)


def rules(items: Sequence[Any]) -> str:
    if not items:
        return "<b>Commissions</b>\nAucune règle : les revendeurs ne touchent pas de commission."
    out = ["<b>Commissions (à chaque vente déclarée)</b>"]
    for r in items:
        who = esc(r.reseller_name) if r.reseller_name else "Tous les revendeurs"
        value = (
            fcfa(r.rule_value) + " par ticket"
            if r.rule_type == "fixed_per_voucher"
            else f"{r.rule_value / 100:g} % du prix de vente"
        )
        trigger = "" if r.trigger == "sale_confirmed" else " (à l'activation)"
        out.append(f"• {who} : {value}{trigger}")
    out.append("\nLa règle propre à un revendeur l'emporte sur la règle générale.")
    return "\n".join(out)


def parse_commission(text: str) -> tuple[str, int] | None:
    """« 50 » → fixe 50 FCFA ; « 10% » ou « 2,5 % » → pourcentage en points de base."""
    value = text.strip().replace(" ", "").replace(",", ".")
    if value.endswith("%"):
        try:
            percent = float(value[:-1])
        except ValueError:
            return None
        basis_points = round(percent * 100)
        return ("percent_of_collected", basis_points) if 0 <= basis_points <= 10_000 else None
    if value in ("0", "0fcfa"):
        return ("fixed_per_voucher", 0)
    amount = parse_amount(value)
    return ("fixed_per_voucher", amount) if amount is not None else None
