"""Boutons. Les données de rappel ne portent que des identifiants (≤ 64 octets) : les droits sont
revérifiés côté serveur à chaque clic."""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


class OrgPick(CallbackData, prefix="org"):
    org: str


class ResellerPick(CallbackData, prefix="rp"):
    purpose: str  # wallet, topup, suspend, reactivate, credit
    rid: str


class ConfirmCb(CallbackData, prefix="cf"):
    cid: str
    ok: int


class TopupCb(CallbackData, prefix="tp"):
    op: str  # ok, no
    tid: str


class ApprovalCb(CallbackData, prefix="ap"):
    op: str  # ok, no
    aid: str


def _rows(buttons: Iterable[InlineKeyboardButton], per_row: int = 1) -> InlineKeyboardMarkup:
    items = list(buttons)
    return InlineKeyboardMarkup(
        inline_keyboard=[items[i : i + per_row] for i in range(0, len(items), per_row)]
    )


def confirm(confirmation_id: uuid.UUID) -> InlineKeyboardMarkup:
    cid = str(confirmation_id)
    return _rows(
        [
            InlineKeyboardButton(
                text="✅ Confirmer", callback_data=ConfirmCb(cid=cid, ok=1).pack()
            ),
            InlineKeyboardButton(text="✖ Annuler", callback_data=ConfirmCb(cid=cid, ok=0).pack()),
        ],
        per_row=2,
    )


def organizations(choices: Iterable[tuple[uuid.UUID, str]]) -> InlineKeyboardMarkup:
    return _rows(
        InlineKeyboardButton(text=name, callback_data=OrgPick(org=str(org)).pack())
        for org, name in choices
    )


def resellers(purpose: str, choices: Iterable[tuple[uuid.UUID, str]]) -> InlineKeyboardMarkup:
    return _rows(
        InlineKeyboardButton(
            text=label, callback_data=ResellerPick(purpose=purpose, rid=str(rid)).pack()
        )
        for rid, label in choices
    )


def topup_decision(topup_id: uuid.UUID) -> InlineKeyboardMarkup:
    tid = str(topup_id)
    return _rows(
        [
            InlineKeyboardButton(text="✅ Valider", callback_data=TopupCb(op="ok", tid=tid).pack()),
            InlineKeyboardButton(text="✖ Refuser", callback_data=TopupCb(op="no", tid=tid).pack()),
        ],
        per_row=2,
    )


def approval_decision(approval_id: uuid.UUID) -> InlineKeyboardMarkup:
    aid = str(approval_id)
    return _rows(
        [
            InlineKeyboardButton(
                text="✅ Approuver", callback_data=ApprovalCb(op="ok", aid=aid).pack()
            ),
            InlineKeyboardButton(
                text="✖ Refuser", callback_data=ApprovalCb(op="no", aid=aid).pack()
            ),
        ],
        per_row=2,
    )
