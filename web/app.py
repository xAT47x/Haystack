"""Haystack web service: the public API behind NGINX.

POST   /photos                       PNG body            -> 201 {"id": "..."}
GET    /photos/{id}?size=full|thumb                      -> 200 image/webp | 404
DELETE /photos/{id}                                      -> 204 | 404
GET    /healthz                                          -> 200 when reads can be served
GET    /metrics                                          -> Prometheus text

Read path: directory (dircache -> PostgreSQL) -> photo cache (cache1) -> a store replica.
"""
import asyncio
import re
import secrets
import time
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import (CONTENT_TYPE_LATEST, Counter, Histogram,
                               disable_created_metrics, generate_latest)
from starlette.concurrency import run_in_threadpool

import config
from cache import SafeRedis
from directory import Directory
from images import make_sizes
from repair import repair_loop
from stores import StoreClient

disable_created_metrics()

ID_RE = re.compile(r"^[0-9a-f]{16}$")
SIZES = ("full", "thumb")

CACHE_HITS = Counter("haystack_cache_hits", "Photo cache hits")         # -> haystack_cache_hits_total
CACHE_MISSES = Counter("haystack_cache_misses", "Photo cache misses")   # -> haystack_cache_misses_total
READ_LATENCY = Histogram("haystack_read_latency_seconds", "Time to serve GET /photos/{id}",
                         ["size"],
                         buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5))
UPLOADS = Counter("haystack_uploads", "Photos uploaded")
DELETES = Counter("haystack_deletes", "Photos deleted")

photo_cache = SafeRedis("cache1", config.PHOTO_CACHE_URL)
dircache = SafeRedis("dircache", config.DIR_CACHE_URL)
directory = Directory(dircache)
stores = StoreClient(config.STORES)


@asynccontextmanager
async def lifespan(app):
    await directory.connect()
    task = asyncio.create_task(repair_loop(directory, stores))
    yield
    task.cancel()


app = FastAPI(title="haystack web", lifespan=lifespan)


def error(status: int, msg: str) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=status)


# ------------------------------------------------------------------ upload
@app.post("/photos")
async def upload(request: Request):
    body = await request.body()
    if not body:
        return error(400, "empty body")
    try:
        full, thumb, width, height = await run_in_threadpool(make_sizes, body)
    except ValueError as e:
        return error(400, str(e))

    photo_id = secrets.token_hex(8)                     # 64-bit random id, 16 hex chars

    # Write to every store not marked down (all of them if all are marked down).
    targets = stores.up_stores() or stores.names
    results = await asyncio.gather(*(stores.put_both(n, photo_id, full, thumb) for n in targets))
    replicas = [n for n, ok in zip(targets, results) if ok]
    if not replicas:
        return error(503, "no store accepted the write")
    missing = [n for n in stores.names if n not in replicas]

    try:
        await directory.insert(photo_id, replicas, missing, width, height, len(full), len(thumb))
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as e:
        return error(503, f"directory unavailable: {e}")

    UPLOADS.inc()
    return JSONResponse({"id": photo_id}, status_code=201)


# ------------------------------------------------------------------ read
@app.get("/photos/{photo_id}")
async def read(photo_id: str, size: str = "full"):
    if size not in SIZES:
        return error(400, "size must be full or thumb")
    t0 = time.perf_counter()
    try:
        return await _read(photo_id, size)
    finally:
        READ_LATENCY.labels(size).observe(time.perf_counter() - t0)


async def _read(photo_id: str, size: str) -> Response:
    if not ID_RE.match(photo_id):
        return Response(status_code=404)

    # 1. Directory first: a deleted photo is 404 even if a cache still holds its bytes.
    try:
        meta = await directory.lookup(photo_id)
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError, AttributeError) as e:
        return error(503, f"directory unavailable: {type(e).__name__}")
    if meta is None or meta["s"] != "live":
        return Response(status_code=404)
    content_type = meta["ct"] or "image/webp"

    # 2. Photo cache.
    key = f"p:{photo_id}:{size}"
    data = await photo_cache.get(key)
    if data is not None:
        CACHE_HITS.inc()
        return Response(content=data, media_type=content_type, headers={"X-Cache": "HIT"})
    CACHE_MISSES.inc()

    # 3. A store replica: healthy ones first, the next one on any failure.
    for name in stores.read_order(meta["r"]):
        outcome, data = await stores.get(name, photo_id, size)
        if outcome == "ok":
            await photo_cache.set(key, data, config.PHOTO_CACHE_TTL)
            return Response(content=data, media_type=content_type,
                            headers={"X-Cache": "MISS", "X-Served-By": name})
    return error(503, "no replica could serve the photo")


# ------------------------------------------------------------------ delete
@app.delete("/photos/{photo_id}")
async def delete(photo_id: str):
    if not ID_RE.match(photo_id):
        return Response(status_code=404)
    try:
        existed = await directory.mark_deleted(photo_id)   # also writes the dircache marker
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as e:
        return error(503, f"directory unavailable: {e}")
    if not existed:
        return Response(status_code=404)

    await photo_cache.delete(f"p:{photo_id}:full", f"p:{photo_id}:thumb")

    # Tell every store (not only the listed replicas: a pending copy may have landed).
    results = await asyncio.gather(*(stores.delete(n, photo_id) for n in stores.names))
    failed = [n for n, ok in zip(stores.names, results) if not ok]
    if failed:
        await directory.add_pending_deletes(photo_id, failed)

    DELETES.inc()
    return Response(status_code=204)


# ------------------------------------------------------------------ health + metrics
_health = {"at": 0.0, "body": None, "code": 503}


@app.get("/healthz")
async def healthz():
    # Cached for 1 s so frequent probes stay cheap.
    if time.monotonic() - _health["at"] > 1.0:
        db_ok, *store_ok = await asyncio.gather(directory.ping(),
                                                *(stores.healthy(n) for n in stores.names))
        up = [n for n, ok in zip(stores.names, store_ok) if ok]
        _health.update(at=time.monotonic(),
                       code=200 if db_ok and up else 503,
                       body={"directory": "ok" if db_ok else "down", "stores_up": up,
                             "photo_cache": "skipping" if not photo_cache.available() else "ok"})
    return JSONResponse(_health["body"], status_code=_health["code"])


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
