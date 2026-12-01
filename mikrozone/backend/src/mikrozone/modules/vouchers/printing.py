"""Impression des tickets : planche A4 (40 par page) ou rouleau thermique 58 mm.

Le fichier contient des codes : il est produit en mémoire, jamais écrit sur disque, et envoyé
par Telegram en contenu protégé (ni transfert ni enregistrement).
"""

from __future__ import annotations

import io
from typing import Literal

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas

from mikrozone.core.units import offer_limits, plain_amount
from mikrozone.modules.vouchers.service import PrintableBatch

Format = Literal["pdf_a4", "pdf_thermal_58"]

_COLS, _ROWS = 4, 10
_THERMAL_WIDTH, _THERMAL_TICKET, _THERMAL_PER_PAGE = 58 * mm, 34 * mm, 40


def _ticket(
    canvas: Canvas, box: tuple[float, float, float, float], batch: PrintableBatch, code: str
) -> None:
    """Un ticket dans la boîte (x, y, largeur, hauteur), (x, y) = coin inférieur gauche."""
    x, y, width, height = box
    canvas.setLineWidth(0.4)
    canvas.setDash(2, 2)
    canvas.rect(x, y, width, height)
    canvas.setDash()
    center = x + width / 2
    canvas.setFont("Helvetica", 7)
    canvas.drawCentredString(center, y + height - 9, batch.batch.hotspot_name[:32])
    canvas.setFont("Helvetica-Bold", 8)
    title = f"{batch.batch.offer_name} - {plain_amount(batch.codes[0].price_minor)}"
    canvas.drawCentredString(center, y + height - 19, title[:36])
    canvas.setFont("Courier-Bold", 13)
    canvas.drawCentredString(center, y + height / 2 - 6, code)
    canvas.setFont("Helvetica", 6)
    limits = offer_limits(batch.uptime_limit_s, batch.validity_s, batch.data_limit_bytes)
    canvas.drawCentredString(center, y + 11, limits[:48])
    canvas.drawCentredString(center, y + 4, "Code = identifiant et mot de passe")


def render(batch: PrintableBatch, fmt: Format = "pdf_a4") -> bytes:
    if not batch.codes:
        raise ValueError("Aucun ticket à imprimer")
    buffer = io.BytesIO()
    if fmt == "pdf_a4":
        canvas = Canvas(buffer, pagesize=A4)
        page_w, page_h = A4
        margin = 10 * mm
        width = (page_w - 2 * margin) / _COLS
        height = (page_h - 2 * margin) / _ROWS
        per_page = _COLS * _ROWS
        for index, item in enumerate(batch.codes):
            if index and index % per_page == 0:
                canvas.showPage()
            slot = index % per_page
            col, row = slot % _COLS, slot // _COLS
            x = margin + col * width
            y = page_h - margin - (row + 1) * height
            _ticket(canvas, (x, y, width, height), batch, item.code)
    else:
        count = min(len(batch.codes), _THERMAL_PER_PAGE)
        canvas = Canvas(buffer, pagesize=(_THERMAL_WIDTH, count * _THERMAL_TICKET))
        for index, item in enumerate(batch.codes):
            slot = index % _THERMAL_PER_PAGE
            if index and slot == 0:
                remaining = min(len(batch.codes) - index, _THERMAL_PER_PAGE)
                canvas.showPage()
                canvas.setPageSize((_THERMAL_WIDTH, remaining * _THERMAL_TICKET))
            page_h = canvas._pagesize[1]
            y = page_h - (slot + 1) * _THERMAL_TICKET
            box = (2 * mm, y + 1 * mm, _THERMAL_WIDTH - 4 * mm, _THERMAL_TICKET - 2 * mm)
            _ticket(canvas, box, batch, item.code)
    canvas.setTitle(f"Tickets {batch.batch.offer_name}")
    canvas.setAuthor("MikroZone")
    canvas.save()
    return buffer.getvalue()


def filename(batch: PrintableBatch, fmt: Format = "pdf_a4") -> str:
    suffix = "58mm" if fmt == "pdf_thermal_58" else "A4"
    return f"tickets-{batch.batch.id.hex[:8]}-{suffix}.pdf"
