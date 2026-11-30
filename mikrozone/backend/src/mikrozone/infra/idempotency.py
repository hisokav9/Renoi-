"""Idempotence des requêtes d'API (en-tête ``Idempotency-Key``).

Le modèle est en place dès le lot 0 (table créée par la migration socle) ; le middleware qui
l'utilise arrive avec les premières routes de création (lot 1).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from mikrozone.infra.db import Base, JsonDict


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id"), primary_key=True
    )
    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_sha256: Mapped[bytes]
    status_code: Mapped[int | None]
    response: Mapped[JsonDict | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    expires_at: Mapped[datetime]
