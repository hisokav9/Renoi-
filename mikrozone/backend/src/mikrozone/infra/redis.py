"""Client Redis : files Celery, limites de débit, déduplication.

Aucune donnée qu'on ne puisse perdre n'y est conservée.
"""

from __future__ import annotations

from redis.asyncio import Redis


def create_redis(url: str) -> Redis:
    return Redis.from_url(url, decode_responses=True)
