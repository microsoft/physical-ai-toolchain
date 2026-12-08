"""This server's load as JSON, for the placement orchestrator, and for Prometheus.

``REMOTER_METRICS_PORT`` starts a small HTTP endpoint next to the remoter
listener. ``GET /`` returns the live and reserved batched sessions, each
visible GPU's memory and utilization from ``nvidia-smi``, and the server time
per action chunk (queue wait plus forward pass, see :func:`observe_chunk`):
cumulative histogram buckets, and p50/p95 over the last minute:

    {"sessions": 1, "reserved": 0, "uptime_s": 52.1,
     "gpus": [{"index": 0, "memory_used_mib": 9120, "memory_total_mib": 23034, "utilization_percent": 41}],
     "chunks": {"count": 812, "sum_s": 97.4, "buckets": [[0.025, 0], [0.05, 3], ...],
                "window_s": 60, "window_count": 118, "p50_ms": 112.0, "p95_ms": 131.5}}

``GET /metrics`` has the same in the Prometheus text format (``remoter_*``).

Only the standard library is used, so it adds nothing to a server's image and
answers even when torch is not imported.

The snapshot also has the pressure metric the server's cascade reads
(``BATCHED_POLICY_PRESSURE_URL``), if configured. With the server's runtime
attached (:func:`set_server`), a ``GET /`` that carries ``Authorization: Bearer
<REMOTER_ADMIN_TOKEN>`` also lists each client connection's address, sessions,
and age; without the token, or when none is set, connections are left out, since
they name the clients:

    {"connections": [{"connection": "10.0.0.7:51234", "sessions": 1, "objects": 2,
                      "age_s": 310.4, "moving": false}], "pressure": 0.2, ...}

``POST /move {"connection": ..., "location": ...}`` with ``Authorization: Bearer
<REMOTER_ADMIN_TOKEN>`` marks a connection so its next call is answered with
``SessionMoved`` and its client recreates its sessions at ``location`` (the
orchestrator moving a robot). Without ``REMOTER_ADMIN_TOKEN`` there is no
``/move``.

The endpoint is plain HTTP on ``REMOTER_METRICS_HOST`` (default ``0.0.0.0``, so
the orchestrator and Prometheus can reach a pod); restrict it with a NetworkPolicy
or bind it to ``127.0.0.1`` where only a local agent polls it.

``REMOTER_IDLE_EXIT_S`` makes the server exit once it has had no live or reserved
session for that long (counted from its start, so a server nobody loads also
exits). The orchestrator sets it on servers outside the cluster, which no
Deployment restarts, so they stop even when the orchestrator is gone.
"""

from __future__ import annotations

import collections
import hmac
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger(__name__)

