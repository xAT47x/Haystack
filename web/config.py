"""All settings come from environment variables (see docker-compose.yml)."""
import os


def _stores(spec: str) -> dict[str, str]:
    # "store1=http://store1:8100,store2=http://store2:8100" -> {"store1": "http://store1:8100", ...}
    out = {}
    for part in spec.split(","):
        part = part.strip()
        if part:
            name, url = part.split("=", 1)
            out[name.strip()] = url.strip().rstrip("/")
    return out


STORES = _stores(os.environ.get("STORES", "store1=http://store1:8100,store2=http://store2:8100"))
PG_DSN = os.environ.get("PG_DSN", "postgresql://haystack:haystack@directory:5432/haystack")
PHOTO_CACHE_URL = os.environ.get("PHOTO_CACHE_URL", "redis://cache1:6379/0")
DIR_CACHE_URL = os.environ.get("DIR_CACHE_URL", "redis://dircache:6379/0")

STORE_CONNECT_TIMEOUT = float(os.environ.get("STORE_CONNECT_TIMEOUT", "0.3"))
STORE_READ_TIMEOUT = float(os.environ.get("STORE_READ_TIMEOUT", "1.0"))
STORE_WRITE_TIMEOUT = float(os.environ.get("STORE_WRITE_TIMEOUT", "5.0"))
STORE_DOWN_SECONDS = float(os.environ.get("STORE_DOWN_SECONDS", "3"))
REDIS_TIMEOUT = float(os.environ.get("REDIS_TIMEOUT", "0.2"))
REDIS_SKIP_SECONDS = float(os.environ.get("REDIS_SKIP_SECONDS", "2"))

PHOTO_CACHE_TTL = int(os.environ.get("PHOTO_CACHE_TTL", "3600"))   # 1 hour
DIR_CACHE_TTL = int(os.environ.get("DIR_CACHE_TTL", "300"))         # 5 minutes
REPAIR_INTERVAL = float(os.environ.get("REPAIR_INTERVAL", "5"))

FULL_MAX_SIDE = int(os.environ.get("FULL_MAX_SIDE", "1024"))
THUMB_MAX_SIDE = int(os.environ.get("THUMB_MAX_SIDE", "150"))
