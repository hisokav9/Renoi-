"""Aides pour les révisions Alembic (SQL propre à PostgreSQL).

Les révisions déjà appliquées appellent ces fonctions : ne jamais en changer le comportement.
Pour une variante, ajouter une nouvelle fonction.
"""

from __future__ import annotations

import re

from alembic import op

APP_ROLE = "mz_app"
SYSTEM_ROLE = "mz_system"
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


def _ident(value: str) -> str:
    if not _IDENT.fullmatch(value):
        raise ValueError(f"Identifiant SQL inattendu : {value!r}")
    return value


def enable_tenant_rls(table: str, *, column: str = "organization_id") -> None:
    """Row-Level Security forcée : sans ``app.org_id`` positionné, aucune ligne n'est visible."""
    table, column = _ident(table), _ident(column)
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {table} "
        f"USING ({column} = app_current_org()) WITH CHECK ({column} = app_current_org())"
    )


def append_only(table: str) -> None:
    """Journal en ajout seul : déclencheur + retrait des droits de modification."""
    table = _ident(table)
    op.execute(
        f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION mz_forbid_mutation()"
    )
    op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON {table} FROM {APP_ROLE}, {SYSTEM_ROLE}")


def read_only_for_app(table: str) -> None:
    """Table de plateforme : lisible par l'application, modifiable par mz_system uniquement."""
    op.execute(f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON {_ident(table)} FROM {APP_ROLE}")


def entry_point_function(definition: str, signature: str) -> None:
    """Fonction SECURITY DEFINER d'entrée « avant tenant », exécutable par l'application seule."""
    op.execute(definition)
    op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {APP_ROLE}, {SYSTEM_ROLE}")
