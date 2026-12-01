"""Configuration de l'application.

Tout vient de variables d'environnement préfixées ``MZ_`` (ou d'un fichier ``.env`` en
développement). Les secrets sont typés :class:`SecretStr` et n'apparaissent jamais dans les
journaux. Hors développement et tests, les valeurs par défaut non sûres sont refusées.
"""

from __future__ import annotations

import base64
import binascii
import json
from enum import StrEnum
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Clés de développement uniquement (refusées en préproduction et production).
_DEV_SECRETS_KEYS = '{"dev-2026": "ZGV2LW9ubHktbWlrcm96b25lLXNlY3JldHMta2V5ISE="}'
_DEV_HMAC_KEY = "ZGV2LW9ubHktbWlrcm96b25lLWhtYWMta2V5LTAwMzI="
_KEY_BYTES = 32


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


def _decode_key(value: str, label: str) -> bytes:
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{label} : base64 invalide") from exc
    if len(raw) != _KEY_BYTES:
        raise ValueError(f"{label} : 32 octets attendus, {len(raw)} reçus")
    return raw


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MZ_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- Général ------------------------------------------------------------------------------
    environment: Environment = Environment.DEVELOPMENT
    app_version: str = "0.1.0"
    log_level: str = "INFO"
    log_json: bool = True

    # --- Base de données : un rôle PostgreSQL par usage (docs/v2/02-architecture.md §6.1) -----
    # mz_app : API, bot, workers (soumis à la RLS). mz_system : relais de l'outbox, planification
    # (contourne la RLS, code minimal). mz_migrator : migrations Alembic uniquement.
    database_url: str = "postgresql+asyncpg://mz_app:mz_app@localhost:5432/mikrozone"
    database_system_url: str = "postgresql+asyncpg://mz_system:mz_system@localhost:5432/mikrozone"
    database_migrator_url: str = (
        "postgresql+asyncpg://mz_migrator:mz_migrator@localhost:5432/mikrozone"
    )
    database_pool_size: int = 10
    database_max_overflow: int = 10
    redis_url: str = "redis://localhost:6379/0"
    broker_url: str | None = None

    # --- Secrets (chiffrement enveloppe AES-256-GCM, DT-08) -----------------------------------
    # JSON {"identifiant de clé": "clé base64 de 32 octets"} ; plusieurs clés pour la rotation.
    secrets_keys: SecretStr = SecretStr(_DEV_SECRETS_KEYS)
    secrets_active_key: str = "dev-2026"
    hmac_key: SecretStr = SecretStr(_DEV_HMAC_KEY)

    # --- Routeurs : garde-fous (« ne pas connecter un routeur réel sans validation ») ----------
    router_gateway: Literal["fake", "api_ssl"] = "fake"
    router_network_enabled: bool = False

    # --- Telegram (bot d'administration, Aiogram 3) ---------------------------------------------
    # Le jeton ne vit que dans le gestionnaire de secrets du serveur (jamais dans le dépôt).
    telegram_bot_token: SecretStr | None = None
    telegram_bot_username: str | None = None  # sans « @ » ; lu par getMe si absent
    telegram_webhook_secret: SecretStr | None = None
    telegram_rate_limit_per_minute: int = Field(default=30, ge=1)
    public_base_url: str | None = None  # URL HTTPS de l'API (mode webhook)

    # --- Outbox ----------------------------------------------------------------------------------
    outbox_batch_size: int = Field(default=100, ge=1, le=1000)
    outbox_relay_interval_seconds: float = Field(default=2.0, gt=0)

    # --- Confirmations ---------------------------------------------------------------------------
    confirmation_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    invitation_ttl_hours: int = Field(default=72, ge=1, le=720)

    @field_validator("secrets_keys")
    @classmethod
    def _check_keys(cls, value: SecretStr) -> SecretStr:
        try:
            data = json.loads(value.get_secret_value())
        except json.JSONDecodeError as exc:
            raise ValueError("MZ_SECRETS_KEYS doit être un objet JSON") from exc
        if not isinstance(data, dict) or not data:
            raise ValueError("MZ_SECRETS_KEYS doit contenir au moins une clé")
        for key_id, encoded in data.items():
            _decode_key(str(encoded), f"MZ_SECRETS_KEYS[{key_id}]")
        return value

    @field_validator("hmac_key")
    @classmethod
    def _check_hmac(cls, value: SecretStr) -> SecretStr:
        _decode_key(value.get_secret_value(), "MZ_HMAC_KEY")
        return value

    @model_validator(mode="after")
    def _check_consistency(self) -> Settings:
        if self.secrets_active_key not in self.secret_keyring:
            raise ValueError("MZ_SECRETS_ACTIVE_KEY ne désigne aucune clé de MZ_SECRETS_KEYS")
        if self.is_deployed:
            if self.secrets_keys.get_secret_value() == _DEV_SECRETS_KEYS:
                raise ValueError("Clés de secrets de développement interdites hors développement")
            if self.hmac_key.get_secret_value() == _DEV_HMAC_KEY:
                raise ValueError("Clé HMAC de développement interdite hors développement")
            if self.router_gateway == "fake":
                raise ValueError("Le faux routeur est interdit en préproduction et production")
        return self

    @property
    def is_deployed(self) -> bool:
        return self.environment in (Environment.STAGING, Environment.PRODUCTION)

    @property
    def secret_keyring(self) -> dict[str, bytes]:
        data = json.loads(self.secrets_keys.get_secret_value())
        return {str(k): _decode_key(str(v), f"MZ_SECRETS_KEYS[{k}]") for k, v in data.items()}

    @property
    def hmac_key_bytes(self) -> bytes:
        return _decode_key(self.hmac_key.get_secret_value(), "MZ_HMAC_KEY")

    @property
    def effective_broker_url(self) -> str:
        return self.broker_url or self.redis_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
