"""Coffre de secrets : chiffrement enveloppe AES-256-GCM côté application (DT-08).

* La clé maîtresse ne vit pas en base (``MZ_SECRETS_KEYS``) ; chaque chiffré mémorise
  l'identifiant de la clé utilisée, ce qui permet la rotation.
* Les données associées (AAD) lient le chiffré à sa ligne, à son organisation et à son usage :
  un chiffré recopié ailleurs (autre ligne, autre organisation, autre usage) ne se déchiffre plus.
* Les empreintes HMAC (codes de tickets, numéros, adresses MAC) utilisent une clé distincte,
  dérivée par organisation et par domaine : une même valeur donne des empreintes différentes
  d'une organisation à l'autre.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import CheckConstraint, ForeignKey, Text, UniqueConstraint, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.core.errors import NotFoundError
from mikrozone.core.ids import uuid7
from mikrozone.infra.db import Base, session_tenant
from mikrozone.settings import Settings

_NONCE_BYTES = 12
_SEAL_VERSION = 1


class SecretPurpose(StrEnum):
    # Noms d'usage, pas des valeurs secrètes (faux positifs de la règle S105).
    ROUTER_API_PASSWORD = "router_api_password"  # noqa: S105
    ROUTER_BACKUP_PASSWORD = "router_backup_password"  # noqa: S105
    PAYMENT_CREDENTIALS = "payment_credentials"
    PAYMENT_WEBHOOK_SECRET = "payment_webhook_secret"  # noqa: S105


class Secret(Base):
    __tablename__ = "secrets"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        CheckConstraint(
            "purpose IN ('router_api_password', 'router_backup_password', "
            "'payment_credentials', 'payment_webhook_secret')",
            name="purpose",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("organizations.id"))
    purpose: Mapped[str] = mapped_column(Text)
    key_id: Mapped[str] = mapped_column(Text)
    nonce: Mapped[bytes]
    ciphertext: Mapped[bytes]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    rotated_at: Mapped[datetime | None]


class SecretIntegrityError(RuntimeError):
    """Chiffré altéré, déplacé ou clé inconnue. Jamais montré tel quel à l'utilisateur."""


