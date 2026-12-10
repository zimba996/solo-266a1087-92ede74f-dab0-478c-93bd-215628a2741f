"""PackBits retention archive for historical base-map versions.

The archive (``archives.bin`` in the data volume) stores one self-describing
frame per retained base-map version::

    magic "GSBA" | version u32 | decoded_len u32 | payload_len u32
    | crc32(payload) u32 | PackBits payload (decodes to the 16 KiB grid)

Frames are append-only and fsynced before the corresponding WAL merge event is
acknowledged. A monotonic in-memory index (version -> frame location) makes
retrieval a single bounded pread per page; memory use is O(number of retained
versions) integers, independent of page payload size.

Compaction rewrites the file via temp-file + fsync + atomic rename, keeping
only versions >= the effective retention floor (the water mark, lowered while
download leases pin older versions). All copies are streamed in fixed chunks,
so rewriting never loads the archive into memory.
"""

from __future__ import annotations

import os
import struct
import zlib
from typing import Any, Dict, List, Optional, Tuple

try:  # package-style execution (python -m app.server)
    from .tiffio import CELLS, packbits_encode
except ImportError:  # script-style execution (python app/server.py)
    from tiffio import CELLS, packbits_encode  # type: ignore

ARCH_MAGIC = b"GSBA"
# magic(4s) + version(I) + decoded_len(I) + payload_len(I) + crc32(I)
ARCH_HEADER = struct.Struct(">4sIIII")
ARCH_HEADER_SIZE = ARCH_HEADER.size
COPY_CHUNK = 64 * 1024


class ArchiveError(Exception):
    """Raised on a corrupt archive frame; recovery falls back to truncation."""


def make_frame(version: int, decoded: bytes) -> Tuple[bytes, Dict[str, int]]:
    if len(decoded) != CELLS:
        raise ArchiveError("retention frame must decode to %d bytes" % CELLS)
    payload = packbits_encode(decoded)
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    header = ARCH_HEADER.pack(ARCH_MAGIC, int(version), len(decoded),
                              len(payload), crc)
    entry = {"version": int(version), "decoded_len": len(decoded),
             "payload_len": len(payload), "crc": crc}
    return header + payload, entry


def scan_archive(path: str) -> Tuple[Dict[int, Dict[str, int]], int, bool]:
    """Stream-scan the archive.

    Returns ``(index, valid_end, corrupted)``. ``index[version]`` records the
    frame offset/sizes/crc; ``valid_end`` is the byte length of the intact
    prefix (frames after a torn/corrupt one are ignored); ``corrupted`` flags
    that a damaged tail was found (the caller truncates it on recovery).
    """
    index: Dict[int, Dict[str, int]] = {}
    if not os.path.isfile(path):
        return index, 0, False
    file_size = os.path.getsize(path)
    corrupted = False
    offset = 0
    with open(path, "rb") as fh:
        while offset < file_size:
            if file_size - offset < ARCH_HEADER_SIZE:
                corrupted = True
                break
            head = fh.read(ARCH_HEADER_SIZE)
            magic, version, decoded_len, payload_len, crc = \
                ARCH_HEADER.unpack(head)
            if magic != ARCH_MAGIC or payload_len <= 0 or \
                    payload_len > 4 * CELLS or decoded_len != CELLS:
                corrupted = True
                break
            end = offset + ARCH_HEADER_SIZE + payload_len
            if end > file_size:
                corrupted = True
                break
            # CRC check streamed in chunks without loading the payload.
            calc = 0
            remaining = payload_len
            while remaining:
                chunk = fh.read(min(COPY_CHUNK, remaining))
                if not chunk:
                    corrupted = True
                    break
                calc = zlib.crc32(chunk, calc)
                remaining -= len(chunk)
            if corrupted or (calc & 0xFFFFFFFF) != crc:
                corrupted = True
                break
            # First writer wins: duplicate frames (replayed/self-healed merge)
            # keep the earliest offset; compaction dedupes eventually.
            if version not in index:
                index[version] = {
                    "version": version, "offset": offset,
                    "decoded_len": decoded_len,
                    "payload_len": payload_len, "crc": crc,
                }
            offset = end
    return index, offset, corrupted


def truncate_archive(path: str, valid_end: int) -> None:
    try:
        fd = os.open(path, os.O_RDWR)
        try:
            os.ftruncate(fd, valid_end)
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def append_frame(path: str, version: int, decoded: bytes) -> Dict[str, int]:
    """Append+fsync one retention frame; return its index entry."""
    frame, entry = make_frame(version, decoded)
    offset = os.path.getsize(path) if os.path.isfile(path) else 0
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        view = memoryview(frame)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write to retention archive")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    entry["offset"] = offset
    return entry


def rewrite_keeping(path: str, keep_versions: List[int],
                    index: Dict[int, Dict[str, int]]) -> Dict[int, Dict[str, int]]:
    """Stream-rewrite the archive keeping only ``keep_versions`` (ascending).

    Temp file -> fsync -> atomic rename -> directory fsync. Returns the new
    index. Bounded memory: only ``COPY_CHUNK`` bytes plus one frame header.
    """
    tmp_path = path + ".tmp"
    keep = sorted(keep_versions)
    new_index: Dict[int, Dict[str, int]] = {}
    if os.path.isfile(tmp_path):
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    out_fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with open(path, "rb") as src:
            new_offset = 0
            for version in keep:
                ent = index[version]
                src.seek(ent["offset"])
                frame_size = ARCH_HEADER_SIZE + ent["payload_len"]
                remaining = frame_size
                while remaining:
                    chunk = src.read(min(COPY_CHUNK, remaining))
                    if not chunk:
                        raise ArchiveError("unexpected EOF rewriting archive")
                    view = memoryview(chunk)
                    while view:
                        written = os.write(out_fd, view)
                        if written <= 0:
                            raise OSError("short write to archive tmp")
                        view = view[written:]
                    remaining -= len(chunk)
                new_index[version] = dict(ent)
                new_index[version]["offset"] = new_offset
                new_offset += frame_size
        os.fsync(out_fd)
    finally:
        os.close(out_fd)
    os.replace(tmp_path, path)
    _fsync_dir(os.path.dirname(path))
    return new_index


def read_payload(path: str, entry: Dict[str, int]) -> bytes:
    """Read exactly one frame payload and verify its CRC (bounded allocation)."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.lseek(fd, entry["offset"] + ARCH_HEADER_SIZE, os.SEEK_SET)
        payload = b""
        remaining = entry["payload_len"]
        while remaining:
            chunk = os.read(fd, min(COPY_CHUNK, remaining))
            if not chunk:
                raise ArchiveError("unexpected EOF reading archive frame")
            payload += chunk
            remaining -= len(chunk)
    finally:
        os.close(fd)
    if (zlib.crc32(payload) & 0xFFFFFFFF) != entry["crc"]:
        raise ArchiveError("retention frame CRC mismatch for version %s"
                           % entry["version"])
    return payload


def open_pread_fd(path: str) -> int:
    return os.open(path, os.O_RDONLY)


def pread_chunk(fd: int, size: int, absolute_offset: int) -> bytes:
    """One bounded pread used by the streaming download path."""
    # os.pread(fd, nbytes, offset) returns up to ``nbytes`` fresh bytes.
    out = bytearray()
    remaining = size
    while remaining:
        chunk = os.pread(fd, remaining, absolute_offset)
        if not chunk:
            raise ArchiveError("unexpected EOF streaming archive frame")
        out += chunk
        got = len(chunk)
        remaining -= got
        absolute_offset += got
    return bytes(out)


def _fsync_dir(directory: str) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
