"""Web service - STUB for the skeleton step. Replaced by the real service in Step 3."""
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest

app = FastAPI(title="haystack web")

CACHE_HITS = Counter("haystack_cache_hits", "Photo cache hits")      # exported as haystack_cache_hits_total
CACHE_MISSES = Counter("haystack_cache_misses", "Photo cache misses")  # exported as haystack_cache_misses_total


@app.get("/healthz")
def healthz():
    return {"stub": True}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.api_route("/photos", methods=["POST"])
@app.api_route("/photos/{photo_id}", methods=["GET", "DELETE"])
def not_yet(photo_id: str = ""):
    return Response(status_code=501, content=b"not implemented yet")
