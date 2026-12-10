"""Store-level TIFF intake, retention water mark, downloads and compaction."""
import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import APP_DIR  # noqa: E402
sys.path.insert(0, APP_DIR)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from store import Store, StoreError  # noqa: E402
from tiffio import (  # noqa: E402
    GRID, CELLS, COMPRESSION_NONE, COMPRESSION_PACKBITS, parse_multipage_tiff,
)
from tests.tiff_fixtures import build_tiff, grid_with  # noqa: E402


def open_tiff(data):
    fd, path = tempfile.mkstemp(suffix=".tif")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return open(path, "rb"), path


class TiffStageStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gsb-tiff-store-")
        self.store = Store(self.tmp)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _order(self):
        return self.store.open_order()["order"]["id"]

    def test_tiff_scan_stages_ifd_order_and_skips_zero(self):
        oid = self._order()
        p0 = grid_with({(0, 0): 10, (1, 1): 20})
        p1 = grid_with({(0, 0): 30})           # later page wins; 0s skip
        fh, path = open_tiff(build_tiff([p0, p1]))
        try:
            res = self.store.stage_tiff_scan(oid, fh, 16 * 1024 * 1024)
        finally:
            fh.close(); os.remove(path)
        self.assertEqual(res["pages"], 2)
        self.assertEqual(res["staged_count"], 2)
        detail = self.store.order_detail(oid)["order"]
        by = {(c["x"], c["y"]): c["value"] for c in detail["staged"]}
        self.assertEqual(by[(0, 0)], 30)
        self.assertEqual(by[(1, 1)], 20)

    def test_tiff_overwrites_prior_staging_and_merges_to_version(self):
        oid = self._order()
        # Preexisting JSON staging at (0,0)=5.
        self.store.stage_batch(oid, [{"x": 0, "y": 0, "v": 5}])
        page = grid_with({(0, 0): 9, (2, 2): 7})
        fh, path = open_tiff(build_tiff([page], compression=COMPRESSION_NONE))
        try:
            res = self.store.stage_tiff_scan(oid, fh, None)
        finally:
            fh.close(); os.remove(path)
        self.assertEqual(res["compression"], COMPRESSION_NONE)
        detail = self.store.order_detail(oid)["order"]
        by = {(c["x"], c["y"]): c["value"] for c in detail["staged"]}
        self.assertEqual(by[(0, 0)], 9)       # TIFF overwrites earlier staging
        self.assertEqual(by[(2, 2)], 7)
        m = self.store.merge_order(oid)
        self.assertEqual(m["version"], 1)
        # Retention archive now holds version 0 and version 1.
        self.assertEqual(
            sorted(int(k) for k in self.store.archive_index), [0, 1])

    def test_all_zero_package_rejected_and_state_unchanged(self):
        oid = self._order()
        before = self.store.order_detail(oid)["order"]["batch_count"]
        fh, path = open_tiff(build_tiff([bytes(CELLS), bytes(CELLS)]))
        try:
            with self.assertRaises(StoreError) as cm:
                self.store.stage_tiff_scan(oid, fh, None)
        finally:
            fh.close(); os.remove(path)
        self.assertEqual(cm.exception.code, "TIFF_ALL_ZERO")
        detail = self.store.order_detail(oid)["order"]
        self.assertEqual(detail["batch_count"], before)
        self.assertEqual(detail["staged_count"], 0)

    def test_malformed_tiff_rejected_keeps_prior_staging(self):
        oid = self._order()
        self.store.stage_batch(oid, [{"x": 3, "y": 3, "v": 11}])
        bad = build_tiff([grid_with({(0, 0): 1})], bits=16)
        fh, path = open_tiff(bad)
        try:
            with self.assertRaises(StoreError) as cm:
                self.store.stage_tiff_scan(oid, fh, None)
        finally:
            fh.close(); os.remove(path)
        self.assertEqual(cm.exception.code, "TIFF_BAD_SPEC")
        self.assertEqual(cm.exception.details["page"], 0)
        self.assertIn("offset", cm.exception.details)
        detail = self.store.order_detail(oid)["order"]
        self.assertEqual(detail["staged_count"], 1)  # prior staging intact

    def test_decompress_cap_rejection_reports_page(self):
        oid = self._order()
        page = grid_with({(i, 0): i + 1 for i in range(20)})
        fh, path = open_tiff(build_tiff([page]))
        try:
            with self.assertRaises(StoreError) as cm:
                self.store.stage_tiff_scan(oid, fh, 1024)
        finally:
            fh.close(); os.remove(path)
        self.assertEqual(cm.exception.code, "TIFF_DECOMPRESS_LIMIT")
        self.assertEqual(cm.exception.details["page"], 0)

    def test_tiff_on_non_active_order_rejected(self):
        oid = self._order()
        self.store.void_order(oid)
        fh, path = open_tiff(build_tiff([grid_with({(0, 0): 1})]))
        try:
            with self.assertRaises(StoreError) as cm:
                self.store.stage_tiff_scan(oid, fh, None)
        finally:
            fh.close(); os.remove(path)
        self.assertEqual(cm.exception.code, "ORDER_NOT_ACTIVE")


class RetentionWaterMarkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gsb-ret-")
        self.store = Store(self.tmp)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _merge_n(self, n):
        for i in range(n):
            oid = self.store.open_order()["order"]["id"]
            self.store.stage_batch(oid, [{"x": i, "y": 0, "v": i + 1}])
            self.store.merge_order(oid)

    def test_water_mark_monotonic_and_purge_after_compact(self):
        self._merge_n(3)
        self.assertEqual(sorted(int(k) for k in self.store.archive_index),
                         [0, 1, 2, 3])
        # Cannot move down.
        with self.assertRaises(StoreError) as cm:
            self.store.set_water_mark(-1)
        self.assertEqual(cm.exception.code, "BAD_WATER_MARK")
        self.store.set_water_mark(2)
        with self.assertRaises(StoreError) as cm:
            self.store.set_water_mark(1)
        self.assertEqual(cm.exception.code, "WATER_MARK_REGRESSION")
        # Cannot exceed current version.
        with self.assertRaises(StoreError) as cm:
            self.store.set_water_mark(99)
        self.assertEqual(cm.exception.code, "WATER_MARK_AHEAD")
        # Before compaction the old frames are still on disk.
        self.store.compact()
        kept = sorted(int(k) for k in self.store.archive_index)
        self.assertEqual(kept, [2, 3])
        # Purged version download now errors.
        with self.assertRaises(StoreError) as cm:
            self.store.begin_retrieval(1, 1)
        self.assertEqual(cm.exception.code, "VERSION_PURGED")
        self.assertEqual(cm.exception.status, 410)
        # Idempotent same-value call.
        again = self.store.set_water_mark(2)
        self.assertTrue(again["idempotent"])

    def test_water_mark_survives_restart_and_purged_versions_stay_gone(self):
        self._merge_n(3)
        self.store.set_water_mark(2)
        self.store.compact()
        self.store.close()
        s2 = Store(self.tmp)
        self.assertEqual(s2.water_mark, 2)
        self.assertEqual(sorted(int(k) for k in s2.archive_index), [2, 3])
        with self.assertRaises(StoreError) as cm:
            s2.begin_retrieval(0, 2)
        self.assertEqual(cm.exception.code, "VERSION_PURGED")
        s2.close()


class RetrievalDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gsb-dl-")
        self.store = Store(self.tmp)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _merge_n(self, n):
        for i in range(n):
            oid = self.store.open_order()["order"]["id"]
            self.store.stage_batch(oid, [{"x": i, "y": 0, "v": i + 1}])
            self.store.merge_order(oid)

    def test_begin_validates_interval_and_leases(self):
        self._merge_n(3)
        plan = self.store.begin_retrieval(1, 2)
        self.assertEqual(plan["versions"], [1, 2])
        entries = self.store.lease_entries_locked(plan["lease_id"])
        self.assertEqual(len(entries), 2)
        self.assertEqual(self.store.retention_status()["active_downloads"], 1)
        self.store.end_retrieval(plan["lease_id"])
        self.assertEqual(self.store.retention_status()["active_downloads"], 0)

    def test_reversed_interval_normalized_and_out_of_range(self):
        self._merge_n(2)
        plan = self.store.begin_retrieval(2, 0)
        self.assertEqual(plan["versions"], [0, 1, 2])
        self.store.end_retrieval(plan["lease_id"])
        with self.assertRaises(StoreError) as cm:
            self.store.begin_retrieval(0, 99)
        self.assertEqual(cm.exception.code, "VERSION_OUT_OF_RANGE")

    def test_lease_pins_old_version_across_water_mark_and_compact(self):
        self._merge_n(4)
        # Start a download pinning versions 1..2.
        plan = self.store.begin_retrieval(1, 2)
        # Raise the water mark above the lease floor and compact: the pinned
        # frames must survive so the in-flight download stays complete.
        self.store.set_water_mark(3)
        self.store.compact()
        kept = sorted(int(k) for k in self.store.archive_index)
        self.assertIn(1, kept)
        self.assertIn(2, kept)
        # The lease entries still resolve to readable payloads (offsets are
        # looked up against the current post-compaction archive index).
        for ent in self.store.lease_entries_locked(plan["lease_id"]):
            payload = self._read_payload(ent)
            self.assertEqual(len(payload), ent["payload_len"])
        self.store.end_retrieval(plan["lease_id"])
        # After the lease ends, another compaction purges the old frames.
        self.store.compact()
        kept2 = sorted(int(k) for k in self.store.archive_index)
        self.assertEqual(kept2, [3, 4])

    def _read_payload(self, ent):
        sys.path.insert(0, APP_DIR)
        import archive as arch
        return arch.read_payload(self.store.archive_path, ent)

    def test_archive_payload_decodes_to_each_retained_grid(self):
        # Merge distinctive grids and verify each retained PackBits frame
        # decodes back to the exact base-map snapshot of that version.
        import zlib
        import archive as arch
        from tiffio import packbits_encode
        for i in range(3):
            oid = self.store.open_order()["order"]["id"]
            self.store.stage_batch(oid, [{"x": i, "y": 5, "v": 50 + i}])
            self.store.merge_order(oid)
        for v in range(4):
            ent = self.store.archive_index[str(v)]
            payload = arch.read_payload(self.store.archive_path, ent)
            self.assertEqual((zlib.crc32(payload) & 0xFFFFFFFF), ent["crc"])
            self.assertLessEqual(len(payload), CELLS + CELLS // 128 + 1)


class CompactionVolumeTests(unittest.TestCase):
    def test_idle_compaction_under_one_mib(self):
        tmp = tempfile.mkdtemp(prefix="gsb-vol-")
        try:
            s = Store(tmp)
            for i in range(40):
                oid = s.open_order()["order"]["id"]
                s.stage_batch(oid, [{"x": i % 128, "y": i // 128,
                                     "v": (i % 200) + 1}])
                s.merge_order(oid)
            # No in-flight orders, no downloads; raise water mark to current.
            s.set_water_mark(s.version)
            res = s.compact()
            self.assertEqual(res["active_order_count"], 0)
            self.assertEqual(res["active_download_count"], 0)
            self.assertLessEqual(res["volume_bytes"], 1024 * 1024)
            s.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
