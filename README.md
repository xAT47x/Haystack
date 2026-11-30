# Haystack photo store (Lab 3)

## Run

```bash
docker compose up -d --build --wait
```

The front end listens on http://localhost:8080.

## Test

```bash
python3 scripts/haystack_check.py --base http://localhost:8080 \
    --stores store1,store2 --cache cache1 --network haystack_net \
    --json result.json
```

## Stop / reset

```bash
docker compose down        # stop, keep data
docker compose down -v     # stop and delete all data volumes
```

## Containers

| Container | Role | Port (inside haystack_net) |
|---|---|---|
| frontend | NGINX reverse proxy (only port on the host: 8080) | 8080 |
| web | API: upload/resize, read, delete, caches, metrics | 8000 |
| directory | PostgreSQL: photo metadata | 5432 |
| dircache | Redis: directory cache | 6379 |
| cache1 | Redis: photo cache | 6379 |
| store1, store2 | Our Haystack stores (append-only volume files) | 8100 |
