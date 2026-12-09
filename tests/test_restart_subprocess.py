"""Real-process crash/restart durability test.

Launches ``app/server.py`` as a subprocess, drives a flow over HTTP, kills it
with SIGKILL (simulating a hard crash that may leave a torn WAL tail), then
restarts against the SAME data directory repeatedly and asserts that every
confirmed state survives with no half batches and no resurrected tombstones.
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


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_json(base, method, path, body=None, timeout=10):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8")
        try:
            return e.code, json.loads(text)
        except json.JSONDecodeError:
            return e.code, {}


def wait_healthy(base, proc, timeout=15):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("server exited early rc=%s" % proc.returncode)
        try:
            status, data = http_json(base, "GET", "/healthz", timeout=2)
            if status == 200 and data.get("ok"):
                return
        except Exception as exc:  # connection refused while booting
            last = exc
        time.sleep(0.2)
    raise RuntimeError("server did not become healthy: %r" % last)


class RestartDurabilityTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp(prefix="gsb-restart-")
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
                self.proc.kill()
                self.proc.wait()
        self.log_fh.close()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def start_server(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-u", SERVER_PY,
             "--host", "127.0.0.1", "--port", str(self.port),
             "--data-dir", self.data_dir],
            stdout=self.log_fh, stderr=subprocess.STDOUT,
            cwd=os.path.dirname(SERVER_PY),
        )
        wait_healthy(self.base, self.proc)

    def kill_hard(self):
        assert self.proc is not None
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(timeout=10)
        self.proc = None

    def append_torn_wal(self):
        wal = os.path.join(self.data_dir, "wal.log")
        with open(wal, "ab") as fh:
            fh.write(b"GSBW" + struct.pack(">II", 8192, 0x12345678))
            fh.write(b"torn-after-kill")
            fh.flush()
            os.fsync(fh.fileno())

    def test_kill_restart_cycles_preserve_confirmed_state(self):
        # ---- Cycle 1: open/stage/merge/compact, then hard kill ----
        self.start_server()
        status, st = http_json(self.base, "GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(st["version"], 0)

        _, o1 = http_json(self.base, "POST", "/api/orders", {})
        oid1 = o1["order"]["id"]
        self.assertEqual(oid1, "O-0001")
        _, r = http_json(self.base, "POST", "/api/orders/%s/stage" % oid1, {
            "changes": [{"x": 10, "y": 10, "v": 42},
                        {"x": 127, "y": 127, "v": 255}]})
        self.assertEqual(r["accepted"], 2)
        _, m = http_json(self.base, "POST", "/api/orders/%s/merge" % oid1, {})
        self.assertEqual(m["merged_version"], 1)
        _, comp = http_json(self.base, "POST", "/api/compact", {})
        self.assertLessEqual(comp["volume_bytes"], 1024 * 1024)

        self.kill_hard()
        # Leave incomplete bytes on the original volume before restart.
        self.append_torn_wal()

        # ---- Cycle 2: restart with same volume, verify + more writes ----
        self.start_server()
        _, st = http_json(self.base, "GET", "/api/status")
        self.assertEqual(st["version"], 1, st)
        self.assertLessEqual(st["volume_bytes"], 1024 * 1024)

        _, mp = http_json(self.base, "GET",
                          "/api/map/rect?x1=10&y1=10&x2=10&y2=10")
        self.assertEqual(mp["values"][0][0], 42)
        _, mp2 = http_json(self.base, "GET",
                           "/api/map/rect?x1=127&y1=127&x2=127&y2=127")
        self.assertEqual(mp2["values"][0][0], 255)

        # Retry of the confirmed merge returns the original version.
        _, retry = http_json(self.base, "POST",
                             "/api/orders/%s/merge" % oid1, {})
        self.assertEqual(retry["merged_version"], 1)
        self.assertTrue(retry["idempotent"])

        # New order at v1: stage + merge -> v2.
        _, o2 = http_json(self.base, "POST", "/api/orders", {})
        oid2 = o2["order"]["id"]
        self.assertEqual(o2["order"]["base_version"], 1)
        http_json(self.base, "POST", "/api/orders/%s/stage" % oid2,
                  {"changes": [{"x": 20, "y": 20, "v": 5}]})
        _, m2 = http_json(self.base, "POST",
                          "/api/orders/%s/merge" % oid2, {})
        self.assertEqual(m2["merged_version"], 2)

        # A third order is voided; its tombstone must survive.
        _, o3 = http_json(self.base, "POST", "/api/orders", {})
        oid3 = o3["order"]["id"]
        http_json(self.base, "POST", "/api/orders/%s/stage" % oid3,
                  {"changes": [{"x": 1, "y": 1, "v": 1}]})
        _, vv = http_json(self.base, "POST",
                          "/api/orders/%s/void" % oid3, {})
        self.assertEqual(vv["order"]["status"], "voided")
        http_json(self.base, "POST", "/api/compact", {})

        self.kill_hard()

        # ---- Cycle 3: second restart, all confirmed state retained ----
        self.start_server()
        _, st = http_json(self.base, "GET", "/api/status")
        self.assertEqual(st["version"], 2)
        self.assertEqual(st["active_order_count"], 0)
        self.assertLessEqual(st["volume_bytes"], 1024 * 1024)

        _, d1 = http_json(self.base, "GET", "/api/orders/%s" % oid1)
        self.assertEqual(d1["order"]["status"], "merged")
        self.assertEqual(d1["order"]["merged_version"], 1)
        _, d3 = http_json(self.base, "GET", "/api/orders/%s" % oid3)
        self.assertEqual(d3["order"]["status"], "voided")
        # Voided order must not be mergeable (no resurrection as active).
        code, err = http_json(self.base, "POST",
                              "/api/orders/%s/merge" % oid3, {})
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "ORDER_VOIDED")

        _, grid = http_json(self.base, "GET",
                            "/api/map/rect?x1=10&y1=10&x2=20&y2=20")
        # (10,10)=42 and (20,20)=5 inside the rectangle; rest empty.
        self.assertEqual(grid["values"][0][0], 42)
        self.assertEqual(grid["values"][10][10], 5)
        self.assertEqual(grid["counts"].get("42"), 1)
        self.assertEqual(grid["counts"].get("5"), 1)
        self.assertEqual(grid["counts"].get("0"), 11 * 11 - 2)

        # Service still serves the page after all restarts.
        with urllib.request.urlopen(self.base + "/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("晶圆中测", resp.read().decode("utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
