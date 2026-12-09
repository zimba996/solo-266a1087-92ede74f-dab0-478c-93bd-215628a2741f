"""Domain rules + WAL/snapshot crash-recovery tests for the Store."""
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import APP_DIR  # noqa: E402

sys.path.insert(0, APP_DIR)
from store import (  # noqa: E402
    CELL_COUNT, GRID_SIZE, WAL_MAGIC, Store, StoreError, encode_frame,
)


class StoreRuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gsb-store-")
        self.store = Store(self.tmp)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_initial_version_zero_all_empty(self):
        st = self.store.status()
        self.assertEqual(st["version"], 0)
        self.assertEqual(st["active_order_count"], 0)
        self.assertTrue(all(v == 0 for v in self.store.grid))
        rect = self.store.query_base_rect()
        self.assertEqual(rect["total"], CELL_COUNT)
        self.assertEqual(rect["counts"], {"0": CELL_COUNT})
        self.assertEqual(rect["grade_counts"][0],
                         {"grade": 0, "code": 0, "count": CELL_COUNT})

    def test_open_binds_opening_version(self):
        order = self.store.open_order()["order"]
        self.assertEqual(order["id"], "O-0001")
        self.assertEqual(order["base_version"], 0)
        self.assertEqual(order["status"], "active")
        o2 = self.store.open_order()["order"]
        self.assertEqual(o2["id"], "O-0002")
        self.assertEqual(o2["base_version"], 0)

    def test_batch_accept_overwrite_and_counts(self):
        oid = self.store.open_order()["order"]["id"]
        r = self.store.stage_batch(oid, [
            {"x": 0, "y": 0, "value": 1},
            {"x": 127, "y": 127, "grade": 255},
        ])
        self.assertEqual(r["accepted"], 2)
        self.assertEqual(r["staged_count"], 2)
        # Same coordinate in a later batch overwrites; a 0 entry is removal.
        r2 = self.store.stage_batch(oid, [
            [0, 0, 9],
            {"x": 5, "y": 5, "v": 0},
        ])
        self.assertEqual(r2["staged_count"], 3)
        detail = self.store.order_detail(oid)["order"]
        by_coord = {(c["x"], c["y"]): c["value"] for c in detail["staged"]}
        self.assertEqual(by_coord[(0, 0)], 9)
        self.assertEqual(by_coord[(127, 127)], 255)
        self.assertEqual(by_coord[(5, 5)], 0)
        # Order point-in-time view = frozen empty baseline + own staging.
        view = self.store.query_order_rect(oid, 0, 0, 5, 5)
        self.assertEqual(view["values"][0][0], 9)
        self.assertEqual(view["values"][5][5], 0)
        self.assertEqual(view["values"][1][1], 0)
        self.assertEqual(view["base_version"], 0)

    def test_duplicate_in_batch_rejects_whole_batch(self):
        oid = self.store.open_order()["order"]["id"]
        self.store.stage_batch(oid, [{"x": 1, "y": 1, "v": 3}])
        before = self.store.order_detail(oid)["order"]["batch_count"]
        with self.assertRaises(StoreError) as cm:
            self.store.stage_batch(oid, [
                {"x": 2, "y": 2, "v": 4},
                {"x": 2, "y": 2, "v": 5},
                {"x": 3, "y": 3, "v": 6},
            ])
        self.assertEqual(cm.exception.code, "DUPLICATE_COORDINATE")
        self.assertEqual(len(cm.exception.details["duplicates"]), 1)
        detail = self.store.order_detail(oid)["order"]
        self.assertEqual(detail["batch_count"], before)
        self.assertEqual(detail["staged_count"], 1)

    def test_out_of_range_rejects_whole_batch(self):
        oid = self.store.open_order()["order"]["id"]
        with self.assertRaises(StoreError) as cm:
            self.store.stage_batch(oid, [
                {"x": 128, "y": 0, "v": 1},
                {"x": 1, "y": 1, "v": 2},
            ])
        self.assertEqual(cm.exception.code, "OUT_OF_RANGE")
        detail = self.store.order_detail(oid)["order"]
        self.assertEqual(detail["staged_count"], 0)
        self.assertEqual(detail["batch_count"], 0)

    def test_bad_grade_codes_and_empty_batch(self):
        oid = self.store.open_order()["order"]["id"]
        for bad in (256, -1, 1.5, "7", True):
            with self.assertRaises(StoreError):
                self.store.stage_batch(oid, [{"x": 1, "y": 1, "v": bad}])
        with self.assertRaises(StoreError) as cm:
            self.store.stage_batch(oid, [])
        self.assertEqual(cm.exception.code, "EMPTY_BATCH")

    def test_empty_order_merge_rejected(self):
        oid = self.store.open_order()["order"]["id"]
        with self.assertRaises(StoreError) as cm:
            self.store.merge_order(oid)
        self.assertEqual(cm.exception.code, "EMPTY_ORDER")
        self.assertEqual(self.store.version, 0)

    def test_merge_atomic_version_and_retry_returns_original(self):
        oid = self.store.open_order()["order"]["id"]
        self.store.stage_batch(oid, [
            {"x": 1, "y": 1, "v": 5},
            {"x": 2, "y": 2, "v": 0},
        ])
        res = self.store.merge_order(oid)
        self.assertTrue(res["ok"])
        self.assertEqual(res["version"], 1)
        self.assertEqual(self.store.version, 1)
        self.assertEqual(self.store.grid[1 * GRID_SIZE + 1], 5)
        self.assertEqual(self.store.coord_ver[1 * GRID_SIZE + 1], 1)
        again = self.store.merge_order(oid)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["merged_version"], 1)
        self.assertEqual(self.store.version, 1)
        with self.assertRaises(StoreError) as cm:
            self.store.void_order(oid)
        self.assertEqual(cm.exception.code, "ORDER_MERGED")

    def test_conflict_reports_coordinates_and_last_version(self):
        o1 = self.store.open_order()["order"]["id"]   # baseline v0
        o2 = self.store.open_order()["order"]["id"]   # also baseline v0
        self.store.stage_batch(o1, [{"x": 5, "y": 5, "v": 9}])
        self.assertEqual(self.store.merge_order(o1)["version"], 1)

        self.store.stage_batch(o2, [
            {"x": 5, "y": 5, "v": 3},
            {"x": 6, "y": 6, "v": 4},
        ])
        with self.assertRaises(StoreError) as cm:
            self.store.merge_order(o2)
        self.assertEqual(cm.exception.code, "MERGE_CONFLICT")
        d = cm.exception.details
        self.assertEqual(d["current_version"], 1)
        self.assertEqual(d["conflict_count"], 1)
        c = d["conflicts"][0]
        self.assertEqual((c["x"], c["y"]), (5, 5))
        self.assertEqual(c["last_version"], 1)
        self.assertEqual(c["last_order_id"], o1)
        self.assertEqual(self.store.version, 1)
        self.assertEqual(self.store.grid[5 * GRID_SIZE + 5], 9)
        # Conflicted order stays active and queryable with its own view.
        self.assertEqual(self.store.order_detail(o2)["order"]["status"], "active")
        view = self.store.query_order_rect(o2, 5, 5, 6, 6)
        self.assertEqual(view["values"][0][0], 3)
        self.assertEqual(view["values"][1][1], 4)
        # It can still be voided; merging a voided order is rejected.
        self.store.void_order(o2)
        with self.assertRaises(StoreError) as cm2:
            self.store.merge_order(o2)
        self.assertEqual(cm2.exception.code, "ORDER_VOIDED")

    def test_later_baseline_has_no_conflict(self):
        o1 = self.store.open_order()["order"]["id"]
        self.store.stage_batch(o1, [{"x": 5, "y": 5, "v": 9}])
        self.store.merge_order(o1)  # v1
        o3 = self.store.open_order()["order"]["id"]  # bound to v1
        self.store.stage_batch(o3, [{"x": 5, "y": 5, "v": 7}])
        res = self.store.merge_order(o3)
        self.assertEqual(res["version"], 2)
        self.assertEqual(self.store.grid[5 * GRID_SIZE + 5], 7)
        self.assertEqual(self.store.coord_ver[5 * GRID_SIZE + 5], 2)

    def test_order_view_unaffected_by_other_merges_and_compaction(self):
        old = self.store.open_order()["order"]["id"]  # baseline v0
        self.store.stage_batch(old, [{"x": 0, "y": 0, "v": 11}])
        for i, grade in enumerate((1, 2, 3), start=1):
            o = self.store.open_order()["order"]["id"]
            self.store.stage_batch(o, [{"x": i, "y": i, "v": grade}])
            self.store.merge_order(o)
        self.store.compact()
        view = self.store.query_order_rect(old, 0, 0, 3, 3)
        self.assertEqual(view["base_version"], 0)
        self.assertEqual(view["values"][0][0], 11)
        for i in range(1, 4):
            self.assertEqual(view["values"][i][i], 0)
        base = self.store.query_base_rect(0, 0, 3, 3)
        self.assertEqual(base["version"], 3)
        for i, grade in enumerate((1, 2, 3), start=1):
            self.assertEqual(base["values"][i][i], grade)

    def test_rect_closed_interval_and_normalization(self):
        oid = self.store.open_order()["order"]["id"]
        self.store.stage_batch(oid, [
            {"x": 0, "y": 0, "v": 1}, {"x": 1, "y": 0, "v": 2},
            {"x": 0, "y": 1, "v": 3}, {"x": 1, "y": 1, "v": 4},
        ])
        self.store.merge_order(oid)
        r = self.store.query_base_rect(0, 0, 1, 1)
        self.assertEqual(r["width"], 2)
        self.assertEqual(r["total"], 4)
        self.assertEqual(r["counts"], {"1": 1, "2": 1, "3": 1, "4": 1})
        r2 = self.store.query_base_rect(1, 1, 0, 0)
        self.assertEqual((r2["x1"], r2["x2"]), (0, 1))
        with self.assertRaises(StoreError) as cm:
            self.store.query_base_rect(-1, 0, 1, 1)
        self.assertEqual(cm.exception.code, "RECT_OUT_OF_RANGE")

    def test_concurrent_orders_distinct_coords(self):
        errors = []

        def worker(n):
            try:
                oid = self.store.open_order()["order"]["id"]
                self.store.stage_batch(oid, [{"x": n, "y": n, "v": 100 + n}])
                self.store.merge_order(oid)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.store.version, 24)
        for i in range(24):
            self.assertEqual(self.store.grid[i * GRID_SIZE + i], 100 + i)


class CompactionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gsb-rec-")
        self.store = Store(self.tmp)

    def tearDown(self):
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_compact_no_active_volume_under_1mib_and_restarts_keep_state(self):
        # Two orders opened at v0: O-0001 merges a set; O-0002 conflicts on
        # the same coordinate and is then voided (tombstone must persist).
        o1 = self.store.open_order()["order"]["id"]
        o2 = self.store.open_order()["order"]["id"]
        self.store.stage_batch(o1, [
            {"x": 0, "y": 0, "v": 10},
            {"x": 10, "y": 10, "v": 20},
        ])
        self.store.merge_order(o1)  # v1
        self.store.stage_batch(o2, [{"x": 10, "y": 10, "v": 99}])
        with self.assertRaises(StoreError) as cm:
            self.store.merge_order(o2)
        self.assertEqual(cm.exception.code, "MERGE_CONFLICT")
        self.store.void_order(o2)

        # A later order removes (0,0) and merges at v2.
        o3 = self.store.open_order()["order"]["id"]
        self.store.stage_batch(o3, [{"x": 0, "y": 0, "v": 0}])
        self.store.merge_order(o3)  # v2

        res = self.store.compact()
        self.assertLessEqual(res["volume_bytes"], 1024 * 1024)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "snapshot.bin")))
        self.assertEqual(res["wal_bytes"], 0)
        self.assertEqual(res["active_order_count"], 0)

        # Restart #1 with the same volume.
        self.store.close()
        s2 = Store(self.tmp)
        self.assertEqual(s2.version, 2)
        self.assertEqual(s2.grid[0], 0)                    # removal not revived
        self.assertEqual(s2.grid[10 * GRID_SIZE + 10], 20)
        self.assertEqual(s2.coord_ver[10 * GRID_SIZE + 10], 1)
        self.assertEqual(s2.orders["O-0001"].status, "merged")
        self.assertEqual(s2.orders["O-0001"].merged_version, 1)
        self.assertEqual(s2.orders["O-0002"].status, "voided")  # no resurrection
        self.assertEqual(s2.orders["O-0003"].status, "merged")
        again = s2.merge_order("O-0001")
        self.assertEqual(again["merged_version"], 1)
        self.assertEqual(s2.version, 2)
        with self.assertRaises(StoreError) as cm:
            s2.merge_order("O-0002")
        self.assertEqual(cm.exception.code, "ORDER_VOIDED")

        # Restart #2 with a new merge in between.
        s2.open_order()  # O-0004 bound v2
        s2.stage_batch("O-0004", [{"x": 127, "y": 127, "v": 255}])
        s2.merge_order("O-0004")  # v3
        s2.close()
        s3 = Store(self.tmp)
        self.assertEqual(s3.version, 3)
        self.assertEqual(s3.grid[127 * GRID_SIZE + 127], 255)
        s3.compact()
        s3.close()

        # Restart #3 after another compaction.
        s4 = Store(self.tmp)
        self.assertEqual(s4.version, 3)
        self.assertEqual(s4.grid[127 * GRID_SIZE + 127], 255)
        self.assertEqual(s4.grid[0], 0)
        self.assertEqual(s4.orders["O-0002"].status, "voided")
        self.assertLessEqual(s4.volume_bytes(), 1024 * 1024)
        s4.close()

    def test_active_order_survives_compaction_and_restart_with_baseline(self):
        a = self.store.open_order()["order"]["id"]
        b = self.store.open_order()["order"]["id"]  # bound v0
        self.store.stage_batch(a, [{"x": 1, "y": 1, "v": 5}])
        self.store.merge_order(a)  # v1
        self.store.stage_batch(b, [{"x": 1, "y": 1, "v": 6}])
        self.store.compact()  # compaction while an in-flight order exists
        self.store.close()

        s2 = Store(self.tmp)
        self.assertEqual(s2.orders[b].status, "active")
        self.assertEqual(s2.orders[b].base_version, 0)
        view = s2.query_order_rect(b, 1, 1, 1, 1)
        self.assertEqual(view["values"][0][0], 6)
        with self.assertRaises(StoreError) as cm:
            s2.merge_order(b)
        self.assertEqual(cm.exception.code, "MERGE_CONFLICT")
        c = cm.exception.details["conflicts"][0]
        self.assertEqual((c["x"], c["y"]), (1, 1))
        self.assertEqual(c["last_version"], 1)
        s2.void_order(b)
        res = s2.compact()
        self.assertLessEqual(res["volume_bytes"], 1024 * 1024)
        s2.close()

        s3 = Store(self.tmp)
        self.assertEqual(s3.orders[b].status, "voided")
        s3.close()

    def test_torn_wal_tail_is_discarded(self):
        oid = self.store.open_order()["order"]["id"]
        self.store.stage_batch(oid, [{"x": 2, "y": 2, "v": 7}])
        self.store.merge_order(oid)  # v1
        self.store.close()

        wal = os.path.join(self.tmp, "wal.log")
        with open(wal, "ab") as fh:
            fh.write(WAL_MAGIC + struct.pack(">II", 4096, 0xdeadbeef))
            fh.write(b"partial-frame-bytes")
            fh.flush()
            os.fsync(fh.fileno())

        s2 = Store(self.tmp)
        self.assertEqual(s2.version, 1)
        self.assertEqual(s2.grid[2 * GRID_SIZE + 2], 7)
        self.assertEqual(s2.orders[oid].status, "merged")
        s2.close()
        # Reopen again to prove repeated restarts stay stable.
        s3 = Store(self.tmp)
        self.assertEqual(s3.version, 1)
        s3.close()

    def test_bad_crc_frame_tail_discarded(self):
        oid = self.store.open_order()["order"]["id"]
        self.store.stage_batch(oid, [{"x": 3, "y": 3, "v": 8}])
        self.store.close()
        wal = os.path.join(self.tmp, "wal.log")
        bad = bytearray(encode_frame(WAL_MAGIC, b'{"seq":999,"type":"merge"}'))
        bad[-1] ^= 0xFF  # corrupt payload byte -> crc mismatch
        with open(wal, "ab") as fh:
            fh.write(bytes(bad))
            fh.flush()
            os.fsync(fh.fileno())
        s2 = Store(self.tmp)
        self.assertEqual(s2.version, 0)
        self.assertEqual(s2.orders[oid].status, "active")
        s2.close()

    def test_leftover_snapshot_tmp_removed(self):
        oid = self.store.open_order()["order"]["id"]
        self.store.stage_batch(oid, [{"x": 4, "y": 4, "v": 1}])
        self.store.compact()
        with open(os.path.join(self.tmp, "snapshot.bin.tmp"), "wb") as fh:
            fh.write(b"GSBS\x00\x00partial")
        self.store.close()
        s2 = Store(self.tmp)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "snapshot.bin.tmp")))
        # The staged (not yet merged) value is carried by the snapshot's
        # active-order record, not by the base grid.
        self.assertEqual(s2.orders["O-0001"].status, "active")
        self.assertEqual(s2.orders["O-0001"].staged[4 * GRID_SIZE + 4], 1)
        view = s2.query_order_rect("O-0001", 4, 4, 4, 4)
        self.assertEqual(view["values"][0][0], 1)
        s2.close()

    def test_many_batches_durable(self):
        oid = self.store.open_order()["order"]["id"]
        for i in range(50):
            self.store.stage_batch(oid, [
                {"x": i % 128, "y": i // 128, "v": (i % 255) + 1}])
        self.store.close()
        s2 = Store(self.tmp)
        self.assertEqual(s2.orders[oid].batch_count, 50)
        self.assertEqual(len(s2.orders[oid].staged), 50)
        s2.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
