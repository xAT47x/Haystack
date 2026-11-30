"""Client for the photo stores, with "down marks" for fast failover.

A store that fails a request (refused, timed out, name not resolving, 5xx) is marked
down for STORE_DOWN_SECONDS. Reads try healthy replicas first (shuffled, to spread load)
and only then the ones marked down. Store names are resolved on every new connection,
so a store whose IP changed after a network reconnect is found again.
"""
import asyncio
import random
import time

import httpx
from prometheus_client import Counter

import config

STORE_REQUESTS = Counter("haystack_store_requests", "Requests from web to each store",
                         ["store", "op", "outcome"])


class StoreClient:
    def __init__(self, stores: dict[str, str]):
        self.urls = stores
        self.down_until = {name: 0.0 for name in stores}
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=config.STORE_CONNECT_TIMEOUT,
                                  read=config.STORE_READ_TIMEOUT,
                                  write=config.STORE_WRITE_TIMEOUT,
                                  pool=1.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            trust_env=False,                    # never route store traffic through a proxy
        )

    @property
    def names(self) -> list[str]:
        return list(self.urls)

    # ---------------------------------------------------------- down marks
    def is_up(self, name: str) -> bool:
        return time.monotonic() >= self.down_until.get(name, 0.0)

    def mark_down(self, name: str, why: str) -> None:
        if self.is_up(name):
            print(f"[stores] {name} marked down for {config.STORE_DOWN_SECONDS}s: {why}", flush=True)
        self.down_until[name] = time.monotonic() + config.STORE_DOWN_SECONDS

    def mark_up(self, name: str) -> None:
        self.down_until[name] = 0.0

    def read_order(self, replicas: list[str]) -> list[str]:
        known = [r for r in replicas if r in self.urls]
        up = [r for r in known if self.is_up(r)]
        down = [r for r in known if not self.is_up(r)]
        random.shuffle(up)
        return up + down                         # down ones are a last resort

    def up_stores(self) -> list[str]:
        return [n for n in self.urls if self.is_up(n)]

    # ---------------------------------------------------------- operations
    async def put(self, name: str, photo_id: str, size: str, data: bytes) -> bool:
        url = f"{self.urls[name]}/needles/{photo_id}/{size}"
        timeout = httpx.Timeout(config.STORE_WRITE_TIMEOUT, connect=config.STORE_CONNECT_TIMEOUT)
        try:
            try:
                r = await self.http.put(url, content=data, timeout=timeout)
            except (httpx.ConnectError, httpx.ReadError, httpx.WriteError,
                    httpx.RemoteProtocolError):
                # A kept-alive connection to a store that was restarted or recreated (new IP)
                # is dead; httpx drops it, so one immediate retry opens a fresh connection.
                # Writes are safe to retry: the newer needle simply wins.
                r = await self.http.put(url, content=data, timeout=timeout)
        except httpx.HTTPError as e:
            STORE_REQUESTS.labels(name, "put", "error").inc()
            self.mark_down(name, f"put: {type(e).__name__}")
            return False
        if r.status_code == 201:
            STORE_REQUESTS.labels(name, "put", "ok").inc()
            return True
        STORE_REQUESTS.labels(name, "put", "error").inc()
        if r.status_code >= 500:
            self.mark_down(name, f"put: HTTP {r.status_code}")
        return False

    async def put_both(self, name: str, photo_id: str, full: bytes, thumb: bytes) -> bool:
        ok_full, ok_thumb = await asyncio.gather(self.put(name, photo_id, "full", full),
                                                 self.put(name, photo_id, "thumb", thumb))
        return ok_full and ok_thumb

    async def get(self, name: str, photo_id: str, size: str):
        """Return ("ok", bytes), ("not_found", None) or ("error", None)."""
        try:
            r = await self.http.get(f"{self.urls[name]}/needles/{photo_id}/{size}")
        except httpx.HTTPError as e:
            STORE_REQUESTS.labels(name, "get", "error").inc()
            self.mark_down(name, f"get: {type(e).__name__}")
            return "error", None
        if r.status_code == 200:
            STORE_REQUESTS.labels(name, "get", "ok").inc()
            return "ok", r.content
        if r.status_code == 404:
            STORE_REQUESTS.labels(name, "get", "not_found").inc()
            return "not_found", None
        STORE_REQUESTS.labels(name, "get", "error").inc()
        self.mark_down(name, f"get: HTTP {r.status_code}")   # e.g. 503 while rebuilding
        return "error", None

    async def delete(self, name: str, photo_id: str) -> bool:
        try:
            r = await self.http.delete(f"{self.urls[name]}/needles/{photo_id}")
        except httpx.HTTPError as e:
            STORE_REQUESTS.labels(name, "delete", "error").inc()
            self.mark_down(name, f"delete: {type(e).__name__}")
            return False
        ok = r.status_code in (200, 204)
        STORE_REQUESTS.labels(name, "delete", "ok" if ok else "error").inc()
        if not ok and r.status_code >= 500:
            self.mark_down(name, f"delete: HTTP {r.status_code}")
        return ok

    async def healthy(self, name: str) -> bool:
        """Probe /healthz. Clears or sets the down mark, so recovery is noticed quickly."""
        try:
            r = await self.http.get(f"{self.urls[name]}/healthz", timeout=0.5)
            ok = r.status_code == 200
        except httpx.HTTPError:
            ok = False
        if ok:
            self.mark_up(name)
        else:
            self.mark_down(name, "healthz failed")
        return ok
