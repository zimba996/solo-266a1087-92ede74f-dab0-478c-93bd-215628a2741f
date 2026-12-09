#!/usr/bin/env python3
"""Chaos / crash-consistency drill for the wafer inspection server.

Runs several cycles against the SAME data directory:

  1. start the real server subprocess on a fresh port;
  2. hammer it with a mixed workload (open / stage / merge / void / query /
     compact) from one worker thread;
  3. SIGKILL the server at a random instant (possibly mid-request / mid-write
     or mid-compaction);
  4. restart on the same volume and verify every *confirmed* fact survives,
     merge re-submission returns the original version, voids stay voided,
     and no HTTP 5xx ever occurs;
  5. finally open the Store directly, check internal invariants and the
     <= 1 MiB compaction bound with no in-flight orders.

This script is a developer/verification drill, not part of the default unit
suite. Run: python3 scripts/chaos_restart.py
"""
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
SERVER_PY = os.path.join(REPO, "app", "server.py")
APP_DIR = os.path.join(REPO, "app")
sys.path.insert(0, APP_DIR)

CYCLES = int(os.environ.get("CHAOS_CYCLES", "6"))
WORK_SECONDS = float(os.environ.get("CHAOS_WORK_SECONDS", "2.5"))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Client:
    def __init__(self, base):
        self.base = base
        self.http_5xx = []

    def call(self, method, path, body=None, timeout=2.0):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read().decode()
                payload = json.loads(text) if text else {}
                if r.status >= 500:
                    self.http_5xx.append((method, path, r.status, payload))
                return r.status, payload
        except urllib.error.HTTPError as e:
            text = e.read().decode()
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                payload = {}
            if e.code >= 500:
                self.http_5xx.append((method, path, e.code, payload))
            return e.code, payload
        except Exception as exc:  # connection killed mid-flight is expected
            return None, {"_conn_error": repr(exc)}


