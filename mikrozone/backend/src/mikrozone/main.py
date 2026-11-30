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
from mikrozone.api.routes import health
from mikrozone.container import Container
from mikrozone.core.logging import configure_logging, get_logger
from mikrozone.settings import Environment, Settings, get_settings

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def create_app(settings: Settings | None = None, *, container: Container | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json=settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = container is None
        app.state.container = container or Container.build(settings)
        try:
            # Refus de démarrer si le rôle de connexion contourne la RLS (R-15).
            await app.state.container.db.assert_application_role_is_restricted()
            get_logger("mikrozone").info("app_started", environment=settings.environment.value)
            yield
        finally:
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
    return app
