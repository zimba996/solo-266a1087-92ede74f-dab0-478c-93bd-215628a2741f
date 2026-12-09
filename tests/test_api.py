"""Black-box HTTP tests against the real ThreadingHTTPServer."""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import APP_DIR  # noqa: E402

sys.path.insert(0, APP_DIR)
from server import build_server  # noqa: E402


class HttpClient:
    def __init__(self, base):
        self.base = base

    def request(self, method, path, body=None, raw=None):
        url = self.base + path
        data = None
        headers = {}
        if raw is not None:
            data = raw if isinstance(raw, bytes) else raw.encode()
            headers["Content-Type"] = "application/json"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                text = resp.read().decode("utf-8")
                return resp.status, dict(resp.headers), json.loads(text) if text else {}
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8")
            try:
                payload = json.loads(text) if text else {}
            except json.JSONDecodeError:
                payload = {"raw": text}
            return e.code, dict(e.headers), payload

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=None):
        return self.request("POST", path, body=body if body is not None else {})


class HttpApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="gsb-http-")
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

    def test_01_health_and_index(self):
        status, _, data = self.c.get("/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        with urllib.request.urlopen(self.c.base + "/", timeout=5) as r:
            page = r.read().decode("utf-8")
            ctype = r.headers.get("Content-Type", "")
        self.assertEqual(r.status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("晶圆中测", page)
        self.assertIn("在线压实", page)
        with urllib.request.urlopen(self.c.base + "/app.js", timeout=5) as r:
            js = r.read().decode("utf-8")
            ctype = r.headers.get("Content-Type", "")
        self.assertEqual(status, 200)
        self.assertIn("javascript", ctype)
        self.assertIn("submitBatch", js)
        with urllib.request.urlopen(self.c.base + "/styles.css", timeout=5) as r:
            css = r.read().decode("utf-8")
        self.assertIn("gridCanvas", css)

    def test_02_initial_status(self):
        status, _, st = self.c.get("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(st["version"], 0)
        self.assertEqual(st["active_order_count"], 0)
        self.assertGreaterEqual(st["volume_bytes"], 0)
        # Alias.
        status, _, st2 = self.c.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(st2["version"], 0)

    def test_03_order_lifecycle_and_rect_counts(self):
        status, _, o = self.c.post("/api/orders")
        self.assertEqual(status, 201)
        oid = o["order"]["id"]
        self.assertEqual(o["order"]["base_version"], 0)

        status, _, r = self.c.post("/api/orders/%s/stage" % oid, {
            "changes": [
                {"x": 0, "y": 0, "grade": 10},
                {"x": 1, "y": 0, "code": 20},
                {"x": 0, "y": 1, "value": 0},
            ],
            "batch_id": "batch-http-1",
        })
        self.assertEqual(status, 200, r)
        self.assertEqual(r["accepted"], 3)
        self.assertEqual(r["staged_count"], 3)

        # Idempotent batch key returns the same effect without extra batch.
        status, _, r2 = self.c.post("/api/orders/%s/staging" % oid, {
            "items": [{"x": 0, "y": 0, "grade": 10}],
            "batch_id": "batch-http-1",
        })
        self.assertEqual(status, 200)
        self.assertTrue(r2["idempotent"])
        self.assertEqual(r2["order"]["batch_count"], 1)

        # Order rectangle via alias /view with closed interval.
        status, _, view = self.c.get(
            "/api/orders/%s/view?x1=0&y1=0&x2=1&y2=1" % oid)
        self.assertEqual(status, 200, view)
        self.assertEqual(view["scope"], "order")
        self.assertEqual(view["values"], [[10, 20], [0, 0]])
        self.assertEqual(view["counts"], {"0": 2, "10": 1, "20": 1})

        # Base rectangle still all empty at v0 (order not merged).
        status, _, base = self.c.get("/api/map/rect?x1=0&y1=0&x2=1&y2=1")
        self.assertEqual(base["counts"], {"0": 4})
        self.assertEqual(base["version"], 0)

        # Merge -> version 1.
        status, _, m = self.c.post("/api/orders/%s/merge" % oid, {})
        self.assertEqual(status, 200, m)
        self.assertEqual(m["merged_version"], 1)
        # Retry returns original version.
        status, _, m2 = self.c.post("/api/orders/%s/merge" % oid, {})
        self.assertEqual(status, 200)
        self.assertEqual(m2["merged_version"], 1)
        self.assertTrue(m2["idempotent"])

        status, _, base1 = self.c.get("/api/map?x1=0&y1=0&x2=1&y2=1")
        self.assertEqual(base1["version"], 1)
        self.assertEqual(base1["values"], [[10, 20], [0, 0]])
        self.assertEqual(base1["counts"], {"0": 2, "10": 1, "20": 1})

    def test_04_batch_rejections_over_http(self):
        _, _, o = self.c.post("/api/orders")
        oid = o["order"]["id"]
        # Duplicate coordinates in one batch -> 400 and whole batch rejected.
        status, _, err = self.c.post("/api/orders/%s/stage" % oid, {
            "changes": [{"x": 9, "y": 9, "v": 1}, {"x": 9, "y": 9, "v": 2}],
        })
        self.assertEqual(status, 400)
        self.assertEqual(err["error"], "DUPLICATE_COORDINATE")
        self.assertEqual(len(err["duplicates"]), 1)
        detail = self.c.get("/api/orders/%s" % oid)[2]["order"]
        self.assertEqual(detail["staged_count"], 0)
        self.assertEqual(detail["batch_count"], 0)

        # Out of range -> 400.
        status, _, err2 = self.c.post("/api/orders/%s/batches" % oid, {
            "changes": [{"x": 128, "y": 0, "v": 1}],
        })
        self.assertEqual(status, 400)
        self.assertEqual(err2["error"], "OUT_OF_RANGE")

        # Unknown order -> 404.
        status, _, err3 = self.c.post("/api/orders/O-9999/stage",
                                      {"changes": [{"x": 0, "y": 0, "v": 1}]})
        self.assertEqual(status, 404)
        self.assertEqual(err3["error"], "ORDER_NOT_FOUND")

        # Clean up: rejected batches leave the order active but empty; void it
        # so later compaction tests run with no in-flight orders.
        status, _, v = self.c.post("/api/orders/%s/void" % oid, {})
        self.assertEqual(status, 200, v)

    def test_05_conflict_flow_over_http(self):
        # O-A opened at current version (now v1 from test_03 — tests share
        # the server/class store; ordering is by method name alphabetical:
        # test_01..test_05 runs in definition order? unittest sorts methods
        # alphabetically: 01,02,03,04,05 — yes).
        _, _, oa = self.c.post("/api/orders")
        a = oa["order"]["id"]
        _, _, ob = self.c.post("/api/orders")
        b = ob["order"]["id"]
        # Both bind the same current version V.
        status, _, sa = self.c.get("/api/orders/%s" % a)
        base_v = sa["order"]["base_version"]
        self.assertEqual(sa["order"]["base_version"],
                         self.c.get("/api/status")[2]["version"])

        self.c.post("/api/orders/%s/stage" % a,
                    {"changes": [{"x": 70, "y": 71, "v": 123}]})
        status, _, ma = self.c.post("/api/orders/%s/merge" % a, {})
        self.assertEqual(status, 200, ma)
        new_v = ma["merged_version"]
        self.assertEqual(new_v, base_v + 1)

        self.c.post("/api/orders/%s/stage" % b, {
            "changes": [{"x": 70, "y": 71, "v": 200},
                        {"x": 1, "y": 2, "v": 3}]})
        status, _, conflict = self.c.post("/api/orders/%s/merge" % b, {})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"], "MERGE_CONFLICT")
        self.assertEqual(conflict["conflict_count"], 1)
        c = conflict["conflicts"][0]
        self.assertEqual((c["x"], c["y"]), (70, 71))
        self.assertEqual(c["last_version"], new_v)
        self.assertEqual(c["last_order_id"], a)

        # Base untouched.
        _, _, mp = self.c.get("/api/map/rect?x1=70&y1=71&x2=70&y2=71")
        self.assertEqual(mp["values"][0][0], 123)
        self.assertEqual(mp["version"], new_v)
        # Conflict order still active and queryable.
        status, _, bd = self.c.get("/api/orders/%s" % b)
        self.assertEqual(status, 200)
        self.assertEqual(bd["order"]["status"], "active")
        # Void works.
        status, _, vv = self.c.post("/api/orders/%s/void" % b, {})
        self.assertEqual(status, 200)
        self.assertEqual(vv["order"]["status"], "voided")
        # Merge after void -> 409.
        status, _, ev = self.c.post("/api/orders/%s/merge" % b, {})
        self.assertEqual(status, 409)
        self.assertEqual(ev["error"], "ORDER_VOIDED")

    def test_06_empty_order_merge_and_compact_size(self):
        _, _, o = self.c.post("/api/orders")
        oid = o["order"]["id"]
        status, _, err = self.c.post("/api/orders/%s/merge" % oid, {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "EMPTY_ORDER")
        self.c.post("/api/orders/%s/void" % oid, {})

        # Ensure every order is terminal before the size assertion.
        st = self.c.get("/api/status")[2]
        for active in st["active_orders"]:
            self.c.post("/api/orders/%s/void" % active["id"], {})
        st_before = self.c.get("/api/status")[2]
        self.assertEqual(st_before["active_order_count"], 0)

        # Compaction with no in-flight orders must keep the volume at or
        # below 1 MiB.
        status, _, comp = self.c.post("/api/compact", {})
        self.assertEqual(status, 200, comp)
        self.assertEqual(comp["active_order_count"], 0)
        self.assertLessEqual(comp["volume_bytes"], 1024 * 1024)
        st_after = self.c.get("/api/status")[2]
        self.assertLessEqual(st_after["volume_bytes"], 1024 * 1024)
        self.assertEqual(st_after["version"], comp["version"])

    def test_07_generic_query_endpoint_and_cors(self):
        status, _, q = self.c.post("/api/query", {
            "scope": "base", "x1": 0, "y1": 0, "x2": 0, "y2": 0})
        self.assertEqual(status, 200)
        self.assertEqual(q["scope"], "base")
        # CORS preflight.
        req = urllib.request.Request(self.c.base + "/api/status", method="OPTIONS")
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

    def test_08_unknown_route_404_json(self):
        status, _, err = self.c.get("/api/nope")
        self.assertEqual(status, 404)
        self.assertFalse(err["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
