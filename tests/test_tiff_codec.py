"""TIFF 6.0 scanner-package codec tests: overlay rules + every rejection."""
import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import APP_DIR  # noqa: E402
sys.path.insert(0, APP_DIR)
from tiffio import (  # noqa: E402
    GRID, CELLS, COMPRESSION_NONE, COMPRESSION_PACKBITS,
    TiffError, parse_multipage_tiff, packbits_encode, packbits_decode_into,
    build_retrieval_header, IFD_SIZE,
)
from tests.tiff_fixtures import (  # noqa: E402
    build_tiff, grid_with, corrupt_at, flip_ifd_chain_to_cycle, write_tmp,
)


def parse(data, cap=None, staged=None):
    path = write_tmp(data)
    try:
        with open(path, "rb") as fh:
            return parse_multipage_tiff(fh, staged if staged is not None else {},
                                        cap)
    finally:
        os.remove(path)


class PackBitsTests(unittest.TestCase):
    def test_roundtrip_all_patterns(self):
        for sample in (
            b"", b"a", b"aa", b"aaa", b"ab", b"abcabcabc",
            bytes(range(256)) * 4,
            b"\0" * CELLS, bytes([(i % 255) + 1 for i in range(CELLS)]),
            b"\xff" * 5000,
        ):
            enc = packbits_encode(sample)
            buf = bytearray()
            packbits_decode_into(buf, enc, len(sample), None, 0, 0)
            self.assertEqual(bytes(buf), sample)

    def test_length_mismatch_reports_page_offset(self):
        enc = packbits_encode(b"abcdef")
        buf = bytearray()
        with self.assertRaises(TiffError) as cm:
            packbits_decode_into(buf, enc, 99, None, 2, 1234)
        self.assertEqual(cm.exception.code, "TIFF_STRIP_LENGTH_MISMATCH")
        self.assertEqual(cm.exception.details["page"], 2)
        self.assertEqual(cm.exception.details["offset"], 1234)

    def test_truncated_run(self):
        # 0xFE => repeat 3 bytes, but no data byte follows.
        buf = bytearray()
        with self.assertRaises(TiffError) as cm:
            packbits_decode_into(buf, b"\xfe", 3, None, 0, 50)
        self.assertEqual(cm.exception.code, "TIFF_PACKBITS_TRUNCATED")
        self.assertEqual(cm.exception.details["offset"], 50)


class TiffOverlayTests(unittest.TestCase):
    def test_single_page_packbits_overlay_skips_zero(self):
        grid = grid_with({(0, 0): 7, (127, 127): 255, (5, 9): 1})
        staged = {}
        summary = parse(build_tiff([grid]), staged=staged)
        self.assertEqual(summary["pages"], 1)
        self.assertEqual(summary["pages_with_grades"], 1)
        self.assertEqual(summary["compression"], COMPRESSION_PACKBITS)
        self.assertEqual(staged[0], 7)
        self.assertEqual(staged[CELLS - 1], 255)
        self.assertEqual(staged[9 * GRID + 5], 1)
        self.assertEqual(len(staged), 3)

    def test_raw_compression_and_mm_endian(self):
        grid = grid_with({(1, 2): 99})
        staged = {}
        summary = parse(build_tiff([grid], compression=COMPRESSION_NONE,
                                   little_endian=False), staged=staged)
        self.assertEqual(summary["endian"], "MM")
        self.assertEqual(summary["compression"], COMPRESSION_NONE)
        self.assertEqual(staged[2 * GRID + 1], 99)

    def test_multipage_ifd_order_overlay_and_zero_skip(self):
        # Page 0 sets (0,0)=10 and (1,1)=20; page 1 changes (0,0)=30 and
        # carries only zeros elsewhere (zeros must not erase prior values).
        p0 = grid_with({(0, 0): 10, (1, 1): 20})
        p1 = grid_with({(0, 0): 30})
        staged = {}
        summary = parse(build_tiff([p0, p1]), staged=staged)
        self.assertEqual(summary["pages"], 2)
        self.assertEqual(staged[0], 30)          # later page wins
        self.assertEqual(staged[GRID + 1], 20)  # zero page does not erase
        self.assertEqual(len(staged), 2)

    def test_overlay_keeps_preexisting_staging(self):
        p0 = grid_with({(0, 0): 10})
        staged = {7: 5}                            # preexisting cell
        parse(build_tiff([p0]), staged=staged)
        self.assertEqual(staged[7], 5)
        self.assertEqual(staged[0], 10)

    def test_all_zero_package_touches_nothing(self):
        zeros = bytes(CELLS)
        # The parser itself never rejects an all-zero multi-page package; it
        # simply overlays nothing. The store layer turns "no touched cell"
        # into TIFF_ALL_ZERO (covered in test_tiff_store).
        staged = {}
        summary = parse(build_tiff([zeros, zeros]), staged=staged)
        self.assertEqual(summary["pages"], 2)
        self.assertEqual(summary["pages_with_grades"], 0)
        self.assertEqual(staged, {})


