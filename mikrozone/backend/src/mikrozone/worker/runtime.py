"""Boucle asyncio et dépendances propres à chaque processus worker (une par fork Celery)."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from mikrozone.container import Container
from mikrozone.settings import get_settings

_runner: asyncio.Runner | None = None
_container: Container | None = None


def container() -> Container:
    global _container  # noqa: PLW0603 - un conteneur par processus
    if _container is None:
        _container = Container.build(get_settings(), worker=True)
    return _container


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    global _runner  # noqa: PLW0603 - une boucle persistante par processus
    if _runner is None:
        _runner = asyncio.Runner()
    return _runner.run(coro)
