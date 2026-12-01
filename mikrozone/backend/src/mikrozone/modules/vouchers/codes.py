"""Codes de tickets : courts, lisibles, imprévisibles.

Alphabet de 31 caractères sans ambiguïté (ni 0/O, 1/I/L) ; 8 caractères ≈ 39,6 bits d'entropie
(exigence : au moins 32). Tirage par ``secrets`` (générateur cryptographique). Le même code sert
d'identifiant et de mot de passe sur le routeur, comme les tickets habituels des Wi-Fi Zones.
"""

from __future__ import annotations

import math
import secrets

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
LENGTH = 8
ENTROPY_BITS = LENGTH * math.log2(len(ALPHABET))
CODE_DOMAIN = "voucher_code"  # domaine des empreintes HMAC et des chiffrés


def generate() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))


def normalize(value: str) -> str | None:
    """Code saisi par une personne (espaces, minuscules, tirets tolérés). None si invalide :
    les caractères ambigus (0, O, 1, I, L) n'existent dans aucun code."""
    cleaned = value.strip().upper().replace(" ", "").replace("-", "")
    if len(cleaned) != LENGTH or any(c not in ALPHABET for c in cleaned):
        return None
    return cleaned


def hint(code: str) -> str:
    """Indice affichable sans révéler le code (4 derniers caractères)."""
    return f"…{code[-4:]}"
