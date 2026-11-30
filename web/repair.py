"""Background task: replay deletes and copies that a store missed while it was down.

Every REPAIR_INTERVAL seconds:
  * pending_deletes: send DELETE to the store again; drop the row once it succeeds.
  * pending_copies:  read both sizes from a replica that has them, PUT them to the store
                     that missed them, then add that store to the photo's replicas.
"""
import asyncio

from prometheus_client import Gauge

import config
from directory import Directory
from stores import StoreClient

SIZES = ("full", "thumb")

PENDING = Gauge("haystack_pending_repairs",
                "Replicas a store still has to receive (copy) or apply (delete)", ["kind"])


async def _copy(stores: StoreClient, photo_id: str, target: str, sources: list[str]) -> bool:
    for size in SIZES:
        data = None
        for src in stores.read_order([s for s in sources if s != target]):
            outcome, data = await stores.get(src, photo_id, size)
            if outcome == "ok":
                break
        if data is None or not await stores.put(target, photo_id, size, data):
            return False
    return True


async def repair_once(directory: Directory, stores: StoreClient) -> None:
    deletes = await directory.pending_deletes()
    copies = await directory.pending_copies()
    if not deletes and not copies:
        return
    wanted = {r["store"] for r in deletes} | {r["store"] for r in copies}
    up = {name for name in wanted if await stores.healthy(name)}

    for row in deletes:
        if row["store"] in up and await stores.delete(row["store"], row["photo_id"]):
            await directory.done_delete(row["photo_id"], row["store"])
            print(f"[repair] replayed delete of {row['photo_id']} on {row['store']}", flush=True)

    for row in copies:
        if row["store"] not in up:
            continue
        if row["status"] == "deleted":                  # nothing to copy any more
            await directory.drop_copy(row["photo_id"], row["store"])
            continue
        if await _copy(stores, row["photo_id"], row["store"], list(row["replicas"])):
            await directory.done_copy(row["photo_id"], row["store"])
            print(f"[repair] copied {row['photo_id']} to {row['store']}", flush=True)


async def repair_loop(directory: Directory, stores: StoreClient) -> None:
    while True:
        try:
            await repair_once(directory, stores)
            copies, deletes = await directory.pending_counts()
            PENDING.labels("copy").set(copies)
            PENDING.labels("delete").set(deletes)
        except Exception as e:                           # never let the loop die
            print(f"[repair] error: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(config.REPAIR_INTERVAL)
