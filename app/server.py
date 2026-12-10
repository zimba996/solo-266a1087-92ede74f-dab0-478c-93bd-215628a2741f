"""HTTP front door for the wafer multi-order inspection web app.

Stdlib-only server (no third-party dependencies). The canonical JSON contract
is documented in /workspace/API.md; several common aliases are accepted so
the service is robust to different client conventions.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

try:  # support both ``python -m app.server`` and ``python app/server.py``
    from .store import GRID_SIZE, Store, StoreError
    from . import archive as arch
    from .tiffio import build_retrieval_header, retrieval_total_size, IFD_SIZE
except ImportError:  # pragma: no cover
    from store import GRID_SIZE, Store, StoreError  # type: ignore
    import archive as arch  # type: ignore
    from tiffio import (  # type: ignore
        build_retrieval_header, retrieval_total_size, IFD_SIZE)

# Largest raw scanner upload accepted on the wire (hard guard).
MAX_TIFF_UPLOAD_BYTES = int(
    os.environ.get("MAX_TIFF_UPLOAD_BYTES", str(32 * 1024 * 1024)))
# Default / maximum decompressed-byte budget per scan package.
DEFAULT_DECOMPRESS_CAP = int(
    os.environ.get("DEFAULT_DECOMPRESS_CAP", str(16 * 1024 * 1024)))
MAX_DECOMPRESS_CAP = int(
    os.environ.get("MAX_DECOMPRESS_CAP", str(64 * 1024 * 1024)))
SPOOL_CHUNK = 64 * 1024
DOWNLOAD_CHUNK = 64 * 1024

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}
STATIC_SUBDIR = {
    "app.js": ("app.js", "application/javascript; charset=utf-8"),
    "styles.css": ("styles.css", "text/css; charset=utf-8"),
    "index.html": ("index.html", "text/html; charset=utf-8"),
    "favicon.svg": ("favicon.svg", "image/svg+xml"),
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("wafer-web")


def extract_rect(src: Dict[str, Any], body: Optional[Dict[str, Any]]
                 ) -> Tuple[Any, Any, Any, Any]:
    """Extract closed-interval rectangle bounds from query + JSON body."""
    merged: Dict[str, Any] = dict(src)
    if isinstance(body, dict):
        for key, value in body.items():
            if key in ("rect", "rectangle", "bounds", "range"):
                if isinstance(value, (list, tuple)) and len(value) == 4:
                    for name, val in zip(("x1", "y1", "x2", "y2"), value):
                        merged.setdefault(name, val)
                elif isinstance(value, dict):
                    for name in ("x1", "y1", "x2", "y2", "min_x", "min_y",
                                 "max_x", "max_y"):
                        if name in value:
                            merged.setdefault(name, value[name])
            elif key in ("x1", "y1", "x2", "y2", "min_x", "min_y",
                         "max_x", "max_y", "left", "top", "right", "bottom",
                         "x", "y", "width", "height", "w", "h"):
                merged.setdefault(key, value)

    def first(*names: str) -> Any:
        for name in names:
            if name in merged and merged[name] is not None and merged[name] != "":
                return merged[name]
        return None

    x1 = first("x1", "min_x", "left", "x")
    y1 = first("y1", "min_y", "top", "y")
    x2 = first("x2", "max_x", "right")
    y2 = first("y2", "max_y", "bottom")
    width = first("width", "w")
    height = first("height", "h")

    if x1 is None:
        x1 = 0
    if y1 is None:
        y1 = 0
    if x2 is None and width is not None:
        x2 = _as_int(width, "width") - 1 + _as_int(x1, "x1")
    if y2 is None and height is not None:
        y2 = _as_int(height, "height") - 1 + _as_int(y1, "y1")
    if x2 is None:
        x2 = GRID_SIZE - 1
    if y2 is None:
        y2 = GRID_SIZE - 1
    return x1, y1, x2, y2


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise StoreError("BAD_RECT", "参数 %s 必须是整数" % name, 400)
    try:
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError
            return int(value)
        return int(value)
    except (TypeError, ValueError):
        raise StoreError("BAD_RECT", "参数 %s 必须是整数" % name, 400)


class WaferHandler(BaseHTTPRequestHandler):
    server_version = "WaferInspect/1.0"
    protocol_version = "HTTP/1.1"

    # ---- helpers -----------------------------------------------------

    @property
    def store(self) -> Store:
        return self.server.store  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, status: int, obj: Dict[str, Any]) -> None:
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type",
                             "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_static(self, rel: str, ctype: str) -> None:
        # Resolve inside STATIC_DIR and refuse traversal.
        name = os.path.basename(rel)
        if name not in STATIC_SUBDIR:
            self._send_json(404, {"ok": False, "error": "NOT_FOUND",
                                  "message": "未知静态资源"})
            return
        path = os.path.join(STATIC_DIR, name)
        if not os.path.isfile(path):
            self._send_json(404, {"ok": False, "error": "NOT_FOUND",
                                  "message": "静态资源缺失: %s" % name})
            return
        try:
            with open(path, "rb") as fh:
                body = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 64 * 1024 * 1024:
            raise StoreError("PAYLOAD_TOO_LARGE", "请求体过大", 413)
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise StoreError("BAD_JSON", "请求体不是合法 JSON", 400)
        if not isinstance(parsed, dict):
            # Allow a bare JSON array of changes for stage endpoints.
            return {"_bare": parsed}
        return parsed

    def _decompress_cap(self, query: Dict[str, str]) -> Optional[int]:
        """Resolve the decompressed-byte budget from query/header/body."""
        raw = (query.get("decompress_cap") or query.get("cap")
               or self.headers.get("X-Decompress-Cap")
               or self.headers.get("X-Decompress-Limit"))
        if raw is None or raw == "":
            return DEFAULT_DECOMPRESS_CAP
        try:
            cap = int(raw)
        except (TypeError, ValueError):
            raise StoreError("BAD_DECOMPRESS_CAP",
                             "解压字节上限必须是整数: %r" % raw, 400)
        if cap <= 0:
            raise StoreError("BAD_DECOMPRESS_CAP",
                             "解压字节上限必须为正整数", 400)
        if cap > MAX_DECOMPRESS_CAP:
            raise StoreError(
                "DECOMPRESS_CAP_TOO_LARGE",
                "解压字节上限 %d 超过服务端允许最大值 %d"
                % (cap, MAX_DECOMPRESS_CAP), 400,
                {"cap": cap, "max_cap": MAX_DECOMPRESS_CAP})
        return cap

    def _spool_binary_body(self) -> Tuple[int, str]:
        """Stream the request body into a fresh temp file (bounded RAM).

        Returns ``(content_length, temp_path)``. The caller always removes
        the temp file. Reads at most ``MAX_TIFF_UPLOAD_BYTES`` and rejects
        oversized/truncated requests without buffering them in memory.
        """
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise StoreError("EMPTY_BODY", "扫描包请求体为空", 400)
        if length > MAX_TIFF_UPLOAD_BYTES:
            raise StoreError(
                "PAYLOAD_TOO_LARGE",
                "扫描包 %d 字节超过上传上限 %d"
                % (length, MAX_TIFF_UPLOAD_BYTES), 413,
                {"length": length, "max_length": MAX_TIFF_UPLOAD_BYTES})
        fd, tmp_path = tempfile.mkstemp(prefix="tiff-in-", suffix=".bin",
                                        dir=self.store.data_dir)
        received = 0
        try:
            with os.fdopen(fd, "wb") as out:
                while received < length:
                    chunk = self.rfile.read(
                        min(SPOOL_CHUNK, length - received))
                    if not chunk:
                        break
                    out.write(chunk)
                    received += len(chunk)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
        if received != length:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise StoreError(
                "TRUNCATED_UPLOAD",
                "扫描包传输截断：声明 %d 字节，实得 %d 字节"
                % (length, received), 400,
                {"expected": length, "received": received})
        return length, tmp_path

    def _query(self) -> Dict[str, str]:
        parsed = urllib.parse.urlsplit(self.path)
        return {k: v[-1] for k, v in
                urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}

    def _stream_retrieval(self, plan: Dict[str, Any]) -> None:
        """Stream a multi-page PackBits TIFF for the pinned lease.

        The state lock is released during transmission; the lease keeps the
        referenced frames alive across concurrent merges/water-mark/compact
        operations. The wire layout interleaves each IFD block with its
        archived PackBits strip, so only one 64 KiB chunk is resident at a
        time and extra memory does not grow with the page count.
        """
        versions = plan["versions"]
        entries = plan["entries"]
        packed_sizes = [int(e["payload_len"]) for e in entries]
        header, layout = build_retrieval_header(versions, packed_sizes)
        total = retrieval_total_size(packed_sizes)

        fname = "retained-v%d-v%d.tif" % (versions[0], versions[-1])
        self.send_response(200)
        self.send_header("Content-Type", "image/tiff")
        self.send_header("Content-Length", str(total))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Disposition",
            'attachment; filename="%s"' % fname)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Retained-From", str(versions[0]))
        self.send_header("X-Retained-To", str(versions[-1]))
        self.send_header("X-Retained-Pages", str(len(versions)))
        self.send_header("X-Lease-Id", plan["lease_id"])
        self.end_headers()
        if self.command == "HEAD":
            return

        fd = arch.open_pread_fd(plan["archive_path"])
        try:
            # 8-byte TIFF header first.
            self.wfile.write(header[:8])
            for i, ent in enumerate(entries):
                ifd_off, _strip_off, size = layout[i]
                # IFD block for this page (header holds all IFDs contiguously
                # after the 8-byte preamble).
                ifd_start = 8 + i * IFD_SIZE
                self.wfile.write(header[ifd_start:ifd_start + IFD_SIZE])
                # Then the archived PackBits strip, streamed in bounded chunks.
                payload_off = int(ent["offset"]) + arch.ARCH_HEADER_SIZE
                remaining = int(ent["payload_len"])
                rel = 0
                while remaining:
                    n = min(DOWNLOAD_CHUNK, remaining)
                    self.wfile.write(
                        arch.pread_chunk(fd, n, payload_off + rel))
                    rel += n
                    remaining -= n
                if size % 2:
                    self.wfile.write(b"\0")      # word-align next IFD
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            os.close(fd)

    # ---- CORS / dispatch ---------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        try:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def _dispatch(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = self._query()
        try:
            if self.command == "HEAD":
                # HEAD only for static/index health-ish resources.
                if path in STATIC_FILES:
                    rel, ctype = STATIC_FILES[path]
                    self._send_static(rel, ctype)
                    return
                self._send_json(200, {"ok": True})
                return

            if path in ("/", "/index.html"):
                self._send_static("index.html",
                                  "text/html; charset=utf-8")
                return
            if path in ("/app.js", "/styles.css", "/favicon.svg"):
                self._send_static(path.lstrip("/"),
                                  STATIC_SUBDIR[path.lstrip("/")][1])
                return
            if path.startswith("/static/"):
                self._send_static(path[len("/static/"):],
                                  "application/octet-stream")
                return

            if path in ("/healthz", "/api/health", "/health"):
                self._send_json(200, {"ok": True, "service": "wafer-inspect",
                                      "version": self.store.version})
                return

            if path in ("/api", "/api/help", "/api/docs", "/api/endpoints"):
                self._send_json(200, {
                    "ok": True,
                    "service": "wafer-inspect",
                    "version": self.store.version,
                    "grid_size": GRID_SIZE,
                    "endpoints": [
                        "GET  /healthz",
                        "GET  /api/status",
                        "GET  /api/version",
                        "POST /api/orders",
                        "GET  /api/orders?status=active",
                        "GET  /api/orders/{id}",
                        "POST /api/orders/{id}/stage",
                        "POST /api/orders/{id}/tiff",
                        "POST /api/orders/{id}/merge",
                        "POST /api/orders/{id}/void",
                        "GET  /api/orders/{id}/rect?x1=&y1=&x2=&y2=",
                        "GET  /api/map/rect?x1=&y1=&x2=&y2=",
                        "POST /api/query",
                        "GET  /api/retention",
                        "POST /api/retention/water-mark",
                        "GET  /api/retention/download?from=&to=",
                        "POST /api/compact",
                    ],
                    "docs": "/API.md",
                })
                return

            # ---- global state / version ------------------------------
            if path in ("/api/status", "/api/state", "/api/overview",
                        "/api/stats"):
                self._send_json(200, self.store.status())
                return
            if path in ("/api/version",):
                st = self.store.status()
                self._send_json(200, {"ok": True, "version": st["version"],
                                      "base_version": st["version"]})
                return

            # ---- orders collection -----------------------------------
            if path == "/api/orders":
                if self.command == "GET":
                    status_filter = query.get("status") or query.get("state")
                    self._send_json(200, self.store.list_orders(status_filter))
                    return
                body = self._read_json_body()
                self._send_json(201, self.store.open_order())
                return

            # ---- base map rectangle ----------------------------------
            if path in ("/api/map/rect", "/api/map/rectangle", "/api/map",
                        "/api/grid/rect", "/api/grid", "/api/rect",
                        "/api/base/rect"):
                body = {}
                x1, y1, x2, y2 = extract_rect(query, body)
                self._send_json(200, self.store.query_base_rect(
                    x1, y1, x2, y2))
                return

            # ---- generic point-in-time query -------------------------
            if path == "/api/query":
                body = self._read_json_body()
                payload = body.get("_bare", body) if "_bare" in body else body
                if not isinstance(payload, dict):
                    raise StoreError("BAD_QUERY", "查询体必须是 JSON 对象", 400)
                scope = payload.get("scope", payload.get("view", "base"))
                x1, y1, x2, y2 = extract_rect({}, payload)
                if scope in ("order", "order_detail", "in_flight", "ticket"):
                    oid = payload.get("order_id") or payload.get("id")
                    if not oid:
                        raise StoreError("MISSING_ORDER_ID",
                                         "按单查询需要 order_id", 400)
                    self._send_json(200, self.store.query_order_rect(
                        str(oid), x1, y1, x2, y2))
                else:
                    self._send_json(200, self.store.query_base_rect(
                        x1, y1, x2, y2))
                return

            # ---- compaction ------------------------------------------
            if path in ("/api/compact", "/api/compaction",
                        "/api/maintenance/compact",
                        "/api/storage/compact", "/api/volume/compact"):
                self._read_json_body()
                self._send_json(200, self.store.compact())
                return

            # ---- historical-version retention -------------------------
            if path in ("/api/retention", "/api/retention/status",
                        "/api/versions", "/api/archive"):
                self._send_json(200, self.store.retention_status())
                return
            if path in ("/api/retention/water-mark",
                        "/api/retention/watermark",
                        "/api/water-mark", "/api/watermark"):
                body = self._read_json_body()
                mark = body.get("water_mark")
                if mark is None:
                    for key in ("watermark", "mark", "version", "to"):
                        if key in body:
                            mark = body[key]
                            break
                if mark is None:
                    mark = query.get("water_mark") or query.get("to")
                self._send_json(200, self.store.set_water_mark(mark))
                return
            if path in ("/api/retention/download",
                        "/api/retention/stream",
                        "/api/archive/download", "/api/download"):
                v_from = query.get("from")
                if v_from is None:
                    v_from = query.get("from_version")
                v_to = query.get("to")
                if v_to is None:
                    v_to = query.get("to_version")
                if v_from is None or v_to is None:
                    raise StoreError(
                        "BAD_VERSION",
                        "下载需要闭区间版号区间参数 from 与 to", 400)
                plan = self.store.begin_retrieval(v_from, v_to)
                # Resolve frame offsets at send time under the lock so a
                # concurrent compaction's archive rewrite cannot stale them.
                entries = self.store.lease_entries_locked(plan["lease_id"])
                plan["entries"] = entries
                try:
                    self._stream_retrieval(plan)
                finally:
                    self.store.end_retrieval(plan["lease_id"])
                return

            # ---- single order / order-scoped routes ------------------
            parts = [p for p in path.split("/") if p]
            # /api/orders/<oid>...
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "orders":
                oid = urllib.parse.unquote(parts[2])
                tail = parts[3:] if len(parts) > 3 else []

                if not tail:
                    if self.command == "GET":
                        self._send_json(200, self.store.order_detail(oid))
                        return
                    # POST /api/orders/<oid> is not defined; fall through 404
                    raise StoreError("NOT_FOUND",
                                     "未知订单操作: POST %s" % path, 404)

                action = tail[0]
                if action in ("rect", "rectangle", "view", "map", "grid",
                              "detail-rect"):
                    x1, y1, x2, y2 = extract_rect(query, {})
                    self._send_json(200, self.store.query_order_rect(
                        oid, x1, y1, x2, y2))
                    return

                if action in ("stage", "staging", "batches", "batch",
                              "changes", "edits", "put"):
                    body = self._read_json_body()
                    if "_bare" in body:
                        changes = body["_bare"]
                        bid = None
                    else:
                        changes = body.get("changes")
                        if changes is None:
                            for key in ("items", "ops", "operations",
                                        "edits", "batch"):
                                if key in body:
                                    changes = body[key]
                                    break
                        if changes is None and isinstance(body.get("coordinates"),
                                                         list):
                            changes = body["coordinates"]
                        bid = body.get("batch_id") or body.get("idempotency_key") \
                            or body.get("batchKey")
                    result = self.store.stage_batch(oid, changes, bid)
                    self._send_json(200, result)
                    return

                if action in ("tiff", "scan", "scans", "tiff-scan",
                              "scanner", "upload"):
                    if self.command != "POST":
                        raise StoreError("METHOD_NOT_ALLOWED",
                                        "tiff 扫描包需要 POST", 405)
                    cap = self._decompress_cap(query)
                    _length, tmp_path = self._spool_binary_body()
                    try:
                        with open(tmp_path, "rb") as tiff_fh:
                            result = self.store.stage_tiff_scan(
                                oid, tiff_fh, cap)
                    finally:
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                    self._send_json(200, result)
                    return

                if action in ("merge", "commit", "合入"):
                    if self.command != "POST":
                        raise StoreError("METHOD_NOT_ALLOWED",
                                        "merge 需要 POST", 405)
                    self._read_json_body()
                    self._send_json(200, self.store.merge_order(oid))
                    return

                if action in ("void", "cancel", "作废"):
                    if self.command != "POST":
                        raise StoreError("METHOD_NOT_ALLOWED",
                                        "void 需要 POST", 405)
                    self._read_json_body()
                    self._send_json(200, self.store.void_order(oid))
                    return

                if action in ("detail", "get"):
                    self._send_json(200, self.store.order_detail(oid))
                    return

                raise StoreError("NOT_FOUND",
                                 "未知订单操作: %s" % action, 404)

            self._send_json(404, {"ok": False, "error": "NOT_FOUND",
                                  "message": "无此路由: %s %s"
                                             % (self.command, path)})
        except StoreError as exc:
            if exc.status >= 500:
                log.warning("store error %s: %s", exc.code, exc.message)
            self._send_json(exc.status, {
                "ok": False, "error": exc.code, "message": exc.message,
                **exc.details,
            })
        except Exception as exc:  # pragma: no cover - defensive boundary
            log.exception("unhandled error on %s %s", self.command, path)
            self._send_json(500, {"ok": False, "error": "INTERNAL",
                                  "message": "服务器内部错误: %s" % exc})


class ThreadingWaferServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: Tuple[str, int], handler: type, store: Store):
        super().__init__(addr, handler)
        self.store = store


def build_server(data_dir: str, host: str = "0.0.0.0",
                 port: int = 8000) -> ThreadingWaferServer:
    store = Store(data_dir)
    return ThreadingWaferServer((host, port), WaferHandler, store)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Wafer inspection web server")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--data-dir",
                        default=os.environ.get(
                            "DATA_DIR", os.path.join(os.getcwd(), "data")))
    args = parser.parse_args(argv)

    httpd = build_server(args.data_dir, args.host, args.port)
    log.info("wafer inspection web: http://%s:%d/  data_dir=%s",
             args.host, args.port, os.path.abspath(args.data_dir))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        httpd.store.close()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
