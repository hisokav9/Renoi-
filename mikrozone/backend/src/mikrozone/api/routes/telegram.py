"""Webhook Telegram : jeton secret obligatoire, corps limité, réponse 200 même en cas d'erreur
de traitement (sinon Telegram renverrait la mise à jour en boucle)."""

from __future__ import annotations

import hmac

from aiogram.types import Update
from fastapi import APIRouter, Header, Request, Response
from pydantic import ValidationError

from mikrozone.core.logging import get_logger

router = APIRouter(include_in_schema=False)
log = get_logger(__name__)
MAX_BODY_BYTES = 1_000_000


@router.post("/telegram/webhook")
async def webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> Response:
    runtime = getattr(request.app.state, "telegram", None)
    if runtime is None:
        return Response(status_code=404)
    expected = runtime.secret_token
    received = x_telegram_bot_api_secret_token or ""
    if expected is None or not hmac.compare_digest(received, expected):
        return Response(status_code=401)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return Response(status_code=413)
    try:
        update = Update.model_validate_json(body)
    except ValidationError:
        return Response(status_code=400)
    try:
        await runtime.dispatcher.feed_webhook_update(runtime.bot, update)
    except Exception:
        log.exception("telegram_update_failed", update_id=update.update_id)
    return Response(status_code=200)
