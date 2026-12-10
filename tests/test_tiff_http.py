"""Black-box HTTP tests for TIFF intake and retention downloads."""
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import APP_DIR  # noqa: E402
sys.path.insert(0, APP_DIR)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from server import build_server  # noqa: E402
from tiffio import CELLS, GRID, COMPRESSION_NONE, parse_multipage_tiff  # noqa: E402
from tests.tiff_fixtures import build_tiff, grid_with  # noqa: E402


class HttpClient:
    def __init__(self, base):
        self.base = base

    def request(self, method, path, body=None, raw=None, ctype=None):
        headers = {}
        data = None
        if raw is not None:
            data = raw if isinstance(raw, bytes) else raw.encode()
            headers["Content-Type"] = ctype or "application/octet-stream"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = resp.read()
                ctype_resp = resp.headers.get("Content-Type", "")
                if "json" in ctype_resp:
                    return resp.status, dict(resp.headers), json.loads(
                        payload.decode("utf-8"))
                return resp.status, dict(resp.headers), payload
        except urllib.error.HTTPError as e:
            payload = e.read()
            try:
                return e.code, dict(e.headers), json.loads(payload.decode())
            except (UnicodeDecodeError, json.JSONDecodeError):
                return e.code, dict(e.headers), payload

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=None):
        return self.request("POST", path, body=body if body is not None else {})


class TiffHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="gsb-tiff-http-")
        cls.httpd = build_server(cls.tmp, "127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.c = HttpClient("http://127.0.0.1:%d" % cls.port)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_01_tiff_upload_merge_and_retention_status(self):
        _, _, o = self.c.post("/api/orders")
        oid = o["order"]["id"]
        p0 = grid_with({(0, 0): 10, (1, 1): 20})
        p1 = grid_with({(0, 0): 30})
        tiff = build_tiff([p0, p1])
        status, _, res = self.c.request(
            "POST", "/api/orders/%s/tiff?decompress_cap=%d"
                    % (oid, 16 * 1024 * 1024), raw=tiff)
        self.assertEqual(status, 200, res)
        self.assertEqual(res["pages"], 2)
        self.assertEqual(res["staged_count"], 2)
        _, _, m = self.c.post("/api/orders/%s/merge" % oid)
        self.assertEqual(m["merged_version"], 1)
        _, _, ret = self.c.get("/api/retention")
        self.assertIn(0, ret["retained_versions"])
        self.assertIn(1, ret["retained_versions"])

    def test_02_tiff_all_zero_rejected_with_page_offset(self):
        _, _, o = self.c.post("/api/orders")
        oid = o["order"]["id"]
        tiff = build_tiff([bytes(CELLS)])
        status, _, err = self.c.request(
            "POST", "/api/orders/%s/tiff" % oid, raw=tiff)
        self.assertEqual(status, 400)
        self.assertEqual(err["error"], "TIFF_ALL_ZERO")
        self.assertEqual(err["page"], 0)
        self.assertIn("offset", err)
        # Order stays active and empty.
        _, _, detail = self.c.get("/api/orders/%s" % oid)
        self.assertEqual(detail["order"]["staged_count"], 0)
        self.c.post("/api/orders/%s/void" % oid)

    def test_03_malformed_tiff_reports_page_and_byte_offset(self):
        _, _, o = self.c.post("/api/orders")
        oid = o["order"]["id"]
        bad = build_tiff([grid_with({(0, 0): 1})], bits=16)
        status, _, err = self.c.request(
            "POST", "/api/orders/%s/tiff" % oid, raw=bad)
        self.assertEqual(status, 400)
        self.assertEqual(err["error"], "TIFF_BAD_SPEC")
        self.assertEqual(err["page"], 0)
        self.assertIsInstance(err["offset"], int)
        self.c.post("/api/orders/%s/void" % oid)

    def test_04_decompress_cap_too_small_rejected(self):
        _, _, o = self.c.post("/api/orders")
        oid = o["order"]["id"]
        tiff = build_tiff([grid_with({(i, 0): i + 1 for i in range(10)})])
        status, _, err = self.c.request(
            "POST", "/api/orders/%s/tiff?decompress_cap=1024" % oid, raw=tiff)
        self.assertEqual(status, 400)
        self.assertEqual(err["error"], "TIFF_DECOMPRESS_LIMIT")
        self.assertEqual(err["page"], 0)
        self.c.post("/api/orders/%s/void" % oid)

    def test_05_download_roundtrip_is_valid_multipage_tiff(self):
        # Build two more versions so an interval [0,2] spans three pages.
        for v in (2, 3):
            _, _, o = self.c.post("/api/orders")
            oid = o["order"]["id"]
            page = grid_with({(v, 0): v * 11})
            self.c.request("POST", "/api/orders/%s/tiff" % oid,
                           raw=build_tiff([page],
                                          compression=COMPRESSION_NONE))
            _, _, m = self.c.post("/api/orders/%s/merge" % oid)
            self.assertEqual(m["merged_version"], v)
        status, hdr, blob = self.c.request(
            "GET", "/api/retention/download?from=0&to=2")
        self.assertEqual(status, 200)
        self.assertEqual(hdr["Content-Type"], "image/tiff")
        self.assertEqual(hdr["X-Retained-Pages"], "3")
        self.assertEqual(int(hdr["Content-Length"]), len(blob))
        # The streamed archive must re-parse as a valid multi-page TIFF.
        fd, path = tempfile.mkstemp(suffix=".tif")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
            with open(path, "rb") as fh:
                staged = {}
                summary = parse_multipage_tiff(fh, staged, None)
            self.assertEqual(summary["pages"], 3)
            self.assertEqual(summary["compression"], 32773)
        finally:
            os.remove(path)

    def test_06_purged_version_download_410(self):
        _, _, wm = self.c.request(
            "POST", "/api/retention/water-mark",
            body={"water_mark": 2})
        self.assertTrue(wm["ok"])
        self.c.post("/api/compact")
        status, _, err = self.c.request(
            "GET", "/api/retention/download?from=0&to=1")
        self.assertEqual(status, 410)
        self.assertEqual(err["error"], "VERSION_PURGED")

    def test_07_water_mark_cannot_move_down(self):
        status, _, err = self.c.request(
            "POST", "/api/retention/water-mark", body={"water_mark": 1})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "WATER_MARK_REGRESSION")

    def test_08_bad_decompress_cap_400(self):
        _, _, o = self.c.post("/api/orders")
        oid = o["order"]["id"]
        tiff = build_tiff([grid_with({(0, 0): 1})])
        status, _, err = self.c.request(
            "POST", "/api/orders/%s/tiff?decompress_cap=abc" % oid, raw=tiff)
        self.assertEqual(status, 400)
        self.assertEqual(err["error"], "BAD_DECOMPRESS_CAP")
        self.c.post("/api/orders/%s/void" % oid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
