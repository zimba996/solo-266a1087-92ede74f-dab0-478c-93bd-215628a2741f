"""Bounded-memory guarantees for TIFF intake/retrieval.

The scanner hand-off can carry arbitrarily many pages, but the extra memory
used by intake and by retention downloads must stay flat (one 16 KiB page /
one 64 KiB stream chunk), not grow with the page count.
"""
import gc
import os
import shutil
import sys
import tempfile
import tracemalloc
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import APP_DIR  # noqa: E402
sys.path.insert(0, APP_DIR)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from store import Store  # noqa: E402
from tests.tiff_fixtures import build_tiff, grid_with  # noqa: E402


def make_package(pages):
    data = []
    for p in range(pages):
        # Each page touches a distinct cell so overlays stay sparse-ish but
        # the parser still decodes every full 16 KiB page.
        data.append(grid_with({(p % 128, (p // 128) % 128): (p % 200) + 1}))
    return build_tiff(data)


class BoundedMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gsb-mem-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_intake_peak_does_not_grow_with_page_count(self):
        small_pages, large_pages = 8, 64
        small_pkg = make_package(small_pages)
        large_pkg = make_package(large_pages)

        def peak_for(package):
            store = Store(self.tmp)
            oid = store.open_order()["order"]["id"]
            fd, path = tempfile.mkstemp(suffix=".tif")
            with os.fdopen(fd, "wb") as fh:
                fh.write(package)
            gc.collect()
            tracemalloc.start()
            try:
                with open(path, "rb") as fh:
                    store.stage_tiff_scan(oid, fh, 64 * 1024 * 1024)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
                os.remove(path)
                store.close()
            return peak

        peak_small = peak_for(small_pkg)
        # Fresh store per run so the archive/WAL history does not bias peaks.
        self.tearDown(); self.setUp()
        peak_large = peak_for(large_pkg)

        # 8x more pages may add sparse overlay entries but the parser itself
        # must not retain per-page buffers. Allow a generous slack for the
        # sparse overlay; the key assertion is the peak stays far below what
        # buffering every decoded page would cost (large_pages * 16 KiB).
        buffered_all = large_pages * 16384
        self.assertLess(peak_large, buffered_all)
        # Parser peak (excluding overlay) must be roughly flat: the large-run
        # peak should not exceed the small-run peak by multiple page buffers.
        self.assertLess(peak_large - peak_small, 8 * 16384)

    def test_sparse_overlay_not_full_page_copies(self):
        # Even with many pages each touching one cell, the staged structure
        # holds one entry per distinct cell, never a 16 KiB copy per page.
        store = Store(self.tmp)
        try:
            oid = store.open_order()["order"]["id"]
            pages = 40
            fd, path = tempfile.mkstemp(suffix=".tif")
            with os.fdopen(fd, "wb") as fh:
                fh.write(make_package(pages))
            with open(path, "rb") as fh:
                res = store.stage_tiff_scan(oid, fh, None)
            os.remove(path)
            self.assertEqual(res["pages"], pages)
            # Distinct cells == pages here (all coordinates unique mod grid).
            self.assertEqual(res["staged_count"], pages)
            # Resident staging is a dict of `pages` ints, not pages*16 KiB.
            self.assertLess(
                sys.getsizeof(store.orders[oid].staged),
                pages * 16384)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
