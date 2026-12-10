"""Real-process SIGKILL/restart durability for TIFF intake + retention.

Drives TIFF staging, merges (which append PackBits retention frames), water
mark changes and compaction over HTTP, kills the server with SIGKILL (possibly
leaving a torn archive/WAL tail), then restarts against the same volume and
asserts confirmed state survives, purged versions stay purged and voided
orders never resurrect.
"""
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER_PY = os.path.abspath(os.path.join(HERE, "..", "app", "server.py"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tests.tiff_fixtures import build_tiff, grid_with  # noqa: E402


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http(base, method, path, body=None, raw=None, timeout=15):
    headers = {}
    data = None
    if raw is not None:
        data = raw
        headers["Content-Type"] = "application/octet-stream"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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


def wait_healthy(base, proc, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("server exited early rc=%s" % proc.returncode)
        try:
            st, data = http(base, "GET", "/healthz", timeout=2)
            if st == 200 and data.get("ok"):
                return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("server never became healthy")


class TiffRestartTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp(prefix="gsb-tiff-restart-")
        self.port = free_port()
        self.base = "http://127.0.0.1:%d" % self.port
        self.log_fh = open(os.path.join(self.data_dir, "server.log"), "wb")
        self.proc = None

    def tearDown(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill(); self.proc.wait()
        self.log_fh.close()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-u", SERVER_PY,
             "--host", "127.0.0.1", "--port", str(self.port),
             "--data-dir", self.data_dir],
            stdout=self.log_fh, stderr=subprocess.STDOUT,
            cwd=os.path.dirname(SERVER_PY))
        wait_healthy(self.base, self.proc)

    def kill(self):
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(timeout=10)
        self.proc = None

    def _tiff_order(self, i):
        _, o = http(self.base, "POST", "/api/orders", {})
        oid = o["order"]["id"]
        page = grid_with({(i % 128, 0): (i % 200) + 1})
        st, r = http(self.base, "POST",
                     "/api/orders/%s/tiff" % oid,
                     raw=build_tiff([page]))
        assert st == 200, r
        _, m = http(self.base, "POST", "/api/orders/%s/merge" % oid, {})
        return oid, m["merged_version"]

    def test_kill_restart_keeps_retention_water_and_voids(self):
        self.start()
        # Cycle 1: three TIFF merges, a voided order, then water mark+compact.
        for i in range(3):
            self._tiff_order(i)
        _, o = http(self.base, "POST", "/api/orders", {})
        void_id = o["order"]["id"]
        http(self.base, "POST", "/api/orders/%s/tiff" % void_id,
             raw=build_tiff([grid_with({(5, 5): 9})]))
        st, v = http(self.base, "POST",
                     "/api/orders/%s/void" % void_id, {})
        self.assertEqual(st, 200)
        self.assertEqual(v["order"]["status"], "voided")

        http(self.base, "POST", "/api/retention/water-mark",
             {"water_mark": 2})
        _, comp = http(self.base, "POST", "/api/compact", {})
        self.assertLessEqual(comp["volume_bytes"], 1024 * 1024)
        retained_before = list(comp["retained_versions"])
        self.assertEqual(retained_before, [2, 3])

        self.kill()
        # Inject a torn retention-archive tail to prove damaged tails are
        # stripped without losing confirmed frames.
        arch = os.path.join(self.data_dir, "archives.bin")
        with open(arch, "ab") as fh:
            fh.write(b"GSBA" + struct.pack(">IIII", 999, 16384, 4096, 0xDEAD))
            fh.write(b"torn-payload")
            fh.flush()
            os.fsync(fh.fileno())

        # Cycle 2: restart and verify everything confirmed is retained.
        self.start()
        _, stt = http(self.base, "GET", "/api/status")
        self.assertEqual(stt["version"], 3)
        self.assertEqual(stt["water_mark"], 2)
        self.assertEqual(stt["retained_versions"], [2, 3])
        # Purged versions stay purged after restart.
        st, err = http(self.base, "GET",
                       "/api/retention/download?from=0&to=1")
        self.assertEqual(st, 410)
        self.assertEqual(err["error"], "VERSION_PURGED")
        # Voided order does not resurrect.
        st, od = http(self.base, "GET", "/api/orders/%s" % void_id)
        self.assertEqual(od["order"]["status"], "voided")
        st, err = http(self.base, "POST",
                       "/api/orders/%s/merge" % void_id, {})
        self.assertEqual(st, 409)
        self.assertEqual(err["error"], "ORDER_VOIDED")
        # Surviving retained versions still download and re-parse.
        st, blob = http(self.base, "GET",
                        "/api/retention/download?from=2&to=3")
        self.assertEqual(st, 200)
        fd, path = tempfile.mkstemp(suffix=".tif")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
            with open(path, "rb") as fh:
                summary = parse = __import__(
                    "tiffio", fromlist=["parse_multipage_tiff"]
                ).parse_multipage_tiff(fh, {}, None)
            self.assertEqual(summary["pages"], 2)
        finally:
            os.remove(path)

        # Cycle 3: another merge then a second hard restart.
        oid, ver = self._tiff_order(7)
        self.assertEqual(ver, 4)
        self.kill()
        self.start()
        _, stt = http(self.base, "GET", "/api/status")
        self.assertEqual(stt["version"], 4)
        self.assertEqual(stt["water_mark"], 2)
        self.assertIn(4, stt["retained_versions"])
        # New version 4 frame is downloadable.
        st, blob = http(self.base, "GET",
                        "/api/retention/download?from=4&to=4")
        self.assertEqual(st, 200)
        self.assertEqual(blob[:2], b"II")


if __name__ == "__main__":
    unittest.main(verbosity=2)
