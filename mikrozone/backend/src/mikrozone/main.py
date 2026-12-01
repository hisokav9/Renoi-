"""Fabrique de l'application ASGI.

Lancement : ``uvicorn mikrozone.main:create_app --factory --proxy-headers``.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request, Response

from mikrozone.api.problems import install_error_handlers
from mikrozone.api.routes import health, telegram
from mikrozone.bot.factory import TelegramRuntime, build_runtime
from mikrozone.container import Container
from mikrozone.core.logging import configure_logging, get_logger
from mikrozone.settings import Environment, Settings, get_settings

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def create_app(
    settings: Settings | None = None,
    *,
    container: Container | None = None,
    telegram_runtime: TelegramRuntime | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json=settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = container is None
        app.state.container = container or Container.build(settings)
        try:
            # Refus de démarrer si le rôle de connexion contourne la RLS (R-15).
            await app.state.container.db.assert_application_role_is_restricted()
            app.state.telegram = telegram_runtime or await _telegram(app.state.container)
            get_logger("mikrozone").info(
                "app_started",
                environment=settings.environment.value,
                telegram_webhook=app.state.telegram is not None,
            )
            yield
        finally:
            runtime = getattr(app.state, "telegram", None)
            if runtime is not None and telegram_runtime is None:
                await runtime.bot.session.close()
            if owned:
                await app.state.container.aclose()

    docs = settings.environment != Environment.PRODUCTION
    app = FastAPI(
        title="MikroZone AI — API",
        version=settings.app_version,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )
    install_error_handlers(app)

    @app.middleware("http")
    async def request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if _REQUEST_ID.fullmatch(incoming) else secrets.token_hex(8)
        request.state.request_id = rid
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=rid)
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        return response

    app.include_router(health.router)
    app.include_router(telegram.router)
    return app


async def _telegram(container: Container) -> TelegramRuntime | None:
    """Webhook actif seulement si le jeton du bot ET le secret du webhook sont configurés."""
    settings = container.settings
    if settings.telegram_bot_token is None:
        return None
    if settings.telegram_webhook_secret is None:
        get_logger("mikrozone").warning("telegram_webhook_disabled", reason="secret absent")
        return None
    return await build_runtime(db=container.db, redis=container.redis, settings=settings)
