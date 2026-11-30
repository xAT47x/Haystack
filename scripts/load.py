#!/usr/bin/env python3
"""Steady photo traffic for the Grafana dashboard. Standard library only, Python 3.9+.

  1. Uploads --photos test photos.
  2. For --seconds, --threads workers read photos: a few popular photos get most reads
     (like real photo traffic), with a mix of full and thumb sizes. A small share of
     operations uploads a new photo, so the cache keeps seeing some misses.
  3. Every 5 s it prints requests/s, errors, and p50/p99 latency.

Example:
  python scripts/load.py --seconds 300
  (while it runs:  docker kill cache1  ...  docker start cache1)
"""
import argparse
import json
import random
import struct
import threading
import time
import urllib.error
import urllib.request
import zlib


def make_png(w, h, seed):
    rnd = random.Random(seed)
    raw = b"".join(b"\x00" + rnd.randbytes(w * 3) for _ in range(h))

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


def http(method, url, body=None, headers=None, timeout=15):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode()


class Load:
    def __init__(self, a):
        self.a = a
        self.base = a.base.rstrip("/")
        self.ids = []
        self.lock = threading.Lock()
        self.lat, self.ok, self.err, self.ups = [], 0, 0, 0
        self.seed = 10_000
        self.last_error = ""

    def upload(self, tries=1):
        with self.lock:
            self.seed += 1
            seed = self.seed
        size = random.Random(seed).choice([96, 128, 192, 256])
        png = make_png(size, size, seed)
        for attempt in range(tries):
            s, b = http("POST", f"{self.base}/photos", png, {"Content-Type": "image/png"})
            if s == 201:
                with self.lock:
                    self.ids.append(json.loads(b)["id"])
                    self.ups += 1
                return True
            if attempt + 1 < tries:
                time.sleep(1)
        self.last_error = f"HTTP {s}: {b[:200]!r}"
        return False

    def pick(self):
        # Zipf-like popularity: index ~ n * u^3 puts most reads on the first photos.
        with self.lock:
            n = len(self.ids)
            return self.ids[min(n - 1, int(n * random.random() ** 3))]

    def worker(self, stop):
        while not stop.is_set():
            if random.random() < self.a.upload_share:
                self.upload()
                continue
            size = "thumb" if random.random() < 0.3 else "full"
            t0 = time.perf_counter()
            s, _ = http("GET", f"{self.base}/photos/{self.pick()}?size={size}")
            dt = time.perf_counter() - t0
            with self.lock:
                if s == 200:
                    self.ok += 1
                    self.lat.append(dt)
                else:
                    self.err += 1
            if self.a.pause:
                time.sleep(self.a.pause)

    def report(self, interval):
        with self.lock:
            lat, ok, err, ups = sorted(self.lat), self.ok, self.err, self.ups
            self.lat, self.ok, self.err, self.ups = [], 0, 0, 0
        if lat:
            p50 = lat[len(lat) // 2] * 1000
            p99 = lat[min(len(lat) - 1, int(len(lat) * 0.99))] * 1000
            lat_txt = f"p50 {p50:6.1f} ms  p99 {p99:6.1f} ms"
        else:
            lat_txt = "no successful reads"
        print(f"{time.strftime('%H:%M:%S')}  reads {ok / interval:6.1f}/s  errors {err:3d}  "
              f"uploads {ups:2d}  {lat_txt}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://localhost:8080")
    ap.add_argument("--photos", type=int, default=100, help="photos to upload first")
    ap.add_argument("--seconds", type=int, default=300, help="how long to send traffic")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--upload-share", type=float, default=0.005, help="share of operations that upload")
    ap.add_argument("--pause", type=float, default=0.0, help="sleep per read per thread (seconds)")
    a = ap.parse_args()

    load = Load(a)
    print(f"uploading {a.photos} photos ...", flush=True)
    for _ in range(a.photos):
        if not load.upload(tries=5):
            raise SystemExit(f"upload failed 5 times ({load.last_error}) - check: "
                             "docker compose ps / docker compose logs web --tail 30")
    print(f"sending traffic for {a.seconds}s with {a.threads} threads (Ctrl+C to stop)", flush=True)

    stop = threading.Event()
    threads = [threading.Thread(target=load.worker, args=(stop,), daemon=True) for _ in range(a.threads)]
    for t in threads:
        t.start()
    end = time.time() + a.seconds
    try:
        while time.time() < end:
            time.sleep(5)
            load.report(5)
    except KeyboardInterrupt:
        pass
    stop.set()
    for t in threads:
        t.join(timeout=20)
    print("done", flush=True)


if __name__ == "__main__":
    main()
