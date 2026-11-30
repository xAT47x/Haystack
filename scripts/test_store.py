"""Local test of the store service: run it, exercise it, restart it, check state survives."""
import os
import shutil
import signal
import subprocess
import sys
import time

import httpx
os.environ["NO_PROXY"] = "*"

STORE_DIR = sys.argv[1]
DATA = "/tmp/storetest"
BASE = "http://127.0.0.1:8199"
shutil.rmtree(DATA, ignore_errors=True)


def start():
    env = dict(os.environ, STORE_ID="t1", DATA_DIR=DATA, VOLUME_MAX_BYTES=str(64 * 1024))
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", "8199", "--log-level", "warning"],
                         cwd=STORE_DIR, env=env)
    for _ in range(100):
        try:
            if httpx.get(BASE + "/healthz", trust_env=False, timeout=2).status_code == 200:
                return p
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise SystemExit("store did not become healthy")


def stop(p, hard=False):
    p.send_signal(signal.SIGKILL if hard else signal.SIGTERM)
    p.wait()


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


ids = [f"{i:016x}" for i in range(1, 41)]
blobs = {i: os.urandom(3000 + n * 37) for n, i in enumerate(ids)}

p = start()
c = httpx.Client(base_url=BASE, trust_env=False, timeout=10)
for i in ids:
    check(c.put(f"/needles/{i}/full", content=blobs[i]).status_code == 201, f"put {i} full") if i == ids[0] else c.put(f"/needles/{i}/full", content=blobs[i])
    c.put(f"/needles/{i}/thumb", content=blobs[i][:500])
r = c.get(f"/needles/{ids[5]}/full")
check(r.status_code == 200 and r.content == blobs[ids[5]] and r.headers["x-disk-reads"] == "1", "read back exact bytes, 1 disk read")
check(c.get(f"/needles/{ids[5]}/thumb").content == blobs[ids[5]][:500], "thumb read")
check(c.get("/needles/ffffffffffffffff/full").status_code == 404, "unknown id -> 404")
check(c.get("/needles/no-such-photo/full").status_code == 404, "malformed id -> 404")
check(c.put("/needles/zz/full", content=b"x").status_code == 400, "malformed id on put -> 400")
for i in ids[:20]:
    check(c.delete(f"/needles/{i}").status_code == 204, f"delete {i}") if i == ids[0] else c.delete(f"/needles/{i}")
check(c.get(f"/needles/{ids[0]}/full").status_code == 404 and c.get(f"/needles/{ids[0]}/thumb").status_code == 404, "deleted -> 404 both sizes")
check(c.delete(f"/needles/{ids[0]}").status_code == 204, "delete is idempotent")
stats = c.get("/admin/stats").json()
print("  stats before restart:", stats)
check(stats["volumes"] > 1, "volume rollover happened (64 KB test limit)")
m = c.get("/metrics").text
check("haystack_store_disk_reads_total" in m and "haystack_store_reads_total" in m, "metrics exported")

# hard kill (like docker kill), then append a torn half-needle to the last volume
stop(p, hard=True)
last = sorted(f for f in os.listdir(DATA) if f.endswith(".dat"))[-1]
with open(os.path.join(DATA, last), "ab") as f:
    f.write(b"SYAH" + b"\x01" * 30)                       # garbage partial needle
p = start()
stats2 = c.get("/admin/stats").json()
print("  stats after restart:", stats2)
check(stats2["needles"] == stats["needles"] and stats2["deleted_needles"] == stats["deleted_needles"], "index rebuilt identically")
check(all(c.get(f"/needles/{i}/full").content == blobs[i] for i in ids[20:]), "live photos intact after restart")
check(all(c.get(f"/needles/{i}/full").status_code == 404 for i in ids[:20]), "deleted photos stay deleted after restart")
check(c.put(f"/needles/{ids[30]}/full", content=b"new-version").status_code == 201, "append after torn tail")
check(c.get(f"/needles/{ids[30]}/full").content == b"new-version", "newer needle wins")

before = c.get("/admin/stats").json()["bytes_on_disk"]
res = c.post("/admin/compact?threshold=0").json()
after = c.get("/admin/stats").json()
print("  compaction:", res, "bytes", before, "->", after["bytes_on_disk"])
check(res["reclaimed_bytes"] > 0 and after["deleted_bytes"] == 0, "compaction reclaimed space")
check(all(c.get(f"/needles/{i}/full").content == (b"new-version" if i == ids[30] else blobs[i]) for i in ids[20:]), "live photos intact after compaction")

stop(p)
p = start()
check(all(c.get(f"/needles/{i}/full").content == (b"new-version" if i == ids[30] else blobs[i]) for i in ids[20:])
      and all(c.get(f"/needles/{i}/full").status_code == 404 for i in ids[:20]), "state correct after compaction + restart")
stop(p)
print("ALL STORE TESTS PASSED")
