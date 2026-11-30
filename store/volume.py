"""Haystack store engine: append-only volume files + an in-memory needle index.

In memory we keep only:  (key, alt_key) -> Entry(volume, offset, data_len, deleted)
A read is one pread() of data + checksum at a known offset = 1 disk operation.
"""
import os
import re
import threading
import time
from dataclasses import dataclass

import needle as nd

VOLUME_RE = re.compile(r"^volume_(\d{6})\.dat$")


@dataclass
class Entry:
    volume: int
    offset: int        # offset of the needle start in the volume file
    length: int        # data length in bytes
    deleted: bool


class Volume:
    def __init__(self, path: str, number: int):
        self.path = path
        self.number = number
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        self.size = os.fstat(self.fd).st_size
        self.deleted_bytes = 0     # bytes held by deleted (or overwritten) needles


class Store:
    def __init__(self, data_dir: str, volume_max_bytes: int):
        self.data_dir = data_dir
        self.volume_max_bytes = volume_max_bytes
        self.volumes: dict[int, Volume] = {}
        self.index: dict[tuple[int, int], Entry] = {}
        self.write_lock = threading.Lock()
        self.retired_fds: list[int] = []     # old fds from compaction, closed one compaction later
        self.ready = False
        self.rebuild_seconds = 0.0
        # counters (read by app.py for metrics)
        self.reads = 0
        self.disk_reads = 0
        self.disk_writes = 0

    # ------------------------------------------------------------ startup
    def load(self) -> None:
        """Rebuild the index by scanning every volume file in order."""
        t0 = time.monotonic()
        os.makedirs(self.data_dir, exist_ok=True)
        for name in sorted(os.listdir(self.data_dir)):
            if name.endswith(".compact"):            # leftover from a crash mid-compaction
                os.remove(os.path.join(self.data_dir, name))
                continue
            m = VOLUME_RE.match(name)
            if m:
                vol = Volume(os.path.join(self.data_dir, name), int(m.group(1)))
                self.volumes[vol.number] = vol
                self._scan(vol)
        if not self.volumes:
            self._new_volume(1)
        self.rebuild_seconds = time.monotonic() - t0
        self.ready = True

    def _scan(self, vol: Volume) -> None:
        pos = 0
        with open(vol.path, "rb") as f:
            while True:
                header = f.read(nd.HEADER_SIZE)
                if len(header) < nd.HEADER_SIZE:
                    break
                magic, key, alt, flags, _, dlen = nd.HEADER.unpack(header)
                total = nd.padded_len(dlen)
                rest = f.read(total - nd.HEADER_SIZE)
                if magic != nd.MAGIC or len(rest) < total - nd.HEADER_SIZE \
                        or not nd.crc_ok(rest[:dlen], rest[dlen:dlen + nd.CRC_SIZE]):
                    break                                  # torn or corrupt tail
                old = self.index.get((key, alt))
                if old is not None and not old.deleted:    # a newer copy replaces the old one
                    self.volumes[old.volume].deleted_bytes += nd.padded_len(old.length)
                deleted = bool(flags & nd.FLAG_DELETED)
                if deleted:
                    vol.deleted_bytes += total
                self.index[(key, alt)] = Entry(vol.number, pos, dlen, deleted)
                pos += total
        if pos < vol.size:                                 # cut off a half-written needle
            os.ftruncate(vol.fd, pos)
            os.fsync(vol.fd)
            vol.size = pos

    def _new_volume(self, number: int) -> Volume:
        path = os.path.join(self.data_dir, f"volume_{number:06d}.dat")
        vol = Volume(path, number)
        self.volumes[number] = vol
        self._fsync_dir()
        return vol

    def _fsync_dir(self) -> None:
        dfd = os.open(self.data_dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    # ------------------------------------------------------------ operations
    def put(self, key: int, alt: int, data: bytes) -> Entry:
        buf = nd.pack(key, alt, data)
        with self.write_lock:
            vol = self.volumes[max(self.volumes)]
            if vol.size > 0 and vol.size + len(buf) > self.volume_max_bytes:
                vol = self._new_volume(vol.number + 1)
            offset = vol.size
            os.pwrite(vol.fd, buf, offset)
            os.fsync(vol.fd)
            vol.size += len(buf)
            self.disk_writes += 1
            old = self.index.get((key, alt))
            if old is not None and not old.deleted:
                self.volumes[old.volume].deleted_bytes += nd.padded_len(old.length)
            entry = Entry(vol.number, offset, len(data), False)
            self.index[(key, alt)] = entry
            return entry

    def get(self, key: int, alt: int):
        """Return the image bytes, or None if missing / deleted / corrupt."""
        self.reads += 1
        entry = self.index.get((key, alt))
        if entry is None or entry.deleted:
            return None
        fd = self.volumes[entry.volume].fd
        blob = os.pread(fd, entry.length + nd.CRC_SIZE, entry.offset + nd.HEADER_SIZE)
        self.disk_reads += 1
        data, crc = blob[:entry.length], blob[entry.length:]
        if len(crc) != nd.CRC_SIZE or not nd.crc_ok(data, crc):
            print(f"CRC mismatch for key={key:016x} alt={alt}", flush=True)
            return None
        return data

    def delete(self, key: int) -> int:
        """Mark both sizes of a photo deleted on disk. Returns how many needles changed."""
        changed = 0
        with self.write_lock:
            for alt in nd.SIZES.values():
                entry = self.index.get((key, alt))
                if entry is None or entry.deleted:
                    continue
                vol = self.volumes[entry.volume]
                os.pwrite(vol.fd, bytes([nd.FLAG_DELETED]), entry.offset + nd.FLAGS_OFFSET)
                os.fsync(vol.fd)
                self.disk_writes += 1
                entry.deleted = True
                vol.deleted_bytes += nd.padded_len(entry.length)
                changed += 1
        return changed

    # ------------------------------------------------------------ compaction
    def compact(self, threshold: float = 0.3) -> dict:
        """Rewrite every volume whose deleted share exceeds threshold, keeping live needles only."""
        reclaimed = 0
        compacted = []
        with self.write_lock:
            for fd in self.retired_fds:                    # reads using these finished long ago
                os.close(fd)
            self.retired_fds = []
            for vol in list(self.volumes.values()):
                if vol.size == 0 or vol.deleted_bytes / vol.size <= threshold:
                    continue
                live = sorted(((k, e) for k, e in self.index.items()
                            if e.volume == vol.number and not e.deleted),
                            key=lambda item: item[1].offset)
                tmp = vol.path + ".compact"
                new_offsets = {}
                with open(tmp, "wb") as out:
                    pos = 0
                    for k, e in live:
                        total = nd.padded_len(e.length)
                        out.write(os.pread(vol.fd, total, e.offset))
                        new_offsets[k] = pos
                        pos += total
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, vol.path)
                self._fsync_dir()
                old_size, old_fd = vol.size, vol.fd
                vol.fd = os.open(vol.path, os.O_RDWR)
                vol.size = pos
                vol.deleted_bytes = 0
                self.retired_fds.append(old_fd)
                for k in [k for k, e in self.index.items() if e.volume == vol.number]:
                    if k in new_offsets:
                        self.index[k].offset = new_offsets[k]
                    else:
                        del self.index[k]                  # deleted needles are gone from disk
                reclaimed += old_size - pos
                compacted.append(vol.number)
        return {"reclaimed_bytes": reclaimed, "compacted_volumes": compacted}

    # ------------------------------------------------------------ stats
    def stats(self) -> dict:
        live = sum(1 for e in self.index.values() if not e.deleted)
        return {
            "needles": live,
            "deleted_needles": len(self.index) - live,
            "volumes": len(self.volumes),
            "bytes_on_disk": sum(v.size for v in self.volumes.values()),
            "deleted_bytes": sum(v.deleted_bytes for v in self.volumes.values()),
            "rebuild_seconds": round(self.rebuild_seconds, 4),
        }
