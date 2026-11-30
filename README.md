# Haystack Photo Store (Lab 3)

A Haystack-style photo object store (Beaver et al., OSDI 2010) running as nine
containers: an NGINX front end, a Python web service, a PostgreSQL directory,
two Redis caches, two photo stores we wrote ourselves, and Prometheus + Grafana.

Every photo is stored on both stores (two replicas). A read costs one disk
operation: the store looks up the needle's offset in its in-memory index and
does a single `pread`.

---

## 1. Requirements

| Tool | Version | Used for |
|---|---|---|
| Docker + Docker Compose v2 | Docker Desktop on Windows/macOS, or Docker Engine on Linux | Runs every component |
| Python | 3.9 or later, standard library only | Course checker and load generator |

Nothing else needs to be installed on the host. All images are downloaded or
built by `docker compose`.

Free host ports needed: **8080** (front end), **3000** (Grafana), **9090** (Prometheus).

> **Windows PowerShell:** `curl` is a different command there, so use `curl.exe`.
> Use `python` instead of `python3`, and `Select-String` instead of `grep`.
> The commands below give both forms where they differ.

---

## 2. Start the system

From the repository root:

```bash
docker compose up -d --build --wait
```

The first run downloads images and builds the services (a few minutes). The
command returns once every container is up and healthy.

Check that everything is running:

```bash
docker compose ps
```

All nine containers should be `Up`. Seven of them show `(healthy)`;
`prometheus` and `grafana` have no health check.

Quick checks:

```bash
# Linux / macOS
curl -i http://localhost:8080/healthz
curl -s http://localhost:8080/metrics | grep haystack_cache
```

```powershell
# Windows PowerShell
curl.exe -i http://localhost:8080/healthz
curl.exe -s http://localhost:8080/metrics | Select-String haystack_cache
```

`/healthz` returns `200` with the directory status and the list of stores that are up.

---

## 3. Use the API

All requests go to the front end on port 8080.

| Request | Behavior |
|---|---|
| `POST /photos` with PNG bytes, `Content-Type: image/png` | `201` and `{"id": "<16 hex chars>"}`. Stores a full-size and a thumbnail WebP on both stores |
| `GET /photos/{id}?size=full` or `size=thumb` | `200` with `image/webp` bytes. `404` if unknown or deleted |
| `DELETE /photos/{id}` | `204`. Later reads return `404`, even if the photo was cached |
| `GET /healthz` | `200` when reads can be served |
| `GET /metrics` | Prometheus text, including `haystack_cache_hits_total` and `haystack_cache_misses_total` |

Example with any PNG file:

```bash
# Linux / macOS
curl -s -X POST --data-binary @photo.png -H "Content-Type: image/png" http://localhost:8080/photos
curl -s -o thumb.webp "http://localhost:8080/photos/<id>?size=thumb"
curl -i -X DELETE http://localhost:8080/photos/<id>
```

```powershell
# Windows PowerShell
curl.exe -s -X POST --data-binary "@photo.png" -H "Content-Type: image/png" http://localhost:8080/photos
curl.exe -s -o thumb.webp "http://localhost:8080/photos/<id>?size=thumb"
curl.exe -i -X DELETE http://localhost:8080/photos/<id>
```

---

## 4. Run the course checker

`scripts/haystack_check.py` is the course's test script, unchanged.

**Full run, including the four fault checks.** It kills, restarts and
disconnects containers, then checks that everything recovers. It takes about
20 seconds.

```bash
python3 scripts/haystack_check.py --base http://localhost:8080 \
    --stores store1,store2 --cache cache1 --network haystack_net \
    --json result.json
```

```powershell
python scripts\haystack_check.py --base http://localhost:8080 --stores store1,store2 --cache cache1 --network haystack_net --json result.json
```

Expected: `11 passed, 0 failed, 0 skipped`. The results are also written to `result.json`.

**HTTP checks only** (does not touch any container):

```bash
python3 scripts/haystack_check.py --base http://localhost:8080
```

Expected: `7 passed, 0 failed, 4 skipped`.

The values for `--stores`, `--cache` and `--network` are defined in `haystack.env`.

---

## 5. Failure tests by hand

The course checker runs these automatically (section 4). To watch them
happen, run them by hand while the load generator (section 7) is running,
with the Grafana dashboard open.

**Kill a store.** Reads continue from the other replica, and the restarted
store rebuilds its state.

```bash
docker kill store1
docker exec directory psql -U haystack -c "SELECT count(*) FROM pending_copies;"   # photos store1 missed
docker start store1
# wait about 10 s, then run the query again: the result should be 0 (repaired)
```

**Kill the cache.** Reads fall through to the stores with no errors.

```bash
docker kill cache1
# hit rate drops to 0 %, both stores serve the reads, latency rises, no errors
docker start cache1
# hit rate climbs back as the cache refills
```

**Cut the network between the front end and one store.** The system
recovers when the network heals.

```bash
docker network disconnect haystack_net store2
# reads and uploads continue on store1
docker network connect haystack_net store2
# missed uploads are copied to store2 within a few seconds
```

**Restart a store and check that its state was rebuilt:**

```bash
docker restart store1
docker exec store1 python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8100/admin/stats').read().decode())"
```

