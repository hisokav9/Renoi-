"""Identifiants triés dans le temps (UUID version 7, RFC 9562).

Les UUID v7 gardent les index B-tree compacts (insertions quasi séquentielles) tout en restant
uniques et non devinables. Python ajoute ``uuid.uuid7`` en 3.14 ; cette implémentation garde la
compatibilité avec 3.12+. Reprise du backend EdTech.
"""

from __future__ import annotations

import os
import time
import uuid

_48_BITS = (1 << 48) - 1
_12_BITS = (1 << 12) - 1
_62_BITS = (1 << 62) - 1


def uuid7() -> uuid.UUID:
    timestamp_ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    value = (timestamp_ms & _48_BITS) << 80
    value |= 0x7 << 76  # version
    value |= ((rand >> 62) & _12_BITS) << 64
    value |= 0b10 << 62  # variante RFC 4122
    value |= rand & _62_BITS
    return uuid.UUID(int=value)
