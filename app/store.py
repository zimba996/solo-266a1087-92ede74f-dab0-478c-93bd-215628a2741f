"""Wafer mid-test multi-order inspection store.

Domain
------
* A 128x128 base map (coordinates 0..127), value 0 means empty and grade
  codes are integers 1..255.
* The base map starts at version 0, all empty. Every successful order merge
  atomically increments the global version by one.
* Multiple in-flight orders are bound to the global version at creation
  ("opening version"). Each order accumulates staged batches. A staged cell
  holds either a grade (1..255, "set") or 0 ("remove / clear to empty").
* An order's point-in-time view is always its frozen opening baseline plus
  its own staging; other orders' merges and compaction never affect it.
* Merging is conflict-checked per coordinate against the last merge version
  that touched every staged coordinate.

Persistence
-----------
* Every confirmed mutation is one framed, CRC-checked JSON event appended to
  ``wal.log`` and fsynced before the API answers success. A batch is a single
  event, so a torn tail can never expose a half batch.
* Compaction writes a CRC-checked snapshot (fixed-name ``snapshot.bin`` via
  temp file + fsync + atomic rename + directory fsync), then truncates the
  WAL. Snapshot frames carry the last incorporated event sequence; recovery
  replays only newer WAL frames. Torn frames / leftover temp files are handled
  on startup. Restarting (even repeatedly, with a killed process and the same
  volume) preserves every confirmed state.
"""

from __future__ import annotations

import base64
import json
import os
import struct
import threading
import time
import zlib
from typing import Any, Dict, List, Optional, Tuple

try:  # package-style execution (python -m app.server)
    from . import archive as arch
    from .tiffio import parse_multipage_tiff, TiffError
except ImportError:  # script-style execution (python app/server.py)
    import archive as arch  # type: ignore
    from tiffio import parse_multipage_tiff, TiffError  # type: ignore

GRID_SIZE = 128
CELL_COUNT = GRID_SIZE * GRID_SIZE
MAX_GRADE = 255
MIN_COORD = 0
MAX_COORD = GRID_SIZE - 1

WAL_MAGIC = b"GSBW"
SNAP_MAGIC = b"GSBS"
# magic(4s) + payload length (I) + crc32 (I)
FRAME_HEADER = struct.Struct(">4sII")
HEADER_SIZE = FRAME_HEADER.size
# Hard guard against insane length fields while scanning a damaged log.
MAX_FRAME_PAYLOAD = 64 * 1024 * 1024

SNAPSHOT_FORMAT = "gsb-wafer-snapshot"
SNAPSHOT_VERSION = 2

# Historical base-map retention: the water mark is the lowest version that
# must remain available. It can only move upwards; versions below it (and not
# pinned by an in-flight download) are purged by compaction.
DEFAULT_WATER_MARK = 0


