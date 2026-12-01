"""Session HTTP d'Aiogram basée sur httpx.

La session aiohttp par défaut ignore les variables de proxy et le magasin de certificats du
système ; httpx les respecte (``HTTPS_PROXY``, ``SSL_CERT_FILE``). Le jeton du bot fait partie
de l'URL de chaque appel : il n'apparaît jamais dans les erreurs levées ici (et les journaux
httpx restent au niveau WARNING, voir core/logging.py).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any, cast

import httpx
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType
from aiogram.types import InputFile


class HttpxSession(BaseSession):
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._transport = transport  # injecté par les tests
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout, trust_env=True, transport=self._transport
            )
        return self._client

    async def make_request(
        self, bot: Bot, method: TelegramMethod[TelegramType], timeout: int | None = None
    ) -> TelegramType:
        url = self.api.api_url(token=bot.token, method=method.__api_method__)
        data: dict[str, str] = {}
        input_files: dict[str, InputFile] = {}
        for key, value in method.model_dump(warnings=False).items():
            prepared = self.prepare_value(value, bot=bot, files=input_files)
            if prepared:
                data[key] = prepared
        files: dict[str, tuple[str, bytes]] = {}
        for key, input_file in input_files.items():
            chunks = [chunk async for chunk in input_file.read(bot)]
            files[key] = (input_file.filename or key, b"".join(chunks))
        try:
            response = await self._http().post(
                url,
                data=data,
                files=files or None,
                timeout=self.timeout if timeout is None else timeout,
            )
        except httpx.HTTPError as exc:
            # Pas de message d'origine : il contiendrait l'URL, donc le jeton.
            raise TelegramNetworkError(method=method, message=type(exc).__name__) from None
        checked = self.check_response(
            bot=bot, method=method, status_code=response.status_code, content=response.text
        )
        return cast(TelegramType, checked.result)

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        async with self._http().stream("GET", url, headers=headers, timeout=timeout) as response:
            if raise_for_status:
                response.raise_for_status()
            async for chunk in response.aiter_bytes(chunk_size):
                yield chunk

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
