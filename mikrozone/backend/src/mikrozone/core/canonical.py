"""Sérialisation JSON canonique : même contenu → mêmes octets → même empreinte."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def canonical_json(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode()


def sha256_of(value: Mapping[str, Any]) -> bytes:
    return hashlib.sha256(canonical_json(value)).digest()
