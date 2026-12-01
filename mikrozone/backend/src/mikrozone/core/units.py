"""Libellés de durées et de volumes, partagés par le bot et l'impression."""

from __future__ import annotations

import re

_MINUTE, _HOUR, _DAY = 60, 3600, 86_400
_DURATION = re.compile(r"^\s*(\d{1,4})\s*(min|mn|m|h|j|d|jours?|heures?|minutes?)\s*$", re.I)
_UNITS = {"min": _MINUTE, "mn": _MINUTE, "m": _MINUTE, "h": _HOUR, "j": _DAY, "d": _DAY}


def duration_label(seconds: int) -> str:
    if seconds % _DAY == 0:
        days = seconds // _DAY
        return f"{days} jour" + ("s" if days > 1 else "")
    if seconds % _HOUR == 0:
        return f"{seconds // _HOUR} h"
    if seconds >= _HOUR:
        return f"{seconds // _HOUR} h {seconds % _HOUR // _MINUTE:02d}"
    return f"{seconds // _MINUTE} min"


def parse_duration(text: str) -> int | None:
    """« 30min », « 1h », « 24 h », « 7j », « 2 jours » → secondes (None si illisible)."""
    match = _DURATION.match(text)
    if match is None:
        return None
    value, unit = int(match.group(1)), match.group(2).lower()
    if unit.startswith("jour"):
        unit = "j"
    elif unit.startswith("heure"):
        unit = "h"
    elif unit.startswith("minute"):
        unit = "min"
    seconds = value * _UNITS[unit]
    return seconds if 0 < seconds <= 366 * _DAY else None


def data_label(size: int) -> str:
    gigabyte, megabyte = 1024**3, 1024**2
    if size >= gigabyte and size % gigabyte == 0:
        return f"{size // gigabyte} Go"
    return f"{size // megabyte} Mo"


def offer_limits(
    uptime_limit_s: int | None, validity_s: int | None, data_limit_bytes: int | None
) -> str:
    parts = []
    if uptime_limit_s:
        parts.append(f"{duration_label(uptime_limit_s)} de connexion")
    if validity_s:
        parts.append(f"valable {duration_label(validity_s)}")
    if data_limit_bytes:
        parts.append(data_label(data_limit_bytes))
    return ", ".join(parts)


def plain_amount(minor: int) -> str:
    """Montant en FCFA avec espaces ordinaires (polices PDF de base)."""
    return f"{minor:,}".replace(",", " ") + " FCFA"
