"""Profils RouterOS, forfaits et comptes Hotspot (tables possédées par ce module).

Le **forfait** (prix, durée, volume) est une notion commerciale ; le **profil** est l'objet
technique RouterOS qu'il applique (débit, appareils simultanés). Les comptes Hotspot sont le
reflet en base de ce qui existe sur le routeur.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, Timestamps, UUIDPrimaryKey


def _fk(columns: list[str], table: str, *, name: str | None = None) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["organization_id", *columns], [f"{table}.organization_id", f"{table}.id"], name=name
    )


_OWNERSHIP = "ownership IN ('mikrozone', 'mikhmon', 'external')"
_SYNC = "sync_status IN ('pending', 'synced', 'drifted', 'error', 'missing_on_router')"


class HotspotUserProfile(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "hotspot_user_profiles"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("router_id", "ros_name"),
        _fk(["router_id"], "routers"),
        CheckConstraint(_OWNERSHIP, name="ownership"),
        CheckConstraint(_SYNC, name="sync_status"),
    )

    organization_id: Mapped[uuid.UUID]
    router_id: Mapped[uuid.UUID]
    ros_name: Mapped[str]
    ros_id: Mapped[str | None]
    rate_limit: Mapped[str | None]
    shared_users: Mapped[int] = mapped_column(SmallInteger, default=1, server_default=text("1"))
    session_timeout_s: Mapped[int | None]
    idle_timeout_s: Mapped[int | None]
    keepalive_timeout_s: Mapped[int | None]
    address_pool: Mapped[str | None]
    on_login_script_version: Mapped[str | None]
    ownership: Mapped[str] = mapped_column(default="mikrozone", server_default="mikrozone")
    sync_status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    synced_at: Mapped[datetime | None]


class Offer(UUIDPrimaryKey, Timestamps, Base):
    """Forfait vendu dans une zone : prix public, durée et/ou volume."""

    __tablename__ = "offers"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("hotspot_id", "code"),
        _fk(["hotspot_id"], "hotspots"),
        _fk(["user_profile_id"], "hotspot_user_profiles", name="fk_offers_user_profile"),
        CheckConstraint("price_minor >= 0", name="price"),
        CheckConstraint("validity_s > 0", name="validity"),
        CheckConstraint("uptime_limit_s > 0", name="uptime_limit"),
        CheckConstraint("data_limit_bytes > 0", name="data_limit"),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
        CheckConstraint(
            "validity_s IS NOT NULL OR uptime_limit_s IS NOT NULL OR data_limit_bytes IS NOT NULL",
            name="has_limit",
        ),
    )

    organization_id: Mapped[uuid.UUID]
    hotspot_id: Mapped[uuid.UUID]
    user_profile_id: Mapped[uuid.UUID]
    code: Mapped[str]
    name: Mapped[str]
    price_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3), default="XOF", server_default="XOF")
    validity_s: Mapped[int | None]
    uptime_limit_s: Mapped[int | None]
    data_limit_bytes: Mapped[int | None] = mapped_column(BigInteger)
    visible_on_portal: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    sellable_online: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    status: Mapped[str] = mapped_column(default="active", server_default="active")
    sort_order: Mapped[int] = mapped_column(SmallInteger, default=0, server_default=text("0"))


class HotspotUser(UUIDPrimaryKey, Timestamps, Base):
    """Compte Hotspot connu de MikroZone. Pour un ticket, le nom n'est jamais stocké en clair
    (empreinte seulement) : le code est dans ``vouchers``, chiffré."""

    __tablename__ = "hotspot_users"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("router_id", "username_hmac"),
        UniqueConstraint("voucher_id"),
        _fk(["router_id"], "routers"),
        _fk(["hotspot_id"], "hotspots"),
        _fk(["voucher_id"], "vouchers"),
        _fk(["user_profile_id"], "hotspot_user_profiles", name="fk_hotspot_users_user_profile"),
        CheckConstraint(_OWNERSHIP, name="ownership"),
        CheckConstraint(_SYNC, name="sync_status"),
        CheckConstraint("voucher_id IS NULL OR username IS NULL", name="voucher_username"),
        Index(
            "ix_hotspot_users_expiry",
            "router_id",
            "expires_at",
            postgresql_where=text("expires_at IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID]
    router_id: Mapped[uuid.UUID]
    hotspot_id: Mapped[uuid.UUID | None]
    username_hmac: Mapped[bytes]
    username: Mapped[str | None]
    voucher_id: Mapped[uuid.UUID | None]
    user_profile_id: Mapped[uuid.UUID | None]
    ros_id: Mapped[str | None]
    ownership: Mapped[str] = mapped_column(default="mikrozone", server_default="mikrozone")
    disabled: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    limit_uptime_s: Mapped[int | None]
    limit_bytes_total: Mapped[int | None] = mapped_column(BigInteger)
    uptime_used_s: Mapped[int | None] = mapped_column(BigInteger)
    bytes_in: Mapped[int | None] = mapped_column(BigInteger)
    bytes_out: Mapped[int | None] = mapped_column(BigInteger)
    first_login_at: Mapped[datetime | None]
    expires_at: Mapped[datetime | None]
    sync_status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    synced_at: Mapped[datetime | None]
