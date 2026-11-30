"""Haystack photo store: HTTP layer over volume.Store.

PUT    /needles/{id}/{size}   body = image bytes      -> 201 {"volume","offset","length"}
GET    /needles/{id}/{size}                           -> 200 bytes | 404
DELETE /needles/{id}          marks both sizes deleted -> 204 (idempotent)
GET    /healthz                                       -> 200 when index rebuilt, else 503
GET    /metrics                                       -> Prometheus text
POST   /admin/compact?threshold=0.3                   -> 200 {"reclaimed_bytes", ...}
GET    /admin/stats                                   -> 200 {...}
"""
import os
import re
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, REGISTRY
from starlette.concurrency import run_in_threadpool

import needle as nd
from volume import Store

STORE_ID = os.environ.get("STORE_ID", "store")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
VOLUME_MAX_BYTES = int(os.environ.get("VOLUME_MAX_BYTES", str(256 * 1024 * 1024)))
ID_RE = re.compile(r"^[0-9a-f]{16}$")

store = Store(DATA_DIR, VOLUME_MAX_BYTES)


@asynccontextmanager
async def lifespan(app):
    # Rebuild in the background so /healthz can answer 503 while it runs.
    threading.Thread(target=store.load, daemon=True).start()
    yield


app = FastAPI(title=f"haystack store {STORE_ID}", lifespan=lifespan)


class StoreCollector:
    """Exports the store's own counters, so metrics always match the engine."""
    def collect(self):
        labels = ["store"]
        for name, doc, value in [
            ("haystack_store_reads", "GET /needles requests served", store.reads),
            ("haystack_store_disk_reads", "pread calls on volume files", store.disk_reads),
            ("haystack_store_disk_writes", "appends and flag rewrites", store.disk_writes),
        ]:
            c = CounterMetricFamily(name, doc, labels=labels)
            c.add_metric([STORE_ID], value)
            yield c
        s = store.stats() if store.ready else {}
        for name, doc, key in [
            ("haystack_store_needles", "live needles", "needles"),
            ("haystack_store_deleted_bytes", "bytes waiting for compaction", "deleted_bytes"),
            ("haystack_store_rebuild_seconds", "duration of the last index rebuild", "rebuild_seconds"),
        ]:
            g = GaugeMetricFamily(name, doc, labels=labels)
            g.add_metric([STORE_ID], s.get(key, 0))
            yield g


REGISTRY.register(StoreCollector())


def not_ready():
    return JSONResponse({"error": "rebuilding index"}, status_code=503)


def parse(photo_id: str, size: str | None = None):
    """Return (key, alt) or None if the id/size is malformed."""
    if not ID_RE.match(photo_id):
        return None
    if size is None:
        return int(photo_id, 16), None
    if size not in nd.SIZES:
        return None
    return int(photo_id, 16), nd.SIZES[size]


@app.put("/needles/{photo_id}/{size}")
async def put_needle(photo_id: str, size: str, request: Request):
    if not store.ready:
        return not_ready()
    parsed = parse(photo_id, size)
    if parsed is None:
        return JSONResponse({"error": "bad id or size"}, status_code=400)
    data = await request.body()
    try:
        entry = await run_in_threadpool(store.put, parsed[0], parsed[1], data)
    except OSError as e:
        return JSONResponse({"error": str(e)}, status_code=507)
    return JSONResponse({"volume": entry.volume, "offset": entry.offset,
                         "length": entry.length}, status_code=201)


@app.get("/needles/{photo_id}/{size}")
async def get_needle(photo_id: str, size: str):
    if not store.ready:
        return not_ready()
    parsed = parse(photo_id, size)
    if parsed is None:
        return Response(status_code=404)
    data = await run_in_threadpool(store.get, parsed[0], parsed[1])
    if data is None:
        return Response(status_code=404)
    return Response(content=data, media_type="application/octet-stream",
                    headers={"X-Disk-Reads": "1"})


@app.delete("/needles/{photo_id}")
async def delete_needle(photo_id: str):
    if not store.ready:
        return not_ready()
    parsed = parse(photo_id)
    if parsed is not None:
        await run_in_threadpool(store.delete, parsed[0])
    return Response(status_code=204)


@app.get("/healthz")
def healthz():
    if not store.ready:
        return not_ready()
    s = store.stats()
    return {"store_id": STORE_ID, "needles": s["needles"], "volumes": s["volumes"]}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/admin/compact")
async def compact(threshold: float = 0.3):
    if not store.ready:
        return not_ready()
    return await run_in_threadpool(store.compact, threshold)


@app.get("/admin/stats")
def stats():
    if not store.ready:
        return not_ready()
    return {"store_id": STORE_ID, **store.stats()}
