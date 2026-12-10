"""TIFF 6.0 multi-page fixtures for the scanner-package tests.

Builds spec-conformant (and deliberately malformed) multi-page 128x128
8-bit grayscale TIFFs with compression 1 (raw) or 32773 (PackBits), in II or
MM byte order, using only the standard library.
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import APP_DIR  # noqa: E402
sys.path.insert(0, APP_DIR)
from tiffio import (  # noqa: E402
    GRID, CELLS, COMPRESSION_NONE, COMPRESSION_PACKBITS, packbits_encode,
)

TAG_W, TAG_L, TAG_BPS, TAG_COMP, TAG_PHOTO, TAG_OFF, TAG_SPP, TAG_RPS, \
    TAG_BC = (256, 257, 258, 259, 262, 273, 277, 278, 279)


def _entry(tag, typ, count, value, endian):
    # inline values only (all our scalars fit in 4 bytes)
    return struct.pack(endian + "HHII", tag, typ, count, value)


def build_tiff(pages, compression=COMPRESSION_PACKBITS, little_endian=True,
               photometric=1, width=GRID, length=GRID, bits=8, spp=1,
               rps=GRID):
    """Build a multi-page TIFF. ``pages`` is a list of 16384-byte grids."""
    endian = "<" if little_endian else ">"
    out = bytearray()
    out += b"II" if little_endian else b"MM"
    out += struct.pack(endian + "H", 42)
    out += struct.pack(endian + "I", 8)          # first IFD

    n = len(pages)
    # Each page: 9 IFD entries -> IFD size 2 + 9*12 + 4 = 114 bytes.
    IFD = 2 + 9 * 12 + 4
    cursor = 8
    page_meta = []
    for i, grid in enumerate(pages):
        if compression == COMPRESSION_PACKBITS:
            payload = packbits_encode(bytes(grid))
        else:
            payload = bytes(grid)
        ifd_off = cursor
        strip_off = ifd_off + IFD
        page_meta.append((ifd_off, strip_off, len(payload)))
        cursor = strip_off + len(payload) + (len(payload) & 1)

    for i, grid in enumerate(pages):
        ifd_off, strip_off, strip_bytes = page_meta[i]
        payload = (packbits_encode(bytes(grid))
                   if compression == COMPRESSION_PACKBITS else bytes(grid))
        out += struct.pack(endian + "H", 9)
        out += _entry(TAG_W, 3, 1, width, endian)
        out += _entry(TAG_L, 3, 1, length, endian)
        out += _entry(TAG_BPS, 3, 1, bits, endian)
        out += _entry(TAG_COMP, 3, 1, compression, endian)
        out += _entry(TAG_PHOTO, 3, 1, photometric, endian)
        out += _entry(TAG_OFF, 4, 1, strip_off, endian)
        out += _entry(TAG_SPP, 3, 1, spp, endian)
        out += _entry(TAG_RPS, 3, 1, rps, endian)
        out += _entry(TAG_BC, 4, 1, strip_bytes, endian)
        next_ifd = 0 if i == n - 1 else page_meta[i + 1][0]
        out += struct.pack(endian + "I", next_ifd)
        out += payload
        if strip_bytes & 1:
            out += b"\0"
    return bytes(out)


def grid_with(pixels):
    """``pixels``: mapping (x, y) -> grade; everything else 0."""
    g = bytearray(CELLS)
    for (x, y), v in pixels.items():
        g[y * GRID + x] = v
    return bytes(g)


def corrupt_at(data, offset, new_bytes):
    data = bytearray(data)
    data[offset:offset + len(new_bytes)] = new_bytes
    return bytes(data)


def flip_ifd_chain_to_cycle(data, little_endian=True):
    """Point the last IFD's next-IFD pointer at the first IFD (cycle)."""
    endian = "<" if little_endian else ">"
    first_ifd = struct.unpack(endian + "I", data[4:8])[0]
    # Walk to the last IFD.
    off = first_ifd
    count = struct.unpack(endian + "H", data[off:off + 2])[0]
    next_ptr_off = off + 2 + count * 12
    next_off = struct.unpack(endian + "I",
                             data[next_ptr_off:next_ptr_off + 4])[0]
    while next_off:
        off = next_off
        count = struct.unpack(endian + "H", data[off:off + 2])[0]
        next_ptr_off = off + 2 + count * 12
        next_off = struct.unpack(endian + "I",
                                 data[next_ptr_off:next_ptr_off + 4])[0]
    out = bytearray(data)
    out[next_ptr_off:next_ptr_off + 4] = struct.pack(endian + "I", first_ifd)
    return bytes(out)


def write_tmp(data):
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".tif")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return path
