"""A Redis wrapper that never fails a request.

Every call has a short timeout. On any error the call behaves like a cache miss
(get -> None, set/delete -> False) and this cache is skipped for a couple of seconds,
so a dead Redis costs at most one timeout per few seconds instead of one per request.
The client reconnects by itself when Redis comes back.
"""
import time

import redis.asyncio as redis

import config


class SafeRedis:
    def __init__(self, name: str, url: str):
        self.name = name
        self.client = redis.Redis.from_url(
            url,
            socket_timeout=config.REDIS_TIMEOUT,
            socket_connect_timeout=config.REDIS_TIMEOUT,
            retry_on_timeout=False,
        )
        self.skip_until = 0.0

    def available(self) -> bool:
        return time.monotonic() >= self.skip_until

    def _failed(self, op: str, err: Exception) -> None:
        self.skip_until = time.monotonic() + config.REDIS_SKIP_SECONDS
        print(f"[{self.name}] {op} failed ({type(err).__name__}: {err}); skipping for "
              f"{config.REDIS_SKIP_SECONDS}s", flush=True)

    async def get(self, key: str):
        if not self.available():
            return None
        try:
            return await self.client.get(key)
        except Exception as e:
            self._failed("get", e)
            return None

    async def set(self, key: str, value, ttl: int, only_if_missing: bool = False) -> bool:
        if not self.available():
            return False
        try:
            return bool(await self.client.set(key, value, ex=ttl, nx=only_if_missing))
        except Exception as e:
            self._failed("set", e)
            return False

    async def delete(self, *keys: str) -> bool:
        if not self.available():
            return False
        try:
            await self.client.delete(*keys)
            return True
        except Exception as e:
            self._failed("delete", e)
            return False

    async def ping(self) -> bool:
        try:
            return bool(await self.client.ping())
        except Exception:
            return False