GPU_QUERY = "index,memory.used,memory.total,utilization.gpu"
# nvidia-smi takes tens of milliseconds; a poller every few seconds needs nothing fresher
GPU_CACHE_S = 2.0
NVIDIA_SMI_TIMEOUT_S = 5.0
IDLE_POLL_S = 5.0
ADMIN_TOKEN_ENV = "REMOTER_ADMIN_TOKEN"
METRICS_HOST_ENV = "REMOTER_METRICS_HOST"
MAX_ADMIN_BODY = 4096
# server seconds per chunk: from tens of milliseconds batched on a GPU to seconds on a busy one
CHUNK_BUCKETS_S = (0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
CHUNK_WINDOW_S = 60.0
MAX_WINDOW_SAMPLES = 20000
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_started = time.monotonic()
_gpu_lock = threading.Lock()
_gpu_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
_server: ThreadingHTTPServer | None = None
_connections: Callable[[], list[dict[str, Any]]] | None = None
_mark_move: Callable[[str, str], bool] | None = None


class ChunkLatency:
    """Seconds per chunk: a cumulative histogram, and percentiles over a recent window."""

    def __init__(self, buckets: tuple[float, ...] = CHUNK_BUCKETS_S, window_s: float = CHUNK_WINDOW_S) -> None:
        self.buckets = tuple(sorted(buckets))
        self.window_s = window_s
        self._lock = threading.Lock()
        self._counts = [0] * len(self.buckets)
        self._count = 0
        self._sum = 0.0
        self._recent: collections.deque[tuple[float, float]] = collections.deque(maxlen=MAX_WINDOW_SAMPLES)

    def observe(self, seconds: float, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._count += 1
            self._sum += seconds
            for index, bound in enumerate(self.buckets):
                if seconds <= bound:
                    self._counts[index] += 1
                    break
            self._recent.append((now, seconds))

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = time.monotonic() if now is None else now
        with self._lock:
            while self._recent and now - self._recent[0][0] > self.window_s:
                self._recent.popleft()
            recent = sorted(seconds for _, seconds in self._recent)
            cumulative, running = [], 0
            for bound, count in zip(self.buckets, self._counts, strict=True):
                running += count
                cumulative.append([bound, running])
            snap: dict[str, Any] = {
                "count": self._count,
                "sum_s": round(self._sum, 6),
                "buckets": cumulative,
                "window_s": self.window_s,
                "window_count": len(recent),
            }
        if recent:
            snap["p50_ms"] = round(1000.0 * _percentile(recent, 0.50), 2)
            snap["p95_ms"] = round(1000.0 * _percentile(recent, 0.95), 2)
        return snap


def _percentile(ordered: list[float], fraction: float) -> float:
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


CHUNKS = ChunkLatency()


def observe_chunk(seconds: float) -> None:
    """Record one chunk's server time; the batch scheduler calls this per request."""
    CHUNKS.observe(seconds)


def set_server(connections: Callable[[], list[dict[str, Any]]], mark_move: Callable[[str, str], bool]) -> None:
    """Attach the runtime: who is connected, and how to mark a connection to move."""
    global _connections, _mark_move
    _connections, _mark_move = connections, mark_move


def pressure() -> float | None:
    """The cascade's pressure metric, when this server has one configured and loaded."""
    cascade = sys.modules.get("remoter.batching.cascade")
    if cascade is None or not os.environ.get(cascade.PRESSURE_URL_ENV, "").strip():
        return None
    return cascade.remote_pressure()


def parse_gpus(output: str) -> list[dict[str, Any]]:
    """Rows of ``nvidia-smi --query-gpu=GPU_QUERY --format=csv,noheader,nounits``."""
    gpus = []
    for line in output.splitlines():
        fields = [field.strip() for field in line.split(",")]
        if len(fields) != 4:
            continue
        try:
            index, used, total, utilization = (int(float(field)) for field in fields)
        except ValueError:
            continue  # "[N/A]" on GPUs that do not report a field
        gpus.append(
            {
                "index": index,
                "memory_used_mib": used,
                "memory_total_mib": total,
                "utilization_percent": utilization,
            }
        )
    return gpus


def gpus() -> list[dict[str, Any]]:
    """The GPUs this process sees; empty without nvidia-smi or a GPU."""
    global _gpu_cache
    with _gpu_lock:
        stamp, cached = _gpu_cache
        if time.monotonic() - stamp < GPU_CACHE_S:
            return cached
        try:
            out = subprocess.run(
                ["nvidia-smi", f"--query-gpu={GPU_QUERY}", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=NVIDIA_SMI_TIMEOUT_S,
                check=True,
            ).stdout
            found = parse_gpus(out)
        except (OSError, subprocess.SubprocessError):
            found = []
        _gpu_cache = (time.monotonic(), found)
        return found


def sessions() -> tuple[int, int]:
    """Live and reserved batched sessions; a server that never loaded a policy has none."""
    registry = sys.modules.get("remoter.batching.registry")
    if registry is None:
        return 0, 0
    return registry.session_count(), registry.reserved_sessions()


def snapshot(include_connections: bool = False) -> dict[str, Any]:
    live, reserved = sessions()
    snap: dict[str, Any] = {
        "sessions": live,
        "reserved": reserved,
        "uptime_s": round(time.monotonic() - _started, 1),
        "gpus": gpus(),
        "chunks": CHUNKS.snapshot(),
    }
    if include_connections and _connections is not None:
        snap["connections"] = _connections()
    value = pressure()
    if value is not None:
        snap["pressure"] = value
    return snap


def _number(value: float) -> str:
    return repr(float(value)) if value != int(value) else str(int(value))


def prometheus_text(snap: dict[str, Any]) -> str:
    """A :func:`snapshot` in the Prometheus text exposition format."""
    lines: list[str] = []

    def gauge(name: str, help_text: str, samples: list[tuple[str, float]]) -> None:
        if samples:
            lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge"))
            lines.extend(f"{name}{labels} {_number(value)}" for labels, value in samples)

    gauge("remoter_sessions", "Live batched sessions.", [("", snap["sessions"])])
    gauge("remoter_sessions_reserved", "Sessions reserved by loads in progress.", [("", snap["reserved"])])
    gauge("remoter_uptime_seconds", "Seconds since the server started.", [("", snap["uptime_s"])])
    if "connections" in snap:
        gauge("remoter_connections", "Client connections.", [("", len(snap["connections"]))])
    if "pressure" in snap:
        gauge("remoter_pressure", "The pressure metric the server reads.", [("", snap["pressure"])])
    gpu_rows = snap.get("gpus", [])
    gauge(
        "remoter_gpu_utilization_ratio",
        "GPU utilization, 0-1.",
        [(f'{{gpu="{g["index"]}"}}', g["utilization_percent"] / 100.0) for g in gpu_rows],
    )
    gauge(
        "remoter_gpu_memory_used_bytes",
        "GPU memory in use.",
        [(f'{{gpu="{g["index"]}"}}', g["memory_used_mib"] * 1048576) for g in gpu_rows],
    )
    gauge(
        "remoter_gpu_memory_total_bytes",
        "GPU memory.",
        [(f'{{gpu="{g["index"]}"}}', g["memory_total_mib"] * 1048576) for g in gpu_rows],
    )
    chunks = snap.get("chunks")
    if chunks is not None:
        name = "remoter_chunk_seconds"
        lines.extend(
            (f"# HELP {name} Server time per action chunk: queue wait and forward pass.", f"# TYPE {name} histogram")
        )
        lines.extend(f'{name}_bucket{{le="{_number(bound)}"}} {count}' for bound, count in chunks["buckets"])
        lines.append(f'{name}_bucket{{le="+Inf"}} {chunks["count"]}')
        lines.append(f"{name}_sum {_number(chunks['sum_s'])}")
        lines.append(f"{name}_count {chunks['count']}")
    return "\n".join(lines) + "\n"


class _Handler(BaseHTTPRequestHandler):
    server_version = "remoter-serverstats/1.0"

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        """Whether the request carries this server's admin token (never, when none is set)."""
        token = os.environ.get(ADMIN_TOKEN_ENV, "")
        if not token:
            return False
        offered = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return hmac.compare_digest(offered.encode(), token.encode())

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, snapshot(include_connections=self._authorized()))
        elif path == "/metrics":
            # the text format has only the number of connections, not who they are
            body = prometheus_text(snapshot(include_connections=True)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", PROMETHEUS_CONTENT_TYPE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        if self.path != "/move" or not os.environ.get(ADMIN_TOKEN_ENV, "") or _mark_move is None:
            self.send_error(404)
            return
        if not self._authorized():
            self._send(403, {"error": "bad token"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= MAX_ADMIN_BODY:
                raise ValueError("body too large")
            request = json.loads(self.rfile.read(length) or b"{}")
            marked = _mark_move(str(request["connection"]), str(request["location"]))
        except (KeyError, TypeError, ValueError) as error:
            self._send(400, {"error": f"bad move request: {error}"})
            return
        if not marked:
            self._send(404, {"error": "no such connection"})
            return
        self._send(200, {"marked": True})

    def log_message(self, format: str, *args: Any) -> None:
        return  # polled every few seconds; the access log would drown everything else


def start(port: int, host: str | None = None) -> ThreadingHTTPServer:
    """Serve :func:`snapshot` on ``host:port`` from a daemon thread; idempotent."""
    global _server
    if host is None:
        host = os.environ.get(METRICS_HOST_ENV, "").strip() or "0.0.0.0"
    if _server is None:
        _server = ThreadingHTTPServer((host, port), _Handler)
        _server.daemon_threads = True
        threading.Thread(target=_server.serve_forever, name="serverstats", daemon=True).start()
        logger.info("Server metrics on %s:%d", host, _server.server_address[1])
    return _server


def _exit_now(code: int) -> None:
    logging.shutdown()
    # skip interpreter teardown: Zenoh and pool threads can hold a normal exit forever
    os._exit(code)


def watch_idle(seconds: float, exit_fn=_exit_now, poll_s: float = IDLE_POLL_S) -> threading.Thread:
    """Call ``exit_fn(0)`` once this server has had no session for ``seconds``."""

    def run() -> None:
        idle_since = time.monotonic()
        while True:
            time.sleep(poll_s)
            live, reserved = sessions()
            if live or reserved:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since >= seconds:
                logger.warning("No sessions for %.0f s (REMOTER_IDLE_EXIT_S); exiting", time.monotonic() - idle_since)
                exit_fn(0)
                return

    thread = threading.Thread(target=run, name="idle-exit", daemon=True)
    thread.start()
    logger.info("Server exits after %.0f s without sessions", seconds)
    return thread


def stop() -> None:
    global _server
    if _server is not None:
        _server.shutdown()
        _server.server_close()
        _server = None
