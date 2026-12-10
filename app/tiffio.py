"""Multi-page TIFF 6.0 scanner-package codec (stdlib only, bounded memory).

Hand-off format from the inspection/sorting machine:

* 8-bit grayscale, exactly 128x128 pixels per page, one channel
  (SamplesPerPixel == 1), photometric min-is-black (0) or min-is-white (1);
* byte order II (little endian) or MM (big endian);
* one IFD per page, IFDs linked by their next-IFD pointer;
* compression 1 (raw) or 32773 (PackBits);
* pixel values 0..255 are wafer grade codes; 0 means "not measured" and is
  skipped while overlaying a page, 1..255 overwrite the staged cell.

The parser works on a seekable binary file using absolute ``os.pread`` style
reads with a tiny reusable buffer, so extra memory does NOT grow with the page
count: only one 128x128 page buffer (16 KiB), one strip at a time, plus the
caller's sparse staged-cell mapping are ever resident.

Every validation failure reports the zero-based page number and the absolute
byte position of the offending structure (``page`` / ``offset`` details).
"""

from __future__ import annotations

import os
import struct
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Tuple

GRID = 128
CELLS = GRID * GRID                      # 16384 pixels per page
MAX_VERSION = 255

# TIFF tags required by the hand-off specification.
TAG_IMAGE_WIDTH = 256
TAG_IMAGE_LENGTH = 257
TAG_BITS_PER_SAMPLE = 258
TAG_COMPRESSION = 259
TAG_PHOTOMETRIC = 262
TAG_STRIP_OFFSETS = 273
TAG_SAMPLES_PER_PIXEL = 277
TAG_ROWS_PER_STRIP = 278
TAG_STRIP_BYTE_COUNTS = 279

REQUIRED_TAGS = (
    TAG_IMAGE_WIDTH, TAG_IMAGE_LENGTH, TAG_BITS_PER_SAMPLE, TAG_COMPRESSION,
    TAG_PHOTOMETRIC, TAG_STRIP_OFFSETS, TAG_SAMPLES_PER_PIXEL,
    TAG_ROWS_PER_STRIP, TAG_STRIP_BYTE_COUNTS,
)

# TIFF type sizes (only the types our tags may legitimately use).
TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4}
TYPE_ASCII = 2
TYPE_SHORT = 3
TYPE_LONG = 4

COMPRESSION_NONE = 1
COMPRESSION_PACKBITS = 32773
SUPPORTED_COMPRESSIONS = (COMPRESSION_NONE, COMPRESSION_PACKBITS)