def wait_healthy(base, proc, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("server exited rc=%s" % proc.returncode)
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError("server never became healthy")


def start_server(data_dir, port, log_fh):
    proc = subprocess.Popen(
        [sys.executable, "-u", SERVER_PY, "--host", "127.0.0.1",
         "--port", str(port), "--data-dir", data_dir],
        cwd=APP_DIR, stdout=log_fh, stderr=subprocess.STDOUT)
    wait_healthy("http://127.0.0.1:%d" % port, proc)
    return proc


def workload(base, ledger, stop_at):
    """Sequential mixed workload; records only confirmed (2xx) facts."""
    c = Client(base)
    rng = random.Random(1234 + int(time.time()) % 1000)
    seq = 0
    pool = [(x, y) for x in range(0, 16) for y in range(0, 16)]  # overlap pool
    while time.time() < stop_at:
        seq += 1
        action = rng.choice(["open", "stage", "stage", "merge", "void",
                             "query", "compact"])
        try:
            if action == "open":
                st, d = c.call("POST", "/api/orders", {})
                if st == 201 and d.get("order", {}).get("id"):
                    oid = d["order"]["id"]
                    ledger["orders"].setdefault(oid, {
                        "base_version": d["order"]["base_version"],
                        "status": "active"})
                    ledger["events"].append(("open", oid))
            elif action in ("stage", "merge", "void") and ledger["orders"]:
                oid = rng.choice(list(ledger["orders"].keys()))
                state = ledger["orders"][oid]
                if action == "stage" and state["status"] == "active":
                    n = rng.randint(1, 4)
                    changes = []
                    for _ in range(n):
                        x, y = rng.choice(pool)
                        v = rng.choice([0, 1, 2, 7, 50, 255])
                        changes.append({"x": x, "y": y, "v": v})
                    bid = "chaos-%s-%d" % (oid, seq)
                    st, d = c.call("POST",
                                   "/api/orders/%s/stage" % oid,
                                   {"changes": changes, "batch_id": bid})
                    if st == 200:
                        state["staged"] = d.get("staged_count",
                                                state.get("staged", 0))
                        ledger["events"].append(("stage", oid, n))
                elif action == "merge" and state["status"] == "active":
                    st, d = c.call("POST",
                                   "/api/orders/%s/merge" % oid, {})
                    if st == 200:
                        state["status"] = "merged"
                        state["merged_version"] = d.get("merged_version")
                        ledger["events"].append(
                            ("merge", oid, d.get("merged_version")))
                    elif st == 409 and d.get("error") == "MERGE_CONFLICT":
                        # Expected under overlap; order stays active.
                        ledger["events"].append(("conflict", oid,
                                                 d.get("conflict_count")))
                    elif st == 409 and d.get("error") == "EMPTY_ORDER":
                        ledger["events"].append(("empty-reject", oid))
                elif action == "void" and state["status"] == "active":
                    st, d = c.call("POST",
                                   "/api/orders/%s/void" % oid, {})
                    if st == 200:
                        state["status"] = "voided"
                        ledger["events"].append(("void", oid))
            elif action == "query":
                x1 = rng.randint(0, 120); y1 = rng.randint(0, 120)
                x2 = min(127, x1 + rng.randint(0, 12))
                y2 = min(127, y1 + rng.randint(0, 12))
                st, d = c.call("GET",
                               "/api/map/rect?x1=%d&y1=%d&x2=%d&y2=%d"
                               % (x1, y1, x2, y2))
                if st == 200 and d.get("total") != (x2 - x1 + 1) * (y2 - y1 + 1):
                    ledger["anomalies"].append("bad rect total")
            elif action == "compact":
                st, d = c.call("POST", "/api/compact", {})
                if st == 200:
                    ledger["last_compact_bytes"] = d.get("volume_bytes")
                elif st is not None:
                    # HTTP error responses are real findings; st is None
                    # means the connection died because the drill SIGKILLed
                    # the server mid-request (expected).
                    ledger["anomalies"].append("compact status %s" % st)
        except Exception as exc:  # pragma: no cover - drill harness
            ledger["anomalies"].append("workload exc %r" % exc)
    ledger["http_5xx"].extend(c.http_5xx)


def verify_after_restart(base, ledger, cycle):
    c = Client(base)
    st, status = c.call("GET", "/api/status")
    assert st == 200, (cycle, st, status)
    for oid, fact in ledger["orders"].items():
        st, d = c.call("GET", "/api/orders/%s" % oid)
        assert st == 200, (cycle, oid, st, d)
        remote = d["order"]["status"]
        if fact["status"] == "merged":
            assert remote == "merged", (cycle, oid, remote, fact)
            assert d["order"]["merged_version"] == fact["merged_version"], \
                (cycle, oid, d["order"], fact)
            st2, m = c.call("POST", "/api/orders/%s/merge" % oid, {})
            assert st2 == 200 and m.get("merged_version") == fact["merged_version"], \
                (cycle, oid, st2, m)
        elif fact["status"] == "voided":
            assert remote == "voided", (cycle, oid, remote)
            st2, m = c.call("POST", "/api/orders/%s/merge" % oid, {})
            assert st2 == 409 and m.get("error") == "ORDER_VOIDED", (cycle, oid, m)
        else:
            # The fact was "active" at the last confirmed response, but a
            # SIGKILL may have landed after the server committed a merge/void
            # whose response was lost. Reconcile that ambiguous case; any
            # other remote state is fine as long as it is coherent.
            if remote == "merged":
                fact["status"] = "merged"
                fact["merged_version"] = d["order"]["merged_version"]
                st2, m = c.call("POST", "/api/orders/%s/merge" % oid, {})
                assert st2 == 200 and m.get("merged_version") == fact["merged_version"]
            elif remote == "voided":
                fact["status"] = "voided"
                st2, m = c.call("POST", "/api/orders/%s/merge" % oid, {})
                assert st2 == 409 and m.get("error") == "ORDER_VOIDED"
            else:
                assert remote == "active", (cycle, oid, remote)
                st2, v = c.call("GET", "/api/orders/%s/rect" % oid)
                assert st2 == 200, (cycle, oid, st2, v)
    assert not ledger["http_5xx"], ("HTTP 5xx observed: %r" % ledger["http_5xx"][:3])


def main():
    data_dir = tempfile.mkdtemp(prefix="gsb-chaos-")
    log_path = os.path.join(data_dir, "server.log")
    log_fh = open(log_path, "wb")
    ledger = {"orders": {}, "events": [], "anomalies": [], "http_5xx": []}
    proc = None
    try:
        for cycle in range(1, CYCLES + 1):
            port = free_port()
            base = "http://127.0.0.1:%d" % port
            proc = start_server(data_dir, port, log_fh)
            stop_at = time.time() + WORK_SECONDS
            wt = threading.Thread(target=workload, args=(base, ledger, stop_at))
            wt.start()
            # Kill at a random point while the workload is in flight.
            kill_delay = random.uniform(0.3, max(0.4, WORK_SECONDS - 0.2))
            time.sleep(kill_delay)
            if proc.poll() is None:
                proc.send_signal(signal.SIGKILL)
                proc.wait(timeout=10)
            wt.join(timeout=15)
            proc = None
            time.sleep(0.3)

            port2 = free_port()
            base2 = "http://127.0.0.1:%d" % port2
            proc = start_server(data_dir, port2, log_fh)
            verify_after_restart(base2, ledger, cycle)
            print("cycle %d/%d OK: %d known orders, %d events, version=%s"
                  % (cycle, CYCLES, len(ledger["orders"]),
                     len(ledger["events"]),
                     Client(base2).call("GET", "/api/status")[1].get("version")),
                  flush=True)
            # Leave the server running for the next cycle? Kill it cleanly so
            # the next cycle starts a fresh process on the same volume.
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.wait()
            proc = None
            time.sleep(0.3)

        if ledger["anomalies"]:
            raise AssertionError("drill anomalies: %r" % ledger["anomalies"][:10])
        if ledger["http_5xx"]:
            raise AssertionError("HTTP 5xx: %r" % ledger["http_5xx"][:5])

        # Direct Store invariants with no server running.
        from store import Store, GRID_SIZE  # noqa
        s = Store(data_dir)
        assert all(0 <= v <= 255 for v in s.grid), "grid code out of range"
        assert max(s.coord_ver, default=0) <= s.version
        for oid, o in s.orders.items():
            assert o.status in ("active", "merged", "voided")
            if o.status == "merged":
                assert o.merged_version is not None and o.merged_version <= s.version
        # Void every active order, compact, and check the 1 MiB bound.
        for oid, o in list(s.orders.items()):
            if o.status == "active":
                s.void_order(oid)
        res = s.compact()
        assert res["active_order_count"] == 0
        assert res["volume_bytes"] <= 1024 * 1024, res["volume_bytes"]
        final_version = s.version
        final_volume = res["volume_bytes"]
        s.close()
        s2 = Store(data_dir)
        assert s2.version == final_version
        assert all(0 <= v <= 255 for v in s2.grid)
        assert s2.volume_bytes() <= 1024 * 1024
        s2.close()
        print("\nCHAOS DRILL PASSED: cycles=%d orders=%d events=%d; "
              "final version=%s compact volume=%d B"
              % (CYCLES, len(ledger["orders"]), len(ledger["events"]),
                 final_version, final_volume))
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
        log_fh.close()
        shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
