"""Minimal JSON metrics endpoint for exercising pressure-based cascading.

``GET /`` returns the current metrics as JSON. ``PUT /`` (or ``POST /``) with a
JSON object merges the given fields into the metrics, so a test or an operator
can push a server into "overloaded" and back without touching real GPU load:

    python -m remoter.batching.metrics_server --port 30003 --initial '{"pressure": 0.0}'
    curl -X PUT -d '{"pressure": 0.95}' http://host:30003/

A batched server pointed at the endpoint through ``BATCHED_POLICY_PRESSURE_URL``
cascades new session loads while ``BATCHED_POLICY_PRESSURE_KEY`` exceeds
``BATCHED_POLICY_PRESSURE_MAX``. Only the standard library is used so the same
file runs as a script on any host, inside a workload image, or in a test.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class PressureMetrics:
    """Thread-safe metric store shared by all requests."""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, Any] = dict(initial or {"pressure": 0.0})

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._values)

    def update(self, values: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(values, dict):
            raise ValueError("metrics update must be a JSON object")
        with self._lock:
            self._values.update(values)
            return dict(self._values)


def make_handler(metrics: PressureMetrics) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "pressure-metrics/1.0"

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._send(200, metrics.snapshot())

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                values = json.loads(raw.decode("utf-8") or "{}")
                self._send(200, metrics.update(values))
            except (ValueError, UnicodeDecodeError) as error:
                self._send(400, {"error": str(error)})

        do_POST = do_PUT

        def log_message(self, format: str, *args: Any) -> None:
            return  # keep the metrics server quiet; the batched server logs its decisions

    return Handler


def serve(host: str, port: int, metrics: PressureMetrics) -> ThreadingHTTPServer:
    """Start serving in a daemon thread and return the server (call ``shutdown`` to stop)."""
    server = ThreadingHTTPServer((host, port), make_handler(metrics))
    threading.Thread(target=server.serve_forever, name="pressure-metrics", daemon=True).start()
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve a mutable JSON pressure metric")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=30003)
    parser.add_argument("--initial", default='{"pressure": 0.0}', help="initial metrics as a JSON object")
    args = parser.parse_args()
    metrics = PressureMetrics(json.loads(args.initial))
    server = serve(args.host, args.port, metrics)
    print(f"pressure metrics on http://{args.host}:{args.port}/ -> {json.dumps(metrics.snapshot())}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
