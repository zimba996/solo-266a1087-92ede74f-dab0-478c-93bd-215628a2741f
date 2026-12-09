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
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

try:  # support both ``python -m app.server`` and ``python app/server.py``
    from .store import GRID_SIZE, Store, StoreError
except ImportError:  # pragma: no cover
    from store import GRID_SIZE, Store, StoreError  # type: ignore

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

    def _query(self) -> Dict[str, str]:
        parsed = urllib.parse.urlsplit(self.path)
        return {k: v[-1] for k, v in
                urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}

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
                        "POST /api/orders/{id}/merge",
                        "POST /api/orders/{id}/void",
                        "GET  /api/orders/{id}/rect?x1=&y1=&x2=&y2=",
                        "GET  /api/map/rect?x1=&y1=&x2=&y2=",
                        "POST /api/query",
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
