"""Concurrency: in-flight download vs merges, water mark and compaction.

A long version-interval download streams while worker threads keep merging
orders, raise the retention water mark and trigger compaction. The download
must complete byte-for-byte (its lease pins every referenced frame), and no
HTTP 5xx may occur. After the lease ends and the water mark reaches the
current version, an idle compaction leaves the volume at <= 1 MiB.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import APP_DIR  # noqa: E402
sys.path.insert(0, APP_DIR)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from server import build_server  # noqa: E402
from tiffio import parse_multipage_tiff  # noqa: E402
from tests.tiff_fixtures import build_tiff, grid_with  # noqa: E402


def call(base, method, path, body=None, raw=None):
    headers = {}
    data = None
    if raw is not None:
        data = raw
        headers["Content-Type"] = "application/octet-stream"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
            if "json" in resp.headers.get("Content-Type", ""):
                return resp.status, json.loads(payload)
            return resp.status, payload
    except urllib.error.HTTPError as e:
        text = e.read()
        try:
            return e.code, json.loads(text)
        except json.JSONDecodeError:
            return e.code, text


class DownloadConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="gsb-dlconc-")
        cls.httpd = build_server(cls.tmp, "127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _merge_tiff_order(self, i):
        st, o = call(self.base, "POST", "/api/orders", {})
        self.assertEqual(st, 201)
        oid = o["order"]["id"]
        page = grid_with({(i % 128, (i // 128) % 128): (i % 200) + 1})
        st, _ = call(self.base, "POST",
                     "/api/orders/%s/tiff" % oid,
                     raw=build_tiff([page]))
        self.assertEqual(st, 200)
        st, m = call(self.base, "POST", "/api/orders/%s/merge" % oid, {})
        self.assertEqual(st, 200, m)
        return m["merged_version"]

    def test_download_survives_concurrent_merges_water_mark_compact(self):
        errors = []
        # Seed a handful of versions first.
        for i in range(4):
            self._merge_tiff_order(i)

        download_done = threading.Event()
        download_result = {}

        def downloader():
            try:
                # Pin the full interval 0..current (4) before more merges.
                req = urllib.request.Request(
                    self.base + "/api/retention/download?from=0&to=4")
                with urllib.request.urlopen(req, timeout=30) as resp:
                    self.assertEqual(resp.status, 200)
                    declared = int(resp.headers["Content-Length"])
                    blob = resp.read()
                download_result["bytes"] = len(blob)
                download_result["declared"] = declared
                # The lease must have kept every page 0..4 readable.
                fd, path = tempfile.mkstemp(suffix=".tif")
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(blob)
                    with open(path, "rb") as fh:
                        summary = parse_multipage_tiff(fh, {}, None)
                    download_result["pages"] = summary["pages"]
                finally:
                    os.remove(path)
            except Exception as exc:  # pragma: no cover
                errors.append("downloader: %r" % exc)
            finally:
                download_done.set()

        def worker(w):
            try:
                self._merge_tiff_order(10 + w)
            except Exception as exc:  # pragma: no cover
                errors.append("worker %s: %r" % (w, exc))

        def compactor():
            try:
                # Raise the water mark above the download's pinned floor and
                # compact while the download is still streaming.
                st, stt = call(self.base, "GET", "/api/status")
                cur = stt["version"]
                call(self.base, "POST",
                     "/api/retention/water-mark",
                     {"water_mark": max(1, cur - 1)})
                st, d = call(self.base, "POST", "/api/compact", {})
                if st != 200:
                    errors.append("compact %s %s" % (st, d))
            except Exception as exc:  # pragma: no cover
                errors.append("compactor: %r" % exc)

        dt = threading.Thread(target=downloader)
        dt.start()
        ct = threading.Thread(target=compactor)
        ct.start()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))
        ct.join()
        download_done.wait(timeout=30)
        dt.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertTrue(download_result)
        self.assertEqual(download_result["bytes"],
                         download_result["declared"])
        self.assertEqual(download_result["pages"], 5)   # versions 0..4

        # After the lease ends, raise water mark to current and compact:
        # the volume must end at <= 1 MiB with no in-flight orders/downloads.
        st, stt = call(self.base, "GET", "/api/status")
        cur = stt["version"]
        for active in stt["active_orders"]:
            call(self.base, "POST",
                 "/api/orders/%s/void" % active["id"], {})
        call(self.base, "POST", "/api/retention/water-mark",
             {"water_mark": cur})
        st, comp = call(self.base, "POST", "/api/compact", {})
        self.assertEqual(st, 200)
        self.assertEqual(comp["active_order_count"], 0)
        self.assertEqual(comp["active_download_count"], 0)
        self.assertLessEqual(comp["volume_bytes"], 1024 * 1024)
        # Old pinned versions were purged once the lease ended.
        st, err = call(self.base, "GET",
                       "/api/retention/download?from=0&to=0")
        self.assertEqual(st, 410)
        self.assertEqual(err["error"], "VERSION_PURGED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
