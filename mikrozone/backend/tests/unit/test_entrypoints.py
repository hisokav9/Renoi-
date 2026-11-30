"""Chaque point d'entrée (API, worker, CLI) doit charger toutes les tables qu'il référence.

Régression : le worker n'importait pas le modèle des organisations ; le relais de l'outbox
échouait (NoReferencedTableError) alors que les tests, qui importent tout, passaient.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

CHECK = """
import importlib, sys
importlib.import_module(sys.argv[1])
from mikrozone.infra.db import Base
for table in Base.metadata.tables.values():
    for fk in table.foreign_keys:
        fk.column  # lève NoReferencedTableError si la table cible n'est pas chargée
print(len(Base.metadata.tables))
"""


@pytest.mark.parametrize("module", ["mikrozone.main", "mikrozone.worker.main", "mikrozone.cli"])
def test_entrypoint_loads_every_referenced_table(module: str) -> None:
    result = subprocess.run(  # noqa: S603 - interpréteur courant, code fixe
        [sys.executable, "-c", CHECK, module], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr[-2000:]
    from mikrozone.models import Base  # noqa: PLC0415 - comparaison avec toutes les tables

    assert int(result.stdout.strip().splitlines()[-1]) == len(Base.metadata.tables)
