"""Règles sur les métadonnées : PostgreSQL tronque en silence les noms de plus de 63 octets,
ce qui désynchroniserait modèles et migrations."""

from __future__ import annotations

from mikrozone.models import Base


def test_every_constraint_and_index_name_fits_postgresql_limit() -> None:
    too_long = []
    for table in Base.metadata.tables.values():
        names = [c.name for c in table.constraints] + [i.name for i in table.indexes]
        too_long += [str(n) for n in names if n is not None and len(str(n).encode()) > 63]
    assert too_long == []


def test_every_tenant_table_is_tied_to_an_organization() -> None:
    platform = {"platform_staff"}
    missing = [
        name
        for name, table in Base.metadata.tables.items()
        if name not in platform and name != "organizations" and "organization_id" not in table.c
    ]
    assert missing == []