class TiffError(Exception):
    """A spec/IO/decode violation. Carries zero-based page + byte offset."""

    def __init__(self, code: str, message: str, page: int = 0,
                 offset: int = 0, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.page = int(page)
        self.offset = int(offset)
        self.details = dict(details or {})
        self.details.update({"page": self.page, "offset": self.offset})


# --------------------------------------------------------------------------
# PackBits (Apple / TIFF PackBits, section 9 of the TIFF6 spec)
# --------------------------------------------------------------------------

def packbits_encode(data: bytes) -> bytes:
    """Encode ``data`` into TIFF PackBits runs."""
    out = bytearray()
    n = len(data)
    i = 0
    while i < n:
        # Find a literal run (stops at a repeat of length >= 3).
        j = i
        while j < n:
            if j + 2 < n and data[j] == data[j + 1] == data[j + 2]:
                break
            j += 1
        # Emit literal chunks of at most 128 bytes.
        lit = i
        while lit < j:
            chunk = min(128, j - lit)
            out.append(chunk - 1)          # n: literal length = n+1
            out += data[lit:lit + chunk]
            lit += chunk
        if j >= n:
            break
        # Repeat run: count equal bytes (max 128).
        k = j + 2
        while k < n and data[k] == data[j] and (k - j) < 128:
            k += 1
        run_len = k - j                    # 3..128
        out.append(257 - run_len)          # -127..-1 as a signed count
        out.append(data[j])
        i = k
    return bytes(out)


def _emit_run(output: bytearray, value: int, count: int,
              produced: List[int], cap: int, page: int) -> None:
    total = produced[0] + count
    if cap is not None and total > cap:
        raise TiffError(
            "TIFF_DECOMPRESS_LIMIT",
            "解压字节将超过上限 %d（已产出 %d，本行程再产出 %d）"
            % (cap, produced[0], count), page=page)
    output.extend(bytes((value,)) * count)
    produced[0] = total


def packbits_decode_into(buf: bytearray, compressed: bytes,
                         expected: int, cap: Optional[int],
                         page: int, strip_offset: int) -> int:
    """Decode one PackBits strip into ``buf`` (appended). Return output length.

    Raises on malformed runs, length mismatch against ``expected``, or when
    the decompressed size would exceed ``cap`` bytes.
    """
    start_len = len(buf)
    produced = [0]
    i = 0
    n = len(compressed)
    while i < n:
        n_byte = compressed[i]
        pos = strip_offset + i
        i += 1
        if n_byte < 128:                    # literal run, n+1 bytes follow
            count = n_byte + 1
            if i + count > n:
                raise TiffError(
                    "TIFF_PACKBITS_TRUNCATED",
                    "PackBits 字面值行程在字节 %d 处越界截断（需要 %d B，"
                    "仅剩 %d B）" % (pos, count, n - i),
                    page=page, offset=pos)
            if cap is not None and produced[0] + count > cap:
                raise TiffError(
                    "TIFF_DECOMPRESS_LIMIT",
                    "解压字节将超过上限 %d（已产出 %d，本行程再产出 %d）"
                    % (cap, produced[0], count), page=page, offset=pos)
            buf.extend(compressed[i:i + count])
            produced[0] += count
            i += count
        elif n_byte > 128:                  # repeat run, 257-n copies of 1 byte
            count = 257 - n_byte
            if i >= n:
                raise TiffError(
                    "TIFF_PACKBITS_TRUNCATED",
                    "PackBits 重复行程在字节 %d 处缺少数据字节" % pos,
                    page=page, offset=pos)
            _emit_run(buf, compressed[i], count, produced, cap, page)
            i += 1
        # n == 128 is a no-op per the TIFF spec.
    got = len(buf) - start_len
    if got != expected:
        raise TiffError(
            "TIFF_STRIP_LENGTH_MISMATCH",
            "条带解压长度失配：期望 %d B，实得 %d B" % (expected, got),
            page=page, offset=strip_offset)
    return got


# --------------------------------------------------------------------------
# Low level seekable reader
# --------------------------------------------------------------------------

class _Reader:
    """Absolute-offset reads over a seekable file, never growing memory."""

    def __init__(self, fh: BinaryIO, page: int):
        self.fh = fh
        self.page = page
        self._chunk = bytearray(64 * 1024)

    def read_at(self, size: int, offset: int) -> bytes:
        if hasattr(self.fh, "pread"):
            # os.pread(fd, nbytes, offset) -> up to nbytes fresh bytes.
            out = bytearray()
            remaining = size
            cur = offset
            while remaining:
                chunk = self.fh.pread(remaining, cur)
                if not chunk:
                    break
                out += chunk
                cur += len(chunk)
                remaining -= len(chunk)
            got = len(out)
            if got != size:
                raise TiffError(
                    "TIFF_TRUNCATED",
                    "文件在字节 %d 处越界截断（需读取 %d B，实得 %d B）"
                    % (offset, size, got), page=self.page, offset=offset)
            return bytes(out)
        # Fallback for file objects without pread (seek + bounded read).
        view = bytearray(size)
        got = self._seek_read(memoryview(view), offset)
        if got != size:
            raise TiffError(
                "TIFF_TRUNCATED",
                "文件在字节 %d 处越界截断（需读取 %d B，实得 %d B）"
                % (offset, size, got), page=self.page, offset=offset)
        return bytes(view)

    def _seek_read(self, view: memoryview, offset: int) -> int:
        self.fh.seek(offset)
        read = 0
        while read < len(view):
            chunk = self.fh.readinto(view[read:])
            if not chunk:
                break
            read += chunk
        return read


def _entry_value(reader: _Reader, typ: int, count: int, value_bytes: bytes,
                 endian: str, offset: int) -> List[int]:
    if typ not in TYPE_SIZE:
        raise TiffError("TIFF_BAD_SPEC",
                        "不支持的 TIFF 字段类型 %d" % typ,
                        page=reader.page, offset=offset)
    if count < 1:
        raise TiffError("TIFF_BAD_SPEC", "字段计数必须 >= 1",
                        page=reader.page, offset=offset)
    if typ == TYPE_ASCII:
        # ASCII fields (e.g. the retrieval software tag) are informational;
        # return a single sentinel so the tag is recognized without parsing.
        return [0]
    inline_size = TYPE_SIZE[typ] * count
    if inline_size <= 4:
        # Inline values occupy the 4-byte value field. Little-endian stores
        # them in the low (first) bytes; big-endian left-justifies them in
        # the high (last) bytes. Decode from the appropriate edge.
        if endian == "<":
            raw = value_bytes[:inline_size]
        else:
            raw = value_bytes[4 - inline_size:4]
    else:
        ptr = struct.unpack(endian + "I", value_bytes[:4])[0]
        raw = reader.read_at(inline_size, ptr)
    fmt_char = {1: "B", 3: "H", 4: "I"}[typ]
    return list(struct.unpack(endian + fmt_char * count, raw))


def _scalar(tags: Dict[int, Tuple[int, int, List[int]]], tag: int,
            page: int, ifd_offset: int) -> int:
    if tag not in tags:
        raise TiffError("TIFF_BAD_SPEC",
                        "缺少必需 IFD 标签 %d" % tag,
                        page=page, offset=ifd_offset)
    typ, _count, values = tags[tag]
    if _count != 1:
        raise TiffError("TIFF_BAD_SPEC",
                        "标签 %d 必须是单值，实际计数 %d" % (tag, _count),
                        page=page)
    return values[0]


# --------------------------------------------------------------------------
# Public parser
# --------------------------------------------------------------------------

def parse_multipage_tiff(fh: BinaryIO,
                         staged: Dict[int, int],
                         decompress_cap: Optional[int] = None
                         ) -> Dict[str, Any]:
    """Parse a multi-page 128x128 grayscale TIFF and overlay it onto ``staged``.

    ``staged`` maps cell index (``y*128+x``) -> grade code and is updated in
    place; pages are applied strictly in IFD order. A pixel of 0 means
    "not measured" and is skipped; 1..255 overwrites the staged value
    (including values staged by earlier pages of the same package).

    Returns a summary dict. Raises :class:`TiffError` on every violation; in
    that case ``staged`` may contain partial overlays of pages processed
    before the bad page, so the caller must discard its own copy to keep the
    whole-package rejection atomic.
    """
    fh.seek(0, os.SEEK_END)
    file_size = fh.tell()

    if hasattr(fh, "pread"):
        header = fh.pread(8, 0)
    else:
        header = _simple_read(fh, 0, 8)
    if len(header) < 8:
        raise TiffError("TIFF_BAD_HEADER",
                        "文件头不足 8 字节（实得 %d）" % len(header),
                        page=0, offset=0)
    bo = header[:2]
    if bo == b"II":
        endian = "<"
        magic = 42
    elif bo == b"MM":
        endian = ">"
        magic = 0x2A
    else:
        raise TiffError("TIFF_BAD_HEADER",
                        "字节序标记必须是 II 或 MM，实得 %r" % bo[:2],
                        page=0, offset=0)
    if struct.unpack(endian + "H", header[2:4])[0] != magic:
        raise TiffError("TIFF_BAD_HEADER",
                        "TIFF 魔数必须是 42，字节 %d 处不匹配" % 2,
                        page=0, offset=2)
    first_ifd = struct.unpack(endian + "I", header[4:8])[0]
    if first_ifd == 0:
        raise TiffError("TIFF_NO_PAGES",
                        "扫描包不含任何 IFD/页面（首 IFD 指针为 0）",
                        page=0, offset=4)
    if first_ifd < 8 or first_ifd >= file_size:
        raise TiffError("TIFF_BAD_HEADER",
                        "首个 IFD 偏移 %d 越界（文件长度 %d）"
                        % (first_ifd, file_size), page=0, offset=4)

    page = 0
    ifd_offset = first_ifd
    seen_ifds: set = set()
    pages_nonzero = 0
    total_decompressed = 0

    while ifd_offset:
        if ifd_offset in seen_ifds:
            raise TiffError("TIFF_IFD_CYCLE",
                            "IFD 成环：页 %d 的 IFD 偏移 %d 已出现过"
                            % (page, ifd_offset),
                            page=page, offset=ifd_offset)
        seen_ifds.add(ifd_offset)
        if ifd_offset + 2 > file_size:
            raise TiffError("TIFF_TRUNCATED",
                            "页 %d 的 IFD 在字节 %d 处越界截断"
                            % (page, ifd_offset),
                            page=page, offset=ifd_offset)
        reader = _Reader(fh, page)
        count_raw = reader.read_at(2, ifd_offset)
        entry_count = struct.unpack(endian + "H", count_raw)[0]
        entries_start = ifd_offset + 2
        entries_end = entries_start + entry_count * 12
        # entries plus the 4-byte next-IFD pointer must fit the file.
        if entries_end + 4 > file_size:
            raise TiffError("TIFF_TRUNCATED",
                            "页 %d 的 %d 个 IFD 条目在字节 %d 处越界截断"
                            % (page, entry_count, entries_start),
                            page=page, offset=ifd_offset)

        tags: Dict[int, Tuple[int, int, List[int]]] = {}
        for e in range(entry_count):
            ent_off = entries_start + e * 12
            raw = reader.read_at(12, ent_off)
            tag, typ, cnt = struct.unpack(endian + "HHI", raw[:8])
            values = _entry_value(reader, typ, cnt, raw[8:], endian, ent_off)
            tags[tag] = (typ, cnt, values)

        missing = [t for t in REQUIRED_TAGS if t not in tags]
        if missing:
            raise TiffError("TIFF_BAD_SPEC",
                            "页 %d 缺少必需标签 %s"
                            % (page, ",".join(str(t) for t in missing)),
                            page=page, offset=ifd_offset,
                            details={"missing_tags": missing})

        width = _scalar(tags, TAG_IMAGE_WIDTH, page, ifd_offset)
        length = _scalar(tags, TAG_IMAGE_LENGTH, page, ifd_offset)
        bits = _scalar(tags, TAG_BITS_PER_SAMPLE, page, ifd_offset)
        compression = _scalar(tags, TAG_COMPRESSION, page, ifd_offset)
        photometric = _scalar(tags, TAG_PHOTOMETRIC, page, ifd_offset)
        spp = _scalar(tags, TAG_SAMPLES_PER_PIXEL, page, ifd_offset)
        rps = _scalar(tags, TAG_ROWS_PER_STRIP, page, ifd_offset)
        offsets = tags[TAG_STRIP_OFFSETS][2]
        byte_counts = tags[TAG_STRIP_BYTE_COUNTS][2]

        if width != GRID or length != GRID:
            raise TiffError(
                "TIFF_BAD_SPEC",
                "页 %d 尺寸必须是 %dx%d，实得 %dx%d"
                % (page, GRID, GRID, width, length),
                page=page, offset=ifd_offset,
                details={"width": width, "length": length})
        if bits != 8:
            raise TiffError("TIFF_BAD_SPEC",
                            "页 %d 必须是 8 位灰度，实得 BitsPerSample=%d"
                            % (page, bits), page=page, offset=ifd_offset)
        if spp != 1:
            raise TiffError("TIFF_BAD_SPEC",
                            "页 %d 必须单通道，实得 SamplesPerPixel=%d"
                            % (page, spp), page=page, offset=ifd_offset)
        if photometric not in (0, 1):
            raise TiffError(
                "TIFF_BAD_SPEC",
                "页 %d 光度解释必须是 0 或 1（灰度），实得 %d"
                % (page, photometric), page=page, offset=ifd_offset)
        if compression not in SUPPORTED_COMPRESSIONS:
            raise TiffError(
                "TIFF_BAD_COMPRESSION",
                "页 %d 压缩方式必须是 1 或 32773（PackBits），实得 %d"
                % (page, compression),
                page=page, offset=ifd_offset,
                details={"compression": compression})
        if rps not in (GRID, 0xFFFFFFFF) or len(offsets) != len(byte_counts):
            raise TiffError(
                "TIFF_BAD_SPEC",
                "页 %d 条带布局不符（RowsPerStrip=%d，偏移数=%d，字节计数=%d）"
                % (page, rps, len(offsets), len(byte_counts)),
                page=page, offset=ifd_offset)

        # One strip per 128-row page, exactly 16384 decoded pixels.
        if len(offsets) != 1:
            raise TiffError(
                "TIFF_BAD_SPEC",
                "页 %d 每页必须恰好 1 个条带，实得 %d 个"
                % (page, len(offsets)), page=page, offset=ifd_offset)
        strip_off, strip_bytes = offsets[0], byte_counts[0]
        if strip_off < 8 or strip_bytes < 0 or \
                strip_off + strip_bytes > file_size:
            raise TiffError(
                "TIFF_TRUNCATED",
                "页 %d 条带区间 [%d,+%d) 越界（文件长度 %d）"
                % (page, strip_off, strip_bytes, file_size),
                page=page, offset=strip_off)

        page_buf = bytearray()
        if compression == COMPRESSION_NONE:
            if strip_bytes != CELLS:
                raise TiffError(
                    "TIFF_STRIP_LENGTH_MISMATCH",
                    "页 %d 原始条带长度必须为 %d B，实得 %d B"
                    % (page, CELLS, strip_bytes),
                    page=page, offset=strip_off)
            if decompress_cap is not None and \
                    total_decompressed + CELLS > decompress_cap:
                raise TiffError(
                    "TIFF_DECOMPRESS_LIMIT",
                    "解压字节将超过上限 %d（页 %d 需再产出 %d B）"
                    % (decompress_cap, page, CELLS),
                    page=page, offset=strip_off)
            page_buf.extend(reader.read_at(strip_bytes, strip_off))
        else:
            compressed = reader.read_at(strip_bytes, strip_off)
            packbits_decode_into(page_buf, compressed, CELLS,
                                 decompress_cap and
                                 decompress_cap - total_decompressed,
                                 page, strip_off)
        total_decompressed += len(page_buf)

        page_nonzero = 0
        for idx, value in enumerate(page_buf):
            if value:
                staged[idx] = value
                page_nonzero += 1
        pages_nonzero += 1 if page_nonzero else 0

        next_raw = reader.read_at(4, entries_end)
        next_ifd = struct.unpack(endian + "I", next_raw)[0]
        if next_ifd and (next_ifd < 8 or next_ifd >= file_size):
            raise TiffError("TIFF_TRUNCATED",
                            "页 %d 的下一 IFD 偏移 %d 越界（文件长度 %d）"
                            % (page, next_ifd, file_size),
                            page=page, offset=entries_end)
        page += 1
        ifd_offset = next_ifd

    if page == 0:
        raise TiffError("TIFF_NO_PAGES", "扫描包不含任何 IFD/页面",
                        page=0, offset=first_ifd)

    return {
        "pages": page,
        "pages_with_grades": pages_nonzero,
        "decompressed_bytes": total_decompressed,
        "endian": "II" if endian == "<" else "MM",
        "compression": compression,
        "touched_cells": len(staged),
    }


def _simple_read(fh: BinaryIO, offset: int, size: int) -> bytes:
    fh.seek(offset)
    chunks = []
    remaining = size
    while remaining:
        chunk = fh.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


# --------------------------------------------------------------------------
# Multi-page PackBits TIFF builder (streaming, interleaved IFD+strip layout)
# --------------------------------------------------------------------------

# Interleaved layout keeps the header O(1) regardless of page count:
#   header(8) ; per page: IFD(126) then PackBits strip(padded)
IFD_ENTRY_COUNT = 10
IFD_SIZE = 2 + IFD_ENTRY_COUNT * 12 + 4      # 126 bytes


def _ifd_entry(tag: int, typ: int, count: int, value: int,
               endian: str) -> bytes:
    return struct.pack(endian + "HHII", tag, typ, count, value)


def build_retrieval_header(versions: List[int],
                           packed_sizes: List[int],
                           little_endian: bool = True
                           ) -> Tuple[bytes, List[Tuple[int, int, int]]]:
    """Build IFD headers for an interleaved multi-page PackBits TIFF.

    The returned ``header`` contains only the 8-byte TIFF header and the IFD
    blocks (no strip pixels). Strip payloads are streamed separately by the
    caller, alternating IFD-block -> archived-PackBits-strip so the whole
    archive is never resident.

    Layout per page (16-bit aligned)::

        IFD(126 B) | PackBits strip(packed_size, +1 pad when odd)

    Returns ``(header_bytes, layout)`` where ``layout[i]`` is
    ``(ifd_offset, strip_offset, strip_bytes)`` for page ``i``.
    """
    endian = "<" if little_endian else ">"
    n = len(packed_sizes)

    # First pass: compute absolute offsets for every IFD and strip.
    layout: List[Tuple[int, int, int]] = []
    cursor = 8
    for size in packed_sizes:
        ifd_offset = cursor
        strip_offset = ifd_offset + IFD_SIZE
        layout.append((ifd_offset, strip_offset, size))
        cursor = strip_offset + size
        if size % 2:
            cursor += 1                      # word-align the next IFD

    out = bytearray()
    out += b"II" if little_endian else b"MM"
    out += struct.pack(endian + "H", 42)
    out += struct.pack(endian + "I", layout[0][0])

    for i, (ifd_offset, strip_offset, strip_bytes) in enumerate(layout):
        out += struct.pack(endian + "H", IFD_ENTRY_COUNT)
        out += _ifd_entry(TAG_IMAGE_WIDTH, TYPE_SHORT, 1, GRID, endian)
        out += _ifd_entry(TAG_IMAGE_LENGTH, TYPE_SHORT, 1, GRID, endian)
        out += _ifd_entry(TAG_BITS_PER_SAMPLE, TYPE_SHORT, 1, 8, endian)
        out += _ifd_entry(TAG_COMPRESSION, TYPE_SHORT, 1,
                          COMPRESSION_PACKBITS, endian)
        out += _ifd_entry(TAG_PHOTOMETRIC, TYPE_SHORT, 1, 1, endian)
        out += _ifd_entry(TAG_STRIP_OFFSETS, TYPE_LONG, 1,
                          strip_offset, endian)
        out += _ifd_entry(TAG_SAMPLES_PER_PIXEL, TYPE_SHORT, 1, 1, endian)
        out += _ifd_entry(TAG_ROWS_PER_STRIP, TYPE_SHORT, 1, GRID, endian)
        out += _ifd_entry(TAG_STRIP_BYTE_COUNTS, TYPE_LONG, 1,
                          strip_bytes, endian)
        # Software tag (305), inline ASCII label "Rv<version>" + NUL (<=4 B).
        sw = ("Rv%d" % versions[i]).encode("ascii") + b"\0"
        if len(sw) > 4:  # pragma: no cover - labels here are always short
            raise ValueError("retrieval software tag too long")
        inline = sw + b"\0" * (4 - len(sw))
        out += struct.pack(
            endian + "HHII", 305, 2, len(sw),
            struct.unpack(endian + "I", inline)[0])
        next_ifd = 0 if i == n - 1 else layout[i + 1][0]
        out += struct.pack(endian + "I", next_ifd)
    return bytes(out), layout


def retrieval_total_size(packed_sizes: List[int]) -> int:
    """Total on-the-wire TIFF size for the given strip payload lengths."""
    total = 8 + IFD_SIZE * len(packed_sizes)
    for size in packed_sizes:
        total += size + (size % 2)
    return total
