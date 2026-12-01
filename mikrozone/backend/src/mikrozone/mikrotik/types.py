"""Types échangés avec un routeur RouterOS. Aucun ne porte de commande brute."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime

from pydantic import SecretStr

# Forme simple « rx/tx » de RouterOS (ex. 512k/2M). Les formes avancées (rafales) seront
# ajoutées si un forfait en a besoin, avec leurs tests.
_RATE = r"\d+[kKmMgG]?"
RATE_LIMIT_PATTERN = re.compile(rf"^{_RATE}(/{_RATE})?$")
# Noms acceptés pour les comptes et profils (plus strict que RouterOS, volontairement).
NAME_PATTERN = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
MAX_USERS_PER_CALL = 200


class RouterError(Exception):
    """Erreur renvoyée par le routeur (commande refusée)."""


class RouterUnreachableError(RouterError):
    """Routeur injoignable (tunnel coupé, délai dépassé)."""


def check_name(value: str, label: str) -> str:
    if not NAME_PATTERN.fullmatch(value):
        raise ValueError(f"{label} invalide : {value!r}")
    return value


def check_rate_limit(value: str | None) -> str | None:
    if value is not None and not RATE_LIMIT_PATTERN.fullmatch(value):
        raise ValueError(f"Limite de débit invalide : {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class RouterTarget:
    """Construit par le module network depuis la base, jamais par l'appelant."""

    router_id: uuid.UUID
    address: str | None  # adresse du tunnel WireGuard (lot 4) ; None tant que non enrôlé
    api_port: int
    username: str | None
    password: SecretStr | None
    tls_cert_sha256: bytes | None
    routeros_version: str | None
    active: bool
    connection_approved: bool


@dataclass(frozen=True, slots=True)
class SystemInfo:
    identity: str
    board_name: str
    routeros_version: str
    architecture: str
    uptime_s: int
    cpu_load_pct: int
    free_memory: int
    free_storage: int
    clock_utc: datetime | None


@dataclass(frozen=True, slots=True)
class RosUserProfileSpec:
    name: str
    rate_limit: str | None = None
    shared_users: int = 1
    session_timeout_s: int | None = None
    idle_timeout_s: int | None = None
    keepalive_timeout_s: int | None = None
    address_pool: str | None = None

    def __post_init__(self) -> None:
        check_name(self.name, "Nom de profil")
        check_rate_limit(self.rate_limit)
        if self.shared_users < 1:
            raise ValueError("shared_users doit être ≥ 1")


@dataclass(frozen=True, slots=True)
class RosUserProfile:
    ros_id: str
    spec: RosUserProfileSpec


@dataclass(frozen=True, slots=True)
class RosUserSpec:
    name: str
    password: SecretStr
    profile: str
    server: str | None = None  # None = tous les serveurs Hotspot du routeur
    limit_uptime_s: int | None = None
    limit_bytes_total: int | None = None
    comment: str | None = None
    disabled: bool = False

    def __post_init__(self) -> None:
        check_name(self.name, "Nom d'utilisateur")
        check_name(self.profile, "Nom de profil")


@dataclass(frozen=True, slots=True)
class RosUser:
    """Compte Hotspot tel que lu sur le routeur (le mot de passe n'est jamais relu)."""

    ros_id: str
    name: str
    profile: str
    server: str | None
    limit_uptime_s: int | None
    limit_bytes_total: int | None
    comment: str | None
    disabled: bool
    uptime_used_s: int
    bytes_in: int
    bytes_out: int


@dataclass(frozen=True, slots=True)
class RosActiveSession:
    ros_id: str
    user: str
    server: str
    address: str
    mac_address: str
    uptime_s: int
    bytes_in: int
    bytes_out: int


@dataclass(frozen=True, slots=True)
class RosFile:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class RosWalledGardenEntry:
    dst_host: str
    comment: str | None = None


@dataclass(frozen=True, slots=True)
class RosHotspotProfile:
    name: str
    html_directory: str
    login_by: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VersionedScript:
    name: str
    version: str
    source: str
    sha256: str


@dataclass(frozen=True, slots=True)
class MikhmonArtifacts:
    """Objets lus pour la détection de Mikhmon (lot 6) : scripts de connexion des profils,
    scripts système, planificateurs. Lecture seule."""

    profile_on_login: dict[str, str]
    system_scripts: dict[str, str | None]  # nom -> commentaire
    schedulers: dict[str, str | None]  # nom -> commentaire