class SecretVault:
    def __init__(self, keyring: Mapping[str, bytes], active_key_id: str, hmac_key: bytes) -> None:
        if active_key_id not in keyring:
            raise ValueError("Clé active absente du trousseau")
        self._keyring = dict(keyring)
        self._active = active_key_id
        self._hmac_key = hmac_key

    @classmethod
    def from_settings(cls, settings: Settings) -> SecretVault:
        return cls(settings.secret_keyring, settings.secrets_active_key, settings.hmac_key_bytes)

    @staticmethod
    def _aad(secret_id: uuid.UUID, organization_id: uuid.UUID | None, purpose: str) -> bytes:
        return f"mz-secret|{secret_id}|{organization_id or 'platform'}|{purpose}".encode()

    def _encrypt(self, secret: Secret, plaintext: bytes) -> None:
        nonce = os.urandom(_NONCE_BYTES)
        aad = self._aad(secret.id, secret.organization_id, secret.purpose)
        secret.key_id = self._active
        secret.nonce = nonce
        secret.ciphertext = AESGCM(self._keyring[self._active]).encrypt(nonce, plaintext, aad)

    def _decrypt(self, secret: Secret) -> bytes:
        key = self._keyring.get(secret.key_id)
        if key is None:
            raise SecretIntegrityError(f"Clé de chiffrement inconnue : {secret.key_id}")
        aad = self._aad(secret.id, secret.organization_id, secret.purpose)
        try:
            return AESGCM(key).decrypt(secret.nonce, secret.ciphertext, aad)
        except InvalidTag as exc:
            raise SecretIntegrityError("Secret altéré ou déplacé") from exc

    @staticmethod
    def _check_session(session: AsyncSession, organization_id: uuid.UUID) -> None:
        if session_tenant(session) != organization_id:
            raise RuntimeError("Le secret doit être écrit dans la session de son organisation")

    async def put(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        purpose: SecretPurpose,
        plaintext: bytes,
    ) -> uuid.UUID:
        self._check_session(session, organization_id)
        secret = Secret(id=uuid7(), organization_id=organization_id, purpose=purpose.value)
        self._encrypt(secret, plaintext)
        session.add(secret)
        await session.flush()
        return secret.id

    async def _load(
        self, session: AsyncSession, secret_id: uuid.UUID, purpose: SecretPurpose, *, lock: bool
    ) -> Secret:
        stmt = select(Secret).where(Secret.id == secret_id, Secret.purpose == purpose.value)
        if lock:
            stmt = stmt.with_for_update()
        # RLS : un secret d'une autre organisation est simplement introuvable.
        secret = (await session.execute(stmt)).scalar_one_or_none()
        if secret is None:
            raise NotFoundError("Secret introuvable")
        return secret

    async def get(
        self, session: AsyncSession, secret_id: uuid.UUID, purpose: SecretPurpose
    ) -> bytes:
        return self._decrypt(await self._load(session, secret_id, purpose, lock=False))

    async def replace(
        self, session: AsyncSession, secret_id: uuid.UUID, purpose: SecretPurpose, plaintext: bytes
    ) -> None:
        secret = await self._load(session, secret_id, purpose, lock=True)
        self._encrypt(secret, plaintext)
        secret.rotated_at = datetime.now(UTC)
        await session.flush()

    async def rotate(
        self, session: AsyncSession, secret_id: uuid.UUID, purpose: SecretPurpose
    ) -> bool:
        """Rechiffre avec la clé active si nécessaire. Renvoie True si le secret a changé."""
        secret = await self._load(session, secret_id, purpose, lock=True)
        if secret.key_id == self._active:
            return False
        self._encrypt(secret, self._decrypt(secret))
        secret.rotated_at = datetime.now(UTC)
        await session.flush()
        return True

    @staticmethod
    def _seal_aad(organization_id: uuid.UUID, domain: str, record_id: uuid.UUID) -> bytes:
        return f"mz-seal|{domain}|{organization_id}|{record_id}".encode()

    def seal(
        self, organization_id: uuid.UUID, domain: str, record_id: uuid.UUID, plaintext: bytes
    ) -> bytes:
        """Chiffre une petite valeur stockée dans la ligne qui la porte (ex. code de ticket).

        Format : version (1 octet) | longueur de l'identifiant de clé (1) | identifiant | nonce
        (12) | chiffré. Lié à l'organisation, au domaine et à la ligne (AAD)."""
        key_id = self._active.encode()
        nonce = os.urandom(_NONCE_BYTES)
        sealed = AESGCM(self._keyring[self._active]).encrypt(
            nonce, plaintext, self._seal_aad(organization_id, domain, record_id)
        )
        return bytes([_SEAL_VERSION, len(key_id)]) + key_id + nonce + sealed

    def open_sealed(
        self, organization_id: uuid.UUID, domain: str, record_id: uuid.UUID, sealed: bytes
    ) -> bytes:
        try:
            version, size = sealed[0], sealed[1]
            key_id = sealed[2 : 2 + size].decode()
            nonce = sealed[2 + size : 2 + size + _NONCE_BYTES]
            body = sealed[2 + size + _NONCE_BYTES :]
        except (IndexError, UnicodeDecodeError) as exc:
            raise SecretIntegrityError("Chiffré illisible") from exc
        key = self._keyring.get(key_id)
        if version != _SEAL_VERSION or key is None:
            raise SecretIntegrityError("Version ou clé de chiffrement inconnue")
        try:
            return AESGCM(key).decrypt(
                nonce, body, self._seal_aad(organization_id, domain, record_id)
            )
        except InvalidTag as exc:
            raise SecretIntegrityError("Chiffré altéré ou déplacé") from exc

    def fingerprint(self, organization_id: uuid.UUID, domain: str, value: str) -> bytes:
        """Empreinte HMAC-SHA256 stable, propre à l'organisation et au domaine (ex. ``voucher``)."""
        derived = hmac.new(
            self._hmac_key, f"mz-hmac|{organization_id}|{domain}".encode(), hashlib.sha256
        ).digest()
        return hmac.new(derived, value.encode(), hashlib.sha256).digest()