class StoreError(Exception):
    """Domain / validation error mapped to an HTTP status by the server."""

    def __init__(self, code: str, message: str, status: int = 400,
                 details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def now_ms() -> int:
    return int(time.time() * 1000)


def cell_index(x: int, y: int) -> int:
    return y * GRID_SIZE + x


def encode_frame(magic: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    return FRAME_HEADER.pack(magic, len(payload), crc) + payload


class Order:
    """An in-flight (or terminal) inspection order."""

    __slots__ = (
        "id", "status", "base_version", "baseline", "staged",
        "batch_count", "created_at", "merged_version", "terminal_at",
        "batch_keys",
    )

    def __init__(self, oid: str, base_version: int, baseline: bytes,
                 created_at: Optional[int] = None):
        self.id = oid
        # active | merged | voided
        self.status = "active"
        self.base_version = base_version
        # Frozen 128x128 base map exactly as of the opening version.
        self.baseline = bytearray(baseline)
        # cell index -> final staged value (0 = removal/clear).
        self.staged: Dict[int, int] = {}
        self.batch_count = 0
        self.created_at = created_at if created_at is not None else now_ms()
        self.merged_version: Optional[int] = None
        self.terminal_at: Optional[int] = None
        # Idempotency keys supplied by the client for staged batches.
        self.batch_keys: set = set()

    def summary(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "order_id": self.id,
            "status": self.status,
            "base_version": self.base_version,
            "opening_version": self.base_version,
            "staged_count": len(self.staged),
            "batch_count": self.batch_count,
            "created_at": self.created_at,
            "merged_version": self.merged_version,
            "merge_version": self.merged_version,
            "terminal_at": self.terminal_at,
        }


class Store:
    def __init__(self, data_dir: str):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.lock = threading.RLock()

        # Committed base map (version `self.version`).
        self.grid = bytearray(CELL_COUNT)
        # Last global merge version that touched each cell (0 = never touched
        # since the initial empty version 0).
        self.coord_ver: List[int] = [0] * CELL_COUNT
        # Order id that last touched each cell (best-effort detail).
        self.coord_order: List[Optional[str]] = [None] * CELL_COUNT

        self.version = 0
        self.orders: Dict[str, Order] = {}
        self.order_seq = 0

        # Monotonic WAL event sequence. Events are numbered from 1.
        self.next_seq = 1
        self._compacting = False

        # Historical-version retention: water mark (lowest retained version,
        # monotonically non-decreasing), the on-disk PackBits archive index
        # (version -> frame location), and in-flight download leases.
        self.water_mark = DEFAULT_WATER_MARK
        self.archive_index: Dict[str, Dict[str, Any]] = {}
        self.leases: Dict[str, Dict[str, Any]] = {}
        self.lease_seq = 0

        self.snapshot_path = os.path.join(self.data_dir, "snapshot.bin")
        self.snapshot_tmp_path = os.path.join(self.data_dir, "snapshot.bin.tmp")
        self.wal_path = os.path.join(self.data_dir, "wal.log")
        self.archive_path = os.path.join(self.data_dir, "archives.bin")
        self.archive_tmp_path = os.path.join(self.data_dir, "archives.bin.tmp")

        self._wal_fd: Optional[int] = None
        self._recover()
        self._wal_fd = os.open(
            self.wal_path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o644
        )

    # ------------------------------------------------------------------
    # Persistence / recovery
    # ------------------------------------------------------------------

    def _fsync_dir(self) -> None:
        try:
            fd = os.open(self.data_dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _append_wal(self, event: Dict[str, Any]) -> None:
        payload = json.dumps(event, separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
        frame = encode_frame(WAL_MAGIC, payload)
        assert self._wal_fd is not None
        view = memoryview(frame)
        while view:
            written = os.write(self._wal_fd, view)
            if written <= 0:
                raise OSError("short write to WAL")
            view = view[written:]
        os.fsync(self._wal_fd)

    def _recover(self) -> None:
        """Load snapshot (if any), replay WAL, strip torn tails."""
        self._load_snapshot()
        self._replay_wal()
        # A leftover temp snapshot can never be needed: the committed
        # snapshot.bin is the atomic rename target and the WAL is only
        # truncated after the rename succeeds.
        try:
            os.remove(self.snapshot_tmp_path)
        except FileNotFoundError:
            pass
        except OSError:
            pass
        # Same rule for a half-published retention archive rewrite.
        try:
            os.remove(self.archive_tmp_path)
        except FileNotFoundError:
            pass
        except OSError:
            pass
        # Remove spooled scanner uploads left by a process killed mid-intake;
        # they never reached a confirmed stage event.
        try:
            for name in os.listdir(self.data_dir):
                if name.startswith("tiff-in-") and name.endswith(".bin"):
                    try:
                        os.remove(os.path.join(self.data_dir, name))
                    except OSError:
                        pass
        except OSError:
            pass
        self._recover_archive()

    def _recover_archive(self) -> None:
        """Scan the retention archive, strip a torn tail, self-heal frames."""
        index, valid_end, corrupted = arch.scan_archive(self.archive_path)
        if corrupted:
            arch.truncate_archive(self.archive_path, valid_end)
            index, _end, _bad = arch.scan_archive(self.archive_path)
        # Drop orphan frames written ahead of an uncommitted (crashed) merge:
        # their version number would otherwise collide with the next merge.
        stale = sorted(v for v in index if v > self.version)
        if stale:
            keep = sorted(v for v in index if v <= self.version)
            if keep:
                index = arch.rewrite_keeping(self.archive_path, keep, index)
            else:
                index = {}
                try:
                    os.remove(self.archive_path)
                except OSError:
                    pass
        self.archive_index = {str(v): ent for v, ent in index.items()}

        # The archive must contain at least the current committed grid so
        # downloads always work. A volume predating the archive feature (or a
        # fully purged file) gets one frame for the current version here.
        if not self.archive_index:
            self._archive_append_locked(self.version, bytes(self.grid))
            self.water_mark = self.version
        else:
            available = sorted(int(v) for v in self.archive_index)
            # A water mark below the oldest available frame would advertise
            # unreadable versions; clamp it (this only happens on hand-built
            # volumes; normal compaction keeps them in lockstep).
            if self.water_mark < available[0]:
                self.water_mark = available[0]
        # Self-heal any merge frame missing from the archive (e.g. a crash
        # between WAL commit and archive append is impossible in live order,
        # but hand-edited/torn volumes must still end up coherent).
        self._archive_self_heal_locked()

    def _archive_append_locked(self, version: int,
                               decoded_grid: bytes) -> Dict[str, Any]:
        entry = arch.append_frame(self.archive_path, version, decoded_grid)
        self.archive_index[str(version)] = entry
        return entry

    def _archive_self_heal_locked(self) -> None:
        """Recreate missing archive frames for known committed versions.

        Only the current grid is reconstructable, so this handles the common
        case of a missing latest frame; older missing versions stay purged and
        queries for them report VERSION_PURGED.
        """
        key = str(self.version)
        if key not in self.archive_index and len(self.grid) == CELL_COUNT:
            self._archive_append_locked(self.version, bytes(self.grid))
            if self.water_mark > self.version:
                self.water_mark = self.version

    def _load_snapshot(self) -> bool:
        if not os.path.isfile(self.snapshot_path):
            return False
        try:
            with open(self.snapshot_path, "rb") as fh:
                data = fh.read()
            if len(data) < HEADER_SIZE:
                raise ValueError("snapshot too short")
            magic, length, crc = FRAME_HEADER.unpack_from(data, 0)
            if magic != SNAP_MAGIC or length > MAX_FRAME_PAYLOAD:
                raise ValueError("bad snapshot header")
            end = HEADER_SIZE + length
            if end > len(data):
                raise ValueError("truncated snapshot")
            body = data[HEADER_SIZE:end]
            if (zlib.crc32(body) & 0xFFFFFFFF) != crc:
                raise ValueError("snapshot crc mismatch")
            meta = json.loads(body.decode("utf-8"))
            if meta.get("format") != SNAPSHOT_FORMAT:
                raise ValueError("unknown snapshot format")

            self.version = int(meta.get("global_version", 0))
            self.order_seq = int(meta.get("order_seq", 0))
            self.next_seq = int(meta.get("next_seq", 1))
            self.water_mark = int(meta.get("water_mark", DEFAULT_WATER_MARK))
            if self.water_mark < 0:
                self.water_mark = 0

            grid_raw = base64.b64decode(meta["grid_b64"])
            if len(grid_raw) != CELL_COUNT:
                raise ValueError("bad grid section")
            self.grid = bytearray(grid_raw)

            cver_raw = base64.b64decode(meta["coord_ver_b64"])
            if len(cver_raw) != CELL_COUNT * 4:
                raise ValueError("bad coord version section")
            self.coord_ver = list(struct.unpack(">%dI" % CELL_COUNT, cver_raw))

            coord_order = meta.get("coord_order") or {}
            self.coord_order = [None] * CELL_COUNT
            for key, oid in coord_order.items():
                idx = int(key)
                if 0 <= idx < CELL_COUNT:
                    self.coord_order[idx] = oid

            self.orders = {}
            for od in meta.get("orders", []):
                oid = str(od["id"])
                base_ver = int(od.get("base_version", 0))
                if od.get("status") == "active":
                    baseline = base64.b64decode(od.get("baseline_b64", ""))
                    if len(baseline) != CELL_COUNT:
                        baseline = bytes(CELL_COUNT)
                    order = Order(oid, base_ver, baseline,
                                   od.get("created_at"))
                    for pair in od.get("staged", []):
                        idx, val = int(pair[0]), int(pair[1])
                        if 0 <= idx < CELL_COUNT and 0 <= val <= MAX_GRADE:
                            order.staged[idx] = val
                    order.batch_count = int(od.get("batch_count", 0))
                    order.batch_keys = set(od.get("batch_keys", []))
                else:
                    # Terminal orders only need their tombstone / original
                    # merge version so retries and voids stay correct and
                    # voided orders never resurrect as in-flight.
                    order = Order(oid, base_ver, bytes(CELL_COUNT),
                                  od.get("created_at"))
                    order.status = od.get("status", "voided")
                    order.merged_version = od.get("merged_version")
                    order.terminal_at = od.get("terminal_at")
                self.orders[oid] = order
            return True
        except Exception as exc:  # damaged snapshot -> fall back to WAL
            # Recover from the event log alone when possible.
            self.grid = bytearray(CELL_COUNT)
            self.coord_ver = [0] * CELL_COUNT
            self.coord_order = [None] * CELL_COUNT
            self.version = 0
            self.orders = {}
            self.order_seq = 0
            self.next_seq = 1
            self.water_mark = DEFAULT_WATER_MARK
            try:
                import sys
                print("store: ignoring unreadable snapshot (%s): %s"
                      % (self.snapshot_path, exc), file=sys.stderr, flush=True)
            except Exception:
                pass
            return False

    def _replay_wal(self) -> None:
        if not os.path.isfile(self.wal_path):
            return
        with open(self.wal_path, "rb") as fh:
            data = fh.read()

        off = 0
        good_end = 0
        max_seq = self.next_seq - 1
        while off < len(data):
            if len(data) - off < HEADER_SIZE:
                break
            magic, length, crc = FRAME_HEADER.unpack_from(data, off)
            if magic != WAL_MAGIC or length > MAX_FRAME_PAYLOAD:
                break
            payload_start = off + HEADER_SIZE
            payload_end = payload_start + length
            if payload_end > len(data):
                break  # torn frame (crash mid-write)
            payload = data[payload_start:payload_end]
            if (zlib.crc32(payload) & 0xFFFFFFFF) != crc:
                break  # corrupt / torn tail
            try:
                event = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                break
            seq = int(event.get("seq", 0))
            if seq >= self.next_seq:
                self._apply(event)
                max_seq = max(max_seq, seq)
            off = payload_end
            good_end = off

        # Remove any torn / corrupt trailing bytes so future appends start
        # from a clean frame boundary.
        if good_end < len(data):
            try:
                fd = os.open(self.wal_path, os.O_RDWR)
                try:
                    os.ftruncate(fd, good_end)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self._fsync_dir()
            except OSError:
                pass
        self.next_seq = max(self.next_seq, max_seq + 1)

    # ------------------------------------------------------------------
    # Event application (shared by live commit and WAL replay)
    # ------------------------------------------------------------------

    def _apply(self, ev: Dict[str, Any]) -> None:
        etype = ev.get("type")
        if etype == "open":
            oid = ev["order_id"]
            order = Order(oid, int(ev["base_version"]), bytes(self.grid),
                          ev.get("ts"))
            self.orders[oid] = order
            self.order_seq = max(self.order_seq,
                                 int(ev.get("order_seq", 0)))
        elif etype == "stage":
            order = self.orders[ev["order_id"]]
            for ch in ev["changes"]:
                idx = cell_index(int(ch["x"]), int(ch["y"]))
                order.staged[idx] = int(ch["v"])
            order.batch_count += 1
            bid = ev.get("bid")
            if bid:
                order.batch_keys.add(str(bid))
        elif etype == "void":
            order = self.orders[ev["order_id"]]
            order.status = "voided"
            order.terminal_at = ev.get("ts")
        elif etype == "merge":
            oid = ev["order_id"]
            new_version = int(ev["version"])
            for ch in ev["changes"]:
                idx = cell_index(int(ch["x"]), int(ch["y"]))
                value = int(ch["v"])
                self.grid[idx] = value
                self.coord_ver[idx] = new_version
                self.coord_order[idx] = oid
            self.version = new_version
            order = self.orders[oid]
            order.status = "merged"
            order.merged_version = new_version
            order.terminal_at = ev.get("ts")
            # Durable retention frame: live writes append before the WAL
            # frame; replay only fills a genuinely missing frame.
            if str(new_version) not in self.archive_index:
                self._archive_append_locked(new_version, bytes(self.grid))
        elif etype == "water":
            mark = int(ev["water_mark"])
            if mark >= self.water_mark:
                self.water_mark = mark
        # Unknown event types are ignored forward-compatibly.

    def _commit(self, etype: str, **payload: Any) -> Dict[str, Any]:
        """Durably append one event then apply it in memory.

        Caller must hold ``self.lock`` (RLock). The single frame makes the
        whole operation atomic with respect to crashes.
        """
        seq = self.next_seq
        event = {"seq": seq, "type": etype, "ts": now_ms()}
        event.update(payload)
        self._append_wal(event)
        self._apply(event)
        self.next_seq = seq + 1
        return event

    # ------------------------------------------------------------------
    # Snapshot + compaction
    # ------------------------------------------------------------------

    def _order_snapshot(self, order: Order) -> Dict[str, Any]:
        doc: Dict[str, Any] = {
            "id": order.id,
            "status": order.status,
            "base_version": order.base_version,
            "batch_count": order.batch_count,
            "created_at": order.created_at,
            "merged_version": order.merged_version,
            "terminal_at": order.terminal_at,
        }
        if order.status == "active":
            doc["baseline_b64"] = base64.b64encode(
                bytes(order.baseline)).decode("ascii")
            doc["staged"] = [[idx, val]
                             for idx, val in sorted(order.staged.items())]
            doc["batch_keys"] = sorted(order.batch_keys)
        return doc

    def _build_snapshot_frame(self) -> bytes:
        cver_packed = struct.pack(">%dI" % CELL_COUNT, *self.coord_ver)
        meta = {
            "format": SNAPSHOT_FORMAT,
            "snapshot_version": SNAPSHOT_VERSION,
            "last_seq": self.next_seq - 1,
            "next_seq": self.next_seq,
            "global_version": self.version,
            "order_seq": self.order_seq,
            "water_mark": self.water_mark,
            "grid_b64": base64.b64encode(bytes(self.grid)).decode("ascii"),
            "coord_ver_b64": base64.b64encode(cver_packed).decode("ascii"),
            "coord_order": {
                str(idx): oid for idx, oid in enumerate(self.coord_order)
                if oid
            },
            "orders": [self._order_snapshot(o)
                       for o in self.orders.values()],
        }
        body = json.dumps(meta, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")
        return encode_frame(SNAP_MAGIC, body)

    def volume_bytes(self) -> int:
        total = 0
        try:
            names = os.listdir(self.data_dir)
        except OSError:
            return 0
        for name in names:
            p = os.path.join(self.data_dir, name)
            try:
                if os.path.isfile(p):
                    total += os.path.getsize(p)
            except OSError:
                pass
        return total

    def file_sizes(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for name in ("snapshot.bin", "wal.log", "snapshot.bin.tmp",
                     "archives.bin", "archives.bin.tmp"):
            p = os.path.join(self.data_dir, name)
            try:
                out[name] = os.path.getsize(p)
            except OSError:
                out[name] = 0
        return out

    def _retention_floor_locked(self) -> int:
        """Lowest version that must stay on disk.

        Normally the water mark; while downloads are in flight, never below
        the oldest version pinned by a registered lease so every confirmed
        download completes byte-for-byte even across compaction.
        """
        floor = self.water_mark
        for lease in self.leases.values():
            floor = min(floor, int(lease["from_version"]))
        return max(0, floor)

    def _retention_snapshot_locked(self) -> Dict[str, Any]:
        versions = sorted(int(v) for v in self.archive_index)
        return {
            "water_mark": self.water_mark,
            "current_version": self.version,
            "retained_low": versions[0] if versions else self.version,
            "retained_versions": versions,
            "retained_count": len(versions),
            "active_downloads": len(self.leases),
        }

    def compact(self) -> Dict[str, Any]:
        """Rewrite the durable volume into one compact snapshot.

        The state lock is held across snapshot serialization and the WAL
        reset, so no mutation can land between the snapshot point and the log
        truncation. HTTP worker threads keep serving; they simply wait for
        the short critical section.
        """
        with self.lock:
            self._compacting = True
            try:
                before = self.volume_bytes()

                # --- retention archive: purge evicted old versions -------
                # Stream-rewritten in the same critical section; download
                # leases keep their pinned frames until transmission ends.
                floor = self._retention_floor_locked()
                keep = sorted(v for v in
                              (int(k) for k in self.archive_index)
                              if v >= floor)
                if self.version not in keep:
                    keep.append(self.version)
                    keep.sort()
                if os.path.isfile(self.archive_path):
                    rewritten = arch.rewrite_keeping(
                        self.archive_path, keep,
                        {int(k): val for k, val in self.archive_index.items()})
                    self.archive_index = {str(v): ent
                                          for v, ent in rewritten.items()}

                frame = self._build_snapshot_frame()

                tmp_fd = os.open(self.snapshot_tmp_path,
                                 os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
                try:
                    view = memoryview(frame)
                    while view:
                        written = os.write(tmp_fd, view)
                        if written <= 0:
                            raise OSError("short write to snapshot tmp")
                        view = view[written:]
                    os.fsync(tmp_fd)
                finally:
                    os.close(tmp_fd)

                # Atomic publish: readers/restarts either see the old
                # snapshot or the complete new one, never a half file.
                os.replace(self.snapshot_tmp_path, self.snapshot_path)
                self._fsync_dir()

                # The snapshot incorporates every event up to
                # last_seq == next_seq-1, so the WAL can be reset. Any crash
                # before this truncation leaves the old frames in place and
                # recovery filters them by sequence.
                trunc_fd = os.open(self.wal_path,
                                   os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                                   0o644)
                try:
                    os.fsync(trunc_fd)
                finally:
                    os.close(trunc_fd)
                self._fsync_dir()

                after = self.volume_bytes()
                sizes = self.file_sizes()
                result = {
                    "ok": True,
                    "compacted": True,
                    "volume_bytes_before": before,
                    "volume_bytes": after,
                    "volume_bytes_after": after,
                    "snapshot_bytes": sizes.get("snapshot.bin", 0),
                    "wal_bytes": sizes.get("wal.log", 0),
                    "version": self.version,
                    "active_order_count": self._active_count_locked(),
                }
                result.update(self._retention_snapshot_locked())
                result["archive_bytes"] = sizes.get("archives.bin", 0)
                result["active_download_count"] = len(self.leases)
                return result
            finally:
                self._compacting = False

    # ------------------------------------------------------------------
    # Query helpers
    # ------------------------------------------------------------------

    @staticmethod
    def normalize_rect(x1: Any, y1: Any, x2: Any, y2: Any
                       ) -> Tuple[int, int, int, int]:
        def as_int(v: Any, name: str) -> int:
            if isinstance(v, bool):
                raise StoreError("BAD_RECT", "矩形参数 %s 必须是整数" % name, 400)
            try:
                if isinstance(v, float):
                    if not v.is_integer():
                        raise ValueError
                    return int(v)
                return int(v)
            except (TypeError, ValueError):
                raise StoreError("BAD_RECT",
                                 "矩形参数 %s 必须是整数" % name, 400)

        xa, ya, xb, yb = (as_int(x1, "x1"), as_int(y1, "y1"),
                          as_int(x2, "x2"), as_int(y2, "y2"))
        if xa > xb:
            xa, xb = xb, xa
        if ya > yb:
            ya, yb = yb, ya
        if not (MIN_COORD <= xa <= MAX_COORD and
                MIN_COORD <= ya <= MAX_COORD and
                MIN_COORD <= xb <= MAX_COORD and
                MIN_COORD <= yb <= MAX_COORD):
            raise StoreError(
                "RECT_OUT_OF_RANGE",
                "闭区间矩形坐标必须在 0..127 内，收到 "
                "x1=%s y1=%s x2=%s y2=%s" % (xa, ya, xb, yb), 400,
                {"rect": [xa, ya, xb, yb], "grid_size": GRID_SIZE})
        return xa, ya, xb, yb

    def _rect_view_locked(self, order: Optional[Order],
                          rect: Tuple[int, int, int, int]) -> Dict[str, Any]:
        x1, y1, x2, y2 = rect
        rows: List[List[int]] = []
        counts: Dict[str, int] = {}
        for y in range(y1, y2 + 1):
            row: List[int] = []
            base = y * GRID_SIZE
            for x in range(x1, x2 + 1):
                idx = base + x
                if order is None:
                    value = self.grid[idx]
                else:
                    staged = order.staged.get(idx)
                    value = staged if staged is not None else order.baseline[idx]
                row.append(value)
                key = str(value)
                counts[key] = counts.get(key, 0) + 1
            rows.append(row)

        grade_counts = [
            {"grade": int(code), "code": int(code), "count": count}
            for code, count in sorted(counts.items(), key=lambda kv: int(kv[0]))
        ]
        total = (x2 - x1 + 1) * (y2 - y1 + 1)
        return {
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "width": x2 - x1 + 1, "height": y2 - y1 + 1,
            "total": total,
            "values": rows,
            "counts": counts,
            "grade_counts": grade_counts,
        }

    def query_base_rect(self, x1: Any = 0, y1: Any = 0,
                        x2: Any = MAX_COORD, y2: Any = MAX_COORD
                        ) -> Dict[str, Any]:
        rect = self.normalize_rect(x1, y1, x2, y2)
        with self.lock:
            view = self._rect_view_locked(None, rect)
            view.update({
                "ok": True,
                "scope": "base",
                "order_id": None,
                "version": self.version,
                "base_version": self.version,
            })
            return view

    def query_order_rect(self, oid: str, x1: Any = 0, y1: Any = 0,
                         x2: Any = MAX_COORD, y2: Any = MAX_COORD
                         ) -> Dict[str, Any]:
        rect = self.normalize_rect(x1, y1, x2, y2)
        with self.lock:
            order = self.orders.get(oid)
            if order is None:
                raise StoreError("ORDER_NOT_FOUND", "订单不存在: %s" % oid, 404,
                                 {"order_id": oid})
            if order.status != "active":
                raise StoreError(
                    "ORDER_NOT_ACTIVE",
                    "订单 %s 当前状态为 %s，仅在途单提供时点明细"
                    % (oid, order.status), 409,
                    {"order_id": oid, "status": order.status})
            view = self._rect_view_locked(order, rect)
            view.update({
                "ok": True,
                "scope": "order",
                "order_id": order.id,
                "version": order.base_version,
                "base_version": order.base_version,
                "status": order.status,
                "staged_count": len(order.staged),
            })
            return view

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------

    def _active_count_locked(self) -> int:
        return sum(1 for o in self.orders.values() if o.status == "active")

    def status(self) -> Dict[str, Any]:
        with self.lock:
            orders = [o.summary() for o in self.orders.values()]
            active = [s for s in orders if s["status"] == "active"]
            sizes = self.file_sizes()
            doc = {
                "ok": True,
                "grid_size": GRID_SIZE,
                "max_grade": MAX_GRADE,
                "version": self.version,
                "base_version": self.version,
                "order_count": len(orders),
                "active_order_count": len(active),
                "in_flight_count": len(active),
                "active_orders": active,
                "in_flight_orders": active,
                "orders": orders,
                "volume_bytes": self.volume_bytes(),
                "snapshot_bytes": sizes["snapshot.bin"],
                "wal_bytes": sizes["wal.log"],
                "archive_bytes": sizes["archives.bin"],
                "compacting": self._compacting,
                "data_dir": self.data_dir,
            }
            doc.update(self._retention_snapshot_locked())
            doc["active_download_count"] = len(self.leases)
            return doc

    def list_orders(self, status_filter: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            orders = [o.summary() for o in self.orders.values()]
        if status_filter:
            orders = [o for o in orders if o["status"] == status_filter]
        return {"ok": True, "orders": orders, "count": len(orders)}

    def open_order(self) -> Dict[str, Any]:
        with self.lock:
            self.order_seq += 1
            oid = "O-%04d" % self.order_seq
            self._commit("open", order_id=oid,
                         base_version=self.version,
                         order_seq=self.order_seq)
            return self.order_detail(oid)

    def order_detail(self, oid: str) -> Dict[str, Any]:
        with self.lock:
            order = self.orders.get(oid)
            if order is None:
                raise StoreError("ORDER_NOT_FOUND", "订单不存在: %s" % oid, 404,
                                 {"order_id": oid})
            staged = [
                {"x": idx % GRID_SIZE, "y": idx // GRID_SIZE,
                 "index": idx, "value": val, "grade": val}
                for idx, val in sorted(order.staged.items(),
                                       key=lambda kv: (kv[0] // GRID_SIZE,
                                                       kv[0] % GRID_SIZE))
            ]
            doc = order.summary()
            doc["staged"] = staged
            doc["changes"] = staged
            return {"ok": True, "order": doc,
                    "order_id": order.id, "id": order.id}

    @staticmethod
    def parse_change(raw: Any) -> Tuple[int, int, int]:
        """Normalize one change item into (x, y, value).

        Accepts ``{x,y,value|grade|code}`` (plus common aliases),
        ``[x,y,value]`` tuples/lists, and op-based remove markers.
        """
        if isinstance(raw, dict):
            def pick(*names: str) -> Any:
                for name in names:
                    if name in raw and raw[name] is not None:
                        return raw[name]
                return None

            x = pick("x", "col", "c", "column", "X")
            y = pick("y", "row", "r", "line", "Y")
            value = pick("value", "v", "grade", "code", "level", "g", "val")
            if value is None:
                op = pick("op", "action", "type", "kind")
                if isinstance(op, str) and op.strip().lower() in (
                        "remove", "erase", "clear", "delete", "rm", "reset",
                        "拔除", "置空", "清除", "清空"):
                    value = 0
                elif isinstance(op, str) and op.strip().lower() in (
                        "set", "put", "assign", "write", "设档", "设置"):
                    value = pick("grade", "code", "value", "v")
        elif isinstance(raw, (list, tuple)):
            if len(raw) < 2:
                raise StoreError("BAD_CHANGE", "改动项至少包含 x,y", 400)
            x, y = raw[0], raw[1]
            value = raw[2] if len(raw) >= 3 else None
            if value is None:
                value = raw[3] if len(raw) >= 4 else None
        else:
            raise StoreError("BAD_CHANGE", "无法识别的改动项: %r" % (raw,), 400)

        def coord_int(v: Any, name: str) -> int:
            if isinstance(v, bool) or not isinstance(v, int):
                if isinstance(v, float) and v.is_integer():
                    return int(v)
                raise StoreError("BAD_COORDINATE",
                                 "坐标 %s 必须是 0..127 的整数" % name, 400,
                                 {"value": v})
            return v

        def grade_int(v: Any) -> int:
            if isinstance(v, bool) or not isinstance(v, int):
                if isinstance(v, float) and v.is_integer():
                    v = int(v)
                else:
                    raise StoreError("BAD_GRADE",
                                     "分档码必须是 0..255 的整数（0 表示拔除置空）",
                                     400, {"value": v})
            if not (0 <= v <= MAX_GRADE):
                raise StoreError("BAD_GRADE",
                                 "分档码必须在 0..255 内，收到 %s" % v, 400,
                                 {"value": v})
            return v

        x = coord_int(x, "x")
        y = coord_int(y, "y")
        value = grade_int(value) if value is not None else None
        if value is None:
            raise StoreError("BAD_GRADE",
                             "改动项缺少分档码（设档 1..255）或拔除标记", 400)
        if not (MIN_COORD <= x <= MAX_COORD and MIN_COORD <= y <= MAX_COORD):
            raise StoreError("OUT_OF_RANGE",
                             "坐标越界: x=%s y=%s（允许 0..127）" % (x, y), 400,
                             {"out_of_range": [{"x": x, "y": y}]})
        return x, y, value

    def stage_batch(self, oid: str, raw_changes: Any,
                     batch_id: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            order = self.orders.get(oid)
            if order is None:
                raise StoreError("ORDER_NOT_FOUND", "订单不存在: %s" % oid, 404,
                                 {"order_id": oid})
            if order.status != "active":
                raise StoreError(
                    "ORDER_NOT_ACTIVE",
                    "订单 %s 状态为 %s，不能再暂存" % (oid, order.status), 409,
                    {"order_id": oid, "status": order.status})

            if isinstance(raw_changes, dict):
                # Tolerate a {"x,y": grade} mapping form.
                if all(isinstance(k, str) and "," in k for k in raw_changes):
                    items = []
                    for key, val in raw_changes.items():
                        sx, sy = key.split(",", 1)
                        try:
                            items.append({"x": int(sx), "y": int(sy),
                                          "value": val})
                        except (TypeError, ValueError):
                            raise StoreError(
                                "BAD_BATCH",
                                "字典批次的键必须是 'x,y' 整数坐标: %r" % key,
                                400)
                    raw_changes = items
            if not isinstance(raw_changes, list):
                raise StoreError("BAD_BATCH",
                                  "changes 必须是非空数组", 400)
            if len(raw_changes) == 0:
                raise StoreError("EMPTY_BATCH",
                                 "暂存批次必须包含至少一条非空改动", 400)

            normalized: List[Dict[str, int]] = []
            seen = set()
            duplicates: List[Dict[str, int]] = []
            out_of_range: List[Dict[str, int]] = []
            for raw in raw_changes:
                try:
                    x, y, v = self.parse_change(raw)
                except StoreError as exc:
                    if exc.code == "OUT_OF_RANGE":
                        out_of_range.extend(exc.details.get("out_of_range", []))
                        continue
                    raise
                key = (x, y)
                if key in seen:
                    duplicates.append({"x": x, "y": y})
                seen.add(key)
                normalized.append({"x": x, "y": y, "v": v})

            if out_of_range:
                raise StoreError(
                    "OUT_OF_RANGE",
                    "批次包含越界坐标，整批拒收（共 %d 个）"
                    % len(out_of_range), 400,
                    {"out_of_range": out_of_range[:100],
                     "rejected_batch_size": len(raw_changes)})
            if duplicates:
                raise StoreError(
                    "DUPLICATE_COORDINATE",
                    "批内坐标重复，整批拒收（共 %d 个重复坐标）"
                    % len(duplicates), 400,
                    {"duplicates": duplicates[:100],
                     "duplicate_coordinates": duplicates[:100],
                     "rejected_batch_size": len(raw_changes)})

            bid = str(batch_id) if batch_id else None
            if bid and bid in order.batch_keys:
                return {
                    "ok": True, "idempotent": True, "order_id": oid,
                    "batch_id": bid, "accepted": 0,
                    "staged_count": len(order.staged),
                    "batch_count": order.batch_count,
                    "order": order.summary(),
                }

            self._commit("stage", order_id=oid, changes=normalized, bid=bid)
            return {
                "ok": True, "idempotent": False, "order_id": oid,
                "batch_id": bid, "accepted": len(normalized),
                "staged_count": len(order.staged),
                "batch_count": order.batch_count,
                "order": order.summary(),
            }

    def void_order(self, oid: str) -> Dict[str, Any]:
        with self.lock:
            order = self.orders.get(oid)
            if order is None:
                raise StoreError("ORDER_NOT_FOUND", "订单不存在: %s" % oid, 404,
                                 {"order_id": oid})
            if order.status == "voided":
                return {"ok": True, "idempotent": True,
                        "order_id": oid, "id": oid,
                        "order": order.summary()}
            if order.status == "merged":
                raise StoreError("ORDER_MERGED",
                                 "订单 %s 已合入版号 %s，不能作废"
                                 % (oid, order.merged_version), 409,
                                 {"order_id": oid,
                                  "merged_version": order.merged_version})
            self._commit("void", order_id=oid)
            return {"ok": True, "idempotent": False,
                    "order_id": oid, "id": oid,
                    "order": order.summary()}

    def merge_order(self, oid: str) -> Dict[str, Any]:
        with self.lock:
            order = self.orders.get(oid)
            if order is None:
                raise StoreError("ORDER_NOT_FOUND", "订单不存在: %s" % oid, 404,
                                 {"order_id": oid})

            # Idempotent re-submission of a confirmed merge returns the
            # original assigned version and never bumps the version again.
            if order.status == "merged":
                return {
                    "ok": True, "idempotent": True, "already_merged": True,
                    "order_id": oid, "status": "merged",
                    "version": order.merged_version,
                    "merged_version": order.merged_version,
                }
            if order.status == "voided":
                raise StoreError("ORDER_VOIDED",
                                 "订单 %s 已作废，不能合入" % oid, 409,
                                 {"order_id": oid, "status": "voided"})

            if not order.staged:
                raise StoreError("EMPTY_ORDER",
                                 "空单（没有任何暂存改动）拒合: %s" % oid, 409,
                                 {"order_id": oid, "base_version":
                                  order.base_version})

            conflicts: List[Dict[str, Any]] = []
            for idx in order.staged:
                last_ver = self.coord_ver[idx]
                if last_ver > order.base_version:
                    x = idx % GRID_SIZE
                    y = idx // GRID_SIZE
                    conflicts.append({
                        "x": x, "y": y,
                        "version": last_ver,
                        "last_version": last_ver,
                        "last_modified_version": last_ver,
                        "last_order_id": self.coord_order[idx],
                    })
            if conflicts:
                conflicts.sort(key=lambda c: (c["y"], c["x"]))
                raise StoreError(
                    "MERGE_CONFLICT",
                    "订单 %s 基线（版号 %s）之后，有他单改过本单的 %d 个坐标，"
                    "整单拒合；底图未变，该单仍可查询或作废"
                    % (oid, order.base_version, len(conflicts)), 409,
                    {
                        "order_id": oid,
                        "base_version": order.base_version,
                        "current_version": self.version,
                        "conflict_count": len(conflicts),
                        "conflicts": conflicts,
                        "conflict_coordinates": [
                            {"x": c["x"], "y": c["y"]} for c in conflicts],
                    })

            new_version = self.version + 1
            changes = [
                {"x": idx % GRID_SIZE, "y": idx // GRID_SIZE,
                 "v": order.staged[idx]}
                for idx in sorted(order.staged)
            ]
            # Retention frame first (fsynced), then the WAL merge event.
            # Crash between them leaves one orphan archive frame; recovery
            # ignores frames whose version is ahead of the committed state.
            new_grid = bytearray(self.grid)
            for ch in changes:
                new_grid[cell_index(ch["x"], ch["y"])] = ch["v"]
            self._archive_append_locked(new_version, bytes(new_grid))
            self._commit("merge", order_id=oid, version=new_version,
                         changes=changes)
            return {
                "ok": True, "idempotent": False,
                "order_id": oid, "status": "merged",
                "version": new_version,
                "merged_version": new_version,
                "applied_coordinates": len(changes),
            }

    # ------------------------------------------------------------------
    # TIFF 6.0 scanner-package intake (multi-page, IFD order, bounded RAM)
    # ------------------------------------------------------------------

    def stage_tiff_scan(self, oid: str, tiff_fh: Any,
                        decompress_cap: Optional[int]
                        ) -> Dict[str, Any]:
        """Validate+overlay a multi-page TIFF scan package onto an order.

        The whole package is one atomic staging operation: on any TIFF
        violation the caller's temporary overlay is discarded, so neither the
        order's prior staging nor the base map changes. Pixel 0 means
        "not measured" and is skipped; 1..255 overwrite per cell, in IFD
        order, across pages and earlier staging. A package where every page
        is all-zero is rejected.
        """
        with self.lock:
            order = self.orders.get(oid)
            if order is None:
                raise StoreError("ORDER_NOT_FOUND", "订单不存在: %s" % oid, 404,
                                 {"order_id": oid})
            if order.status != "active":
                raise StoreError(
                    "ORDER_NOT_ACTIVE",
                    "订单 %s 状态为 %s，不能再接收扫描包"
                    % (oid, order.status), 409,
                    {"order_id": oid, "status": order.status})

            # Sparse overlay built on a copy; only committed on full success.
            overlay: Dict[int, int] = dict(order.staged)
            before_count = len(order.staged)
            try:
                summary = parse_multipage_tiff(
                    tiff_fh, overlay, decompress_cap)
            except TiffError as exc:
                raise StoreError(
                    exc.code, exc.message, 400,
                    {"order_id": oid, **exc.details})

            # All-zero package: no page carried any measured grade.
            if not overlay:
                raise StoreError(
                    "TIFF_ALL_ZERO",
                    "扫描包全部页面均为 0（未测），整件拒收；原暂存不变",
                    400, {"order_id": oid, "pages": summary["pages"],
                          "page": 0, "offset": 0})

            # Persist as one atomic "stage" WAL event of the touched cells.
            changes = [
                {"x": idx % GRID_SIZE, "y": idx // GRID_SIZE, "v": val}
                for idx, val in sorted(overlay.items())
            ]
            self._commit("stage", order_id=oid, changes=changes, bid=None,
                         source="tiff", pages=summary["pages"])
            return {
                "ok": True, "idempotent": False, "order_id": oid,
                "source": "tiff",
                "pages": summary["pages"],
                "pages_with_grades": summary["pages_with_grades"],
                "endian": summary["endian"],
                "compression": summary["compression"],
                "decompressed_bytes": summary["decompressed_bytes"],
                "accepted": len(overlay),
                "new_cells": len(overlay) - before_count,
                "staged_count": len(order.staged),
                "batch_count": order.batch_count,
                "order": order.summary(),
            }

    # ------------------------------------------------------------------
    # Retention water mark + historical PackBits downloads
    # ------------------------------------------------------------------

    def retention_status(self) -> Dict[str, Any]:
        with self.lock:
            doc = {"ok": True}
            doc.update(self._retention_snapshot_locked())
            doc["leases"] = [
                {"lease_id": lid, "from_version": l["from_version"],
                 "to_version": l["to_version"], "pages": l["pages"]}
                for lid, l in sorted(self.leases.items())
            ]
            return doc

    def set_water_mark(self, mark: Any) -> Dict[str, Any]:
        """Raise the retention floor monotonically (never downwards)."""
        if isinstance(mark, bool) or not isinstance(mark, int):
            if isinstance(mark, float) and mark.is_integer():
                mark = int(mark)
            else:
                raise StoreError("BAD_WATER_MARK",
                                 "水位版号必须是整数", 400, {"value": mark})
        if mark < 0:
            raise StoreError("BAD_WATER_MARK",
                             "水位版号不能为负: %d" % mark, 400,
                             {"value": mark})
        with self.lock:
            if mark > self.version:
                raise StoreError(
                    "WATER_MARK_AHEAD",
                    "水位不能高于当前版号 %d，请求 %d"
                    % (self.version, mark), 400,
                    {"current_version": self.version, "requested": mark})
            if mark < self.water_mark:
                raise StoreError(
                    "WATER_MARK_REGRESSION",
                    "水位只能单调上调：当前 %d，请求 %d"
                    % (self.water_mark, mark), 409,
                    {"water_mark": self.water_mark, "requested": mark})
            if mark == self.water_mark:
                doc = {"ok": True, "idempotent": True}
                doc.update(self._retention_snapshot_locked())
                return doc
            self._commit("water", water_mark=mark)
            doc = {"ok": True, "idempotent": False}
            doc.update(self._retention_snapshot_locked())
            return doc

    def begin_retrieval(self, from_version: Any, to_version: Any
                        ) -> Dict[str, Any]:
        """Validate a closed version interval and pin a download lease.

        Returns everything the HTTP layer needs to stream the multi-page
        PackBits TIFF without holding the state lock during transmission.
        """
        def as_int(v: Any, name: str) -> int:
            if isinstance(v, bool):
                raise StoreError("BAD_VERSION",
                                 "%s 必须是整数" % name, 400)
            try:
                if isinstance(v, float):
                    if not v.is_integer():
                        raise ValueError
                    return int(v)
                return int(v)
            except (TypeError, ValueError):
                raise StoreError("BAD_VERSION",
                                 "%s 必须是整数" % name, 400)

        v_from = as_int(from_version, "from_version")
        v_to = as_int(to_version, "to_version")
        with self.lock:
            if v_from > v_to:
                v_from, v_to = v_to, v_from
            if v_from < 0 or v_to > self.version:
                raise StoreError(
                    "VERSION_OUT_OF_RANGE",
                    "版号区间 [%d,%d] 越界，可用 0..%d"
                    % (v_from, v_to, self.version), 400,
                    {"from_version": v_from, "to_version": v_to,
                     "current_version": self.version})
            versions = list(range(v_from, v_to + 1))
            purged = [v for v in versions
                      if str(v) not in self.archive_index]
            if purged:
                raise StoreError(
                    "VERSION_PURGED",
                    "版号 %s 已清退，无法下载（当前留存下限 %d）"
                    % (",".join(str(v) for v in purged[:20]),
                       self._retention_floor_locked()), 410,
                    {"purged_versions": purged[:100],
                     "water_mark": self.water_mark,
                     "retained_versions":
                         sorted(int(k) for k in self.archive_index)})
            self.lease_seq += 1
            lease_id = "D-%06d" % self.lease_seq
            self.leases[lease_id] = {
                "lease_id": lease_id,
                "from_version": v_from, "to_version": v_to,
                "pages": len(versions), "created_at": now_ms(),
            }
            return {
                "ok": True, "lease_id": lease_id,
                "from_version": v_from, "to_version": v_to,
                "versions": versions,
                "archive_path": self.archive_path,
                "active_download_count": len(self.leases),
            }

    def lease_entries_locked(self, lease_id: str) -> List[Dict[str, Any]]:
        """Resolve a live lease's versions against the current archive index.

        Compaction may rewrite frame offsets while a download is streaming;
        the version->frame mapping stays valid, so entries are looked up
        afresh at transmission time.
        """
        lease = self.leases.get(lease_id)
        if lease is None:
            raise StoreError("LEASE_NOT_FOUND",
                             "下载租约不存在或已结束: %s" % lease_id, 404,
                             {"lease_id": lease_id})
        versions = list(range(lease["from_version"],
                              lease["to_version"] + 1))
        return [self.archive_index[str(v)] for v in versions]

    def end_retrieval(self, lease_id: str) -> None:
        """Release a download lease so its pinned frames can be compacted."""
        with self.lock:
            self.leases.pop(lease_id, None)

    def close(self) -> None:
        if self._wal_fd is not None:
            try:
                os.close(self._wal_fd)
            except OSError:
                pass
            self._wal_fd = None