class TiffRejectionTests(unittest.TestCase):
    def _expect(self, data, code, page=None, cap=None):
        with self.assertRaises(TiffError) as cm:
            parse(data, cap=cap)
        self.assertEqual(cm.exception.code, code, cm.exception.message)
        if page is not None:
            self.assertEqual(cm.exception.details["page"], page)
        self.assertIn("offset", cm.exception.details)
        return cm.exception

    def test_bad_header_magic(self):
        data = corrupt_at(build_tiff([grid_with({(0, 0): 1})]), 0, b"XX")
        self._expect(data, "TIFF_BAD_HEADER", page=0)

    def test_bad_tiff_magic_42(self):
        good = build_tiff([grid_with({(0, 0): 1})], little_endian=True)
        data = corrupt_at(good, 2, struct.pack("<H", 43))
        self._expect(data, "TIFF_BAD_HEADER", page=0)

    def test_first_ifd_out_of_range(self):
        good = build_tiff([grid_with({(0, 0): 1})], little_endian=True)
        data = corrupt_at(good, 4, struct.pack("<I", 0x7FFFFFFF))
        self._expect(data, "TIFF_BAD_HEADER", page=0)

    def test_ifd_cycle(self):
        good = build_tiff([grid_with({(i, 0): i + 1 for i in range(3)}),
                           grid_with({(0, 1): 4})])
        data = flip_ifd_chain_to_cycle(good)
        self._expect(data, "TIFF_IFD_CYCLE", page=2)

    def test_truncated_ifd(self):
        good = build_tiff([grid_with({(0, 0): 1})])
        self._expect(good[:20], "TIFF_TRUNCATED", page=0)

    def test_bad_dimensions(self):
        data = build_tiff([grid_with({(0, 0): 1})], width=64)
        self._expect(data, "TIFF_BAD_SPEC", page=0)

    def test_bad_bits_per_sample(self):
        data = build_tiff([grid_with({(0, 0): 1})], bits=16)
        self._expect(data, "TIFF_BAD_SPEC", page=0)

    def test_bad_photometric(self):
        data = build_tiff([grid_with({(0, 0): 1})], photometric=3)
        self._expect(data, "TIFF_BAD_SPEC", page=0)

    def test_bad_compression(self):
        data = build_tiff([grid_with({(0, 0): 1})], compression=8)
        self._expect(data, "TIFF_BAD_COMPRESSION", page=0)

    def test_strip_range_out_of_bounds(self):
        # Corrupt the strip byte count to claim bytes beyond the file.
        good = build_tiff([grid_with({(0, 0): 1})], little_endian=True)
        first_ifd = struct.unpack("<I", good[4:8])[0]
        # byte-count tag (279) is the 9th entry: index 8.
        ent = first_ifd + 2 + 8 * 12
        data = corrupt_at(good, ent + 8, struct.pack("<I", 0x7FFFFFF0))
        self._expect(data, "TIFF_TRUNCATED", page=0)

    def test_raw_strip_length_mismatch(self):
        # Build a raw TIFF then lie about the byte count (shorter than 16384).
        good = build_tiff([grid_with({(0, 0): 1})],
                          compression=COMPRESSION_NONE, little_endian=True)
        first_ifd = struct.unpack("<I", good[4:8])[0]
        ent = first_ifd + 2 + 8 * 12
        data = corrupt_at(good, ent + 8, struct.pack("<I", 100))
        self._expect(data, "TIFF_STRIP_LENGTH_MISMATCH", page=0)

    def test_packbits_corrupt_payload_length_mismatch(self):
        # Flip a payload byte so decoding yields the wrong length.
        good = build_tiff([grid_with({(0, 0): 1})], little_endian=True)
        first_ifd = struct.unpack("<I", good[4:8])[0]
        # Fixture IFD holds 9 entries (114 bytes); strip starts right after.
        strip_off = first_ifd + 2 + 9 * 12 + 4
        # Corrupt the first PackBits control byte into an oversized literal.
        data = corrupt_at(good, strip_off, b"\x7f")
        self._expect(data, "TIFF_PACKBITS_TRUNCATED", page=0)

    def test_decompress_cap_enforced(self):
        grid = grid_with({(i, 0): i + 1 for i in range(10)})
        # Cap well below one page (16384 decoded bytes).
        self._expect(build_tiff([grid]), "TIFF_DECOMPRESS_LIMIT",
                     page=0, cap=1024)

    def test_second_page_error_reports_page_one(self):
        p0 = grid_with({(0, 0): 1})
        good = build_tiff([p0, grid_with({(1, 1): 2})], little_endian=True)
        first_ifd = struct.unpack("<I", good[4:8])[0]
        count0 = struct.unpack("<H", good[first_ifd:first_ifd + 2])[0]
        second_ifd = struct.unpack(
            "<I", good[first_ifd + 2 + count0 * 12:
                       first_ifd + 2 + count0 * 12 + 4])[0]
        # BPS (258) is entry #3 -> index 2; overwrite its inline value field.
        ent = second_ifd + 2 + 2 * 12 + 8
        data = corrupt_at(good, ent, struct.pack("<I", 4))
        self._expect(data, "TIFF_BAD_SPEC", page=1)

    def test_no_ifd_rejected(self):
        # Valid 8-byte header but first IFD pointer == 0 means no pages.
        data = b"II" + struct.pack("<H", 42) + struct.pack("<I", 0)
        self._expect(data, "TIFF_NO_PAGES", page=0)


