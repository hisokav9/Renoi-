"""Table de routes : les gestionnaires sont déclarés une fois, et chaque dispatcher (webhook,
polling, tests) reçoit des routeurs neufs — Aiogram n'autorise qu'un parent par routeur."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aiogram import Router

from mikrozone.bot.middlewares import RequireActor

HandlerFn = Callable[..., Any]


class Routes:
    def __init__(self, name: str, *, require_actor: bool = False) -> None:
        self.name = name
        self.require_actor = require_actor
        self._entries: list[tuple[str, HandlerFn, tuple[Any, ...]]] = []

    def _on(self, observer: str, filters: tuple[Any, ...]) -> Callable[[HandlerFn], HandlerFn]:
        def register(handler: HandlerFn) -> HandlerFn:
            self._entries.append((observer, handler, filters))
            return handler

        return register

    def message(self, *filters: Any) -> Callable[[HandlerFn], HandlerFn]:
        return self._on("message", filters)

    def callback_query(self, *filters: Any) -> Callable[[HandlerFn], HandlerFn]:
        return self._on("callback_query", filters)

    def build(self) -> Router:
        router = Router(name=self.name)
        if self.require_actor:
            router.message.middleware(RequireActor())
            router.callback_query.middleware(RequireActor())
        for observer, handler, filters in self._entries:
            getattr(router, observer).register(handler, *filters)
        return router