If you get `Connection refused`, the store is still starting; wait a few
seconds and try again. The `needles` count is the same as before the restart,
and `rebuild_seconds` shows how long rebuilding the index took.

**What `web` saw** (failures detected, repairs done):

```bash
docker compose logs web | grep -E "marked down|repair|skipping"                  # Linux / macOS
docker compose logs web | Select-String "marked down|repair|skipping"            # Windows
```

---

## 6. Inspect a store and reclaim space

Stores are not exposed on the host, so these commands run inside the container.

```bash
# What the store holds: live and deleted needles, volume files, bytes on disk
docker exec store1 python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8100/admin/stats').read().decode())"

# The volume files on disk
docker exec store1 ls -l /data

# Compaction: rewrite volumes keeping only live needles (threshold=0 compacts any volume with deleted data)
docker exec store1 python -c "import urllib.request as u; print(u.urlopen(u.Request('http://127.0.0.1:8100/admin/compact?threshold=0', method='POST')).read().decode())"
```

---

## 7. Monitoring and load

| URL | What it is |
|---|---|
| http://localhost:3000 | Grafana. The **Haystack** dashboard opens without a login |
| http://localhost:9090 | Prometheus. It scrapes `web`, `store1` and `store2` every 5 s |

Dashboard panels:
- photo cache hit rate
- read latency (p50 and p99)
- disk operations per read (per store read and per client read)
- where reads are served from
- store request errors
- live needles per store
- replicas waiting for repair

Generate traffic so the graphs have data (standard library only):

```bash
python3 scripts/load.py --seconds 300
```

`load.py` uploads 100 photos, then 8 threads read them (most reads go to a few
popular photos) and a few new photos are uploaded along the way. Every 5
seconds it prints reads/s, errors, and p50/p99 latency.

Options:

| Option | Default | Meaning |
|---|---|---|
| `--seconds` | 300 | How long to send traffic |
| `--photos` | 100 | Photos uploaded before the reads start |
| `--threads` | 8 | Number of client threads |
| `--upload-share` | 0.005 | Share of operations that upload a new photo |
| `--base` | http://localhost:8080 | Front end address |

---

## 8. Store unit tests

`scripts/test_store.py` tests one store by itself: writes, reads, deletes, a
hard kill, a half-written needle at the end of a file, compaction, and a
restart (20 checks). It uses Linux file calls, so run it inside the store image:

```bash
# Linux / macOS
docker run --rm -v "$PWD:/w" -w /w/store haystack-store1 sh -c "pip install -q httpx && python /w/scripts/test_store.py /w/store"
```

```powershell
# Windows PowerShell
docker run --rm -v "${PWD}:/w" -w /w/store haystack-store1 sh -c "pip install -q httpx && python /w/scripts/test_store.py /w/store"
```

Expected last line: `ALL STORE TESTS PASSED`.

---

## 9. Stop and reset

```bash
docker compose down        # stop all containers, keep the data
docker compose down -v     # stop and delete all data (photos, directory, metrics)
```

To start completely fresh, the way the grader does:

```bash
docker compose down -v
docker compose up -d --build --wait
```

---

## 10. Troubleshooting

| Problem | Fix |
|---|---|
| `port is already allocated` for 8080, 3000 or 9090 | Stop whatever uses that port, or change the host side of `ports:` in `docker-compose.yml` |
| A container stays `unhealthy` | Check its logs: `docker compose logs <name> --tail 50` |
| Checker fault tests fail with `docker ... failed` | Make sure Docker is running and the containers are up (`docker compose ps`) |
| Grafana shows "No data" on the error panel | Normal when no store request has failed; the panel shows a 0 baseline |
| Git shows files as modified after copying them on Windows | Line endings (LF/CRLF) only; `git diff --ignore-cr-at-eol` shows no real change |

---

## 11. Containers

| Container | Role | Port inside `haystack_net` | Host port |
|---|---|---|---|
| frontend | NGINX reverse proxy, the only entry point | 8080 | 8080 |
| web | API: upload and resize, read, delete, caches, repair, metrics | 8000 | none |
| directory | PostgreSQL: photo metadata (source of truth) | 5432 | none |
| dircache | Redis: directory cache (`d:<id>`) | 6379 | none |
| cache1 | Redis: photo cache (`p:<id>:<size>`) | 6379 | none |
| store1, store2 | Our Haystack stores: append-only volume files + in-memory index | 8100 | none |
| prometheus | Metrics database | 9090 | 9090 |
| grafana | Dashboards | 3000 | 3000 |

`haystack.env` defines `BASE_URL`, `STORE_CONTAINERS`, `CACHE_CONTAINER` and
`NETWORK` for the course checker.

## 12. Repository layout

```
docker-compose.yml          whole system on one machine
haystack.env                settings for the course checker
nginx/nginx.conf            front end
db/init.sql                 directory schema (photos, pending_copies, pending_deletes)
store/                      photo store: needle.py (format), volume.py (engine), app.py (HTTP)
web/                        web service: app.py, images.py, directory.py, stores.py, cache.py, repair.py, config.py
monitoring/                 Prometheus config, Grafana datasource + dashboard
scripts/haystack_check.py   course checker (unchanged)
scripts/load.py             load generator for the dashboard
scripts/test_store.py       store unit tests
```
