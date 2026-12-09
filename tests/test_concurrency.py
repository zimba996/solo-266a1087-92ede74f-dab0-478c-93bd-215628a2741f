"""Concurrent read/write/compaction stress over HTTP.

Compaction must not block or corrupt the service: worker orders merge on
distinct coordinates while readers query and the compaction endpoint is
invoked repeatedly. No 5xx may occur and the final committed state must be
exactly consistent.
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
from server import build_server  # noqa: E402


def call(base, method, path, body=None):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode()
            return resp.status, json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        text = e.read().decode()
        try:
            return e.code, json.loads(text)
        except json.JSONDecodeError:
            return e.code, {}


class ConcurrencyCompactionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="gsb-conc-")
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

    def test_writes_reads_and_compaction_interleave(self):
        errors = []
        n_workers = 16
        stop_readers = threading.Event()

        def worker(w):
            try:
                st, o = call(self.base, "POST", "/api/orders", {})
                if st != 201:
                    errors.append("open %s -> %s %s" % (w, st, o))
                    return
                oid = o["order"]["id"]
                # Distinct coordinate per worker => no cross-order conflict.
                x = w % 128
                y = w % 128
                st, r = call(self.base, "POST",
                             "/api/orders/%s/stage" % oid,
                             {"changes": [{"x": x, "y": y, "v": 100 + w}]})
                if st != 200:
                    errors.append("stage %s -> %s %s" % (oid, st, r))
                    return
                st, m = call(self.base, "POST",
                             "/api/orders/%s/merge" % oid, {})
                if st != 200:
                    errors.append("merge %s -> %s %s" % (oid, st, m))
            except Exception as exc:  # pragma: no cover
                errors.append("worker %s exception: %r" % (w, exc))

        def reader():
            try:
                while not stop_readers.is_set():
                    st, d = call(self.base, "GET",
                                 "/api/map/rect?x1=0&y1=0&x2=127&y2=127")
                    if st != 200 or d.get("total") != 16384:
                        errors.append("reader bad response %s" % st)
                        return
                    call(self.base, "GET", "/api/status")
            except Exception as exc:  # pragma: no cover
                errors.append("reader exception: %r" % exc)

        def compactor():
            try:
                for _ in range(6):
                    st, d = call(self.base, "POST", "/api/compact", {})
                    if st != 200 or not d.get("ok"):
                        errors.append("compact -> %s %s" % (st, d))
            except Exception as exc:  # pragma: no cover
                errors.append("compactor exception: %r" % exc)

        readers = [threading.Thread(target=reader) for _ in range(4)]
        for t in readers:
            t.start()
        ct = threading.Thread(target=compactor)
        ct.start()

        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            list(pool.map(worker, range(n_workers)))

        ct.join()
        stop_readers.set()
        for t in readers:
            t.join(timeout=10)

        self.assertEqual(errors, [])

        st, status = call(self.base, "GET", "/api/status")
        self.assertEqual(st, 200)
        self.assertEqual(status["version"], n_workers)
        self.assertEqual(status["active_order_count"], 0)

        # Every worker's distinct coordinate carries its grade.
        for w in range(n_workers):
            x = y = w % 128
            st, rect = call(self.base, "GET",
                            "/api/map/rect?x1=%d&y1=%d&x2=%d&y2=%d"
                            % (x, y, x, y))
            self.assertEqual(st, 200)
            self.assertEqual(rect["values"][0][0], 100 + w)

        # Final compaction with no in-flight orders must be <= 1 MiB and the
        # state must survive a Store reopen (simulated via new Store on disk
        # is not possible while server holds the fd; instead compact + check
        # the API-reported bytes).
        st, comp = call(self.base, "POST", "/api/compact", {})
        self.assertEqual(st, 200)
        self.assertLessEqual(comp["volume_bytes"], 1024 * 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