class RetrievalHeaderTests(unittest.TestCase):
    def test_header_layout_offsets_and_chain(self):
        sizes = [100, 201, 3]
        versions = [0, 1, 2]
        header, layout = build_retrieval_header(versions, sizes)
        # Header holds only the 8-byte preamble + one IFD block per page.
        self.assertEqual(len(header), 8 + IFD_SIZE * 3)
        self.assertEqual(header[:2], b"II")
        self.assertEqual(struct.unpack("<H", header[2:4])[0], 42)
        first = struct.unpack("<I", header[4:8])[0]
        self.assertEqual(first, layout[0][0])
        # Validate every IFD's strip pointer and the next-IFD chain. The
        # header buffer is IFD-only (8-byte preamble + contiguous IFD blocks),
        # while `layout` carries absolute on-the-wire offsets.
        for i, (ifd_off, strip_off, size) in enumerate(layout):
            base = 8 + i * IFD_SIZE
            count = struct.unpack("<H", header[base:base + 2])[0]
            self.assertEqual(count, 10)
            vals = {}
            for e in range(count):
                ent = header[base + 2 + e * 12: base + 2 + (e + 1) * 12]
                tag = struct.unpack("<H", ent[0:2])[0]
                vals[tag] = struct.unpack("<I", ent[8:12])[0]
            self.assertEqual(vals[273], strip_off)
            self.assertEqual(vals[279], size)
            next_ptr = struct.unpack(
                "<I", header[base + 2 + count * 12:
                             base + 2 + count * 12 + 4])[0]
            if i < len(sizes) - 1:
                self.assertEqual(next_ptr, layout[i + 1][0])
            else:
                self.assertEqual(next_ptr, 0)

    def test_layout_includes_odd_strip_padding(self):
        sizes = [3, 3]
        _header, layout = build_retrieval_header([0, 1], sizes)
        # IFD0 at 8, strip at 134, 3-byte strip + 1 pad -> IFD1 at 138.
        self.assertEqual(layout[0], (8, 8 + IFD_SIZE, 3))
        self.assertEqual(layout[1][0], 8 + IFD_SIZE + 3 + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
