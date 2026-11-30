"""The directory: PostgreSQL (source of truth) with a Redis cache (dircache) in front.

dircache key  d:{id}  ->  JSON {"s": "live"|"deleted", "r": [replicas], "ct": content_type}
"""
import asyncio
import json

import asyncpg
from prometheus_client import Counter

import config
from cache import SafeRedis

DIRCACHE_HITS = Counter("haystack_dircache_hits", "Directory cache hits")
DIRCACHE_MISSES = Counter("haystack_dircache_misses", "Directory cache misses")


class Directory:
    def __init__(self, dircache: SafeRedis):
        self.pool: asyncpg.Pool | None = None
        self.cache = dircache

    async def connect(self, attempts: int = 60) -> None:
        for i in range(attempts):
            try:
                self.pool = await asyncpg.create_pool(config.PG_DSN, min_size=2, max_size=10,
                                                      command_timeout=3)
                return
            except Exception as e:
                print(f"[directory] connect attempt {i + 1} failed: {e}", flush=True)
                await asyncio.sleep(1)
        raise RuntimeError("could not connect to PostgreSQL")

    async def ping(self) -> bool:
        try:
            async with self.pool.acquire(timeout=1) as con:
                return await con.fetchval("SELECT 1", timeout=1) == 1
        except Exception:
            return False

    # ---------------------------------------------------------- reads
    async def lookup(self, photo_id: str):
        """Return {"s", "r", "ct"} or None if unknown. Raises if PostgreSQL is unreachable."""
        key = f"d:{photo_id}"
        cached = await self.cache.get(key)
        if cached is not None:
            DIRCACHE_HITS.inc()
            return json.loads(cached)
        DIRCACHE_MISSES.inc()
        row = await self.pool.fetchrow(
            "SELECT status, replicas, content_type FROM photos WHERE id = $1", photo_id)
        if row is None:
            return None
        meta = {"s": row["status"], "r": list(row["replicas"]), "ct": row["content_type"]}
        # only_if_missing: never overwrite a "deleted" marker a concurrent delete just wrote
        await self.cache.set(key, json.dumps(meta), config.DIR_CACHE_TTL, only_if_missing=True)
        return meta

    # ---------------------------------------------------------- writes
    async def insert(self, photo_id: str, replicas: list[str], missing: list[str],
                     width: int, height: int, full_bytes: int, thumb_bytes: int) -> None:
        async with self.pool.acquire() as con:
            async with con.transaction():
                await con.execute(
                    "INSERT INTO photos (id, replicas, width, height, full_bytes, thumb_bytes) "
                    "VALUES ($1, $2, $3, $4, $5, $6)",
                    photo_id, replicas, width, height, full_bytes, thumb_bytes)
                for store in missing:
                    await con.execute(
                        "INSERT INTO pending_copies (photo_id, store) VALUES ($1, $2) "
                        "ON CONFLICT DO NOTHING", photo_id, store)

    async def mark_deleted(self, photo_id: str):
        """Mark a photo deleted. Returns True if it existed (deleted now or before), else False."""
        async with self.pool.acquire() as con:
            async with con.transaction():
                row = await con.fetchrow(
                    "UPDATE photos SET status = 'deleted', deleted_at = COALESCE(deleted_at, now()) "
                    "WHERE id = $1 RETURNING id", photo_id)
                if row is None:
                    return False
                await con.execute("DELETE FROM pending_copies WHERE photo_id = $1", photo_id)
        # Overwrite whatever dircache holds with a "deleted" marker.
        await self.cache.set(f"d:{photo_id}", json.dumps({"s": "deleted", "r": [], "ct": ""}),
                             config.DIR_CACHE_TTL)
        return True

    async def add_pending_deletes(self, photo_id: str, stores: list[str]) -> None:
        for store in stores:
            await self.pool.execute(
                "INSERT INTO pending_deletes (photo_id, store) VALUES ($1, $2) "
                "ON CONFLICT DO NOTHING", photo_id, store)

    # ---------------------------------------------------------- repair queues
    async def pending_counts(self) -> tuple[int, int]:
        row = await self.pool.fetchrow(
            "SELECT (SELECT count(*) FROM pending_copies) AS copies, "
            "(SELECT count(*) FROM pending_deletes) AS deletes")
        return row["copies"], row["deletes"]

    async def pending_deletes(self, limit: int = 200):
        return await self.pool.fetch(
            "SELECT photo_id, store FROM pending_deletes LIMIT $1", limit)

    async def done_delete(self, photo_id: str, store: str) -> None:
        await self.pool.execute(
            "DELETE FROM pending_deletes WHERE photo_id = $1 AND store = $2", photo_id, store)

    async def pending_copies(self, limit: int = 100):
        return await self.pool.fetch(
            "SELECT c.photo_id, c.store, p.status, p.replicas "
            "FROM pending_copies c JOIN photos p ON p.id = c.photo_id LIMIT $1", limit)

    async def drop_copy(self, photo_id: str, store: str) -> None:
        await self.pool.execute(
            "DELETE FROM pending_copies WHERE photo_id = $1 AND store = $2", photo_id, store)

    async def done_copy(self, photo_id: str, store: str) -> None:
        async with self.pool.acquire() as con:
            async with con.transaction():
                await con.execute(
                    "UPDATE photos SET replicas = array_append(replicas, $2) "
                    "WHERE id = $1 AND NOT ($2 = ANY(replicas))", photo_id, store)
                await con.execute(
                    "DELETE FROM pending_copies WHERE photo_id = $1 AND store = $2", photo_id, store)
        await self.cache.delete(f"d:{photo_id}")      # next read picks up the new replica list
