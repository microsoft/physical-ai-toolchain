"""Decide whether this server takes a load and send it to a sibling when it should not.

Siblings come from the remoter routing table (every replica of the stage), an
explicit list, or overflow servers outside the cluster. A server that is at its
session cap or under GPU or metric pressure answers the load with a redirect
that the client's runtime repeats at the sibling.
"""

# cspell:ignore islocself loclock remoterparams runloc REMOTERHOST gethostname nounits

from __future__ import annotations

import json
import os
import socket
import subprocess
import urllib.request
from typing import Any

import torch

from remoter.batching._env import get_logger, non_negative_float_env
from remoter.batching.registry import SessionCapacityError, session_count

logger = get_logger(__name__)

ZENOH_SCHEME = "zenoh://"

# comma-separated host:port list; default discovers siblings from the remoter routing table
CASCADE_LOCATIONS_ENV = "BATCHED_POLICY_CASCADE_LOCATIONS"
# comma-separated host:port list of servers outside this stage (for example a cloud GPU)
# tried only after every discovered sibling is full; zenoh://name entries are reached
# through a Zenoh router instead (remoter.msgzenoh)
OVERFLOW_SERVERS_ENV = "BATCHED_POLICY_OVERFLOW_SERVERS"
# Optional pressure triggers, evaluated on every load next to the session cap. Each is off
# when unset or 0. Loads cascade when this server's GPU is above either percentage, or when
# the JSON metric fetched from the URL is above the maximum.
GPU_MEMORY_MAX_PERCENT_ENV = "BATCHED_POLICY_GPU_MEMORY_MAX_PERCENT"
GPU_UTILIZATION_MAX_PERCENT_ENV = "BATCHED_POLICY_GPU_UTILIZATION_MAX_PERCENT"
PRESSURE_URL_ENV = "BATCHED_POLICY_PRESSURE_URL"
PRESSURE_KEY_ENV = "BATCHED_POLICY_PRESSURE_KEY"
PRESSURE_MAX_ENV = "BATCHED_POLICY_PRESSURE_MAX"
PRESSURE_TIMEOUT_S_ENV = "BATCHED_POLICY_PRESSURE_TIMEOUT_S"
DEFAULT_PRESSURE_KEY = "pressure"
DEFAULT_PRESSURE_MAX = 1.0
DEFAULT_PRESSURE_TIMEOUT_S = 2.0


def self_host() -> str:
    """Address other pods use to reach this server: the pod IP, else the host's resolved IP."""
    host = os.environ.get("POD_IP") or os.environ.get("REMOTERHOST") or ""
    if host in ("", "0.0.0.0", "localhost"):
        try:
            host = socket.gethostbyname(socket.gethostname())
        except OSError:
            host = "127.0.0.1"
    return host


def self_location() -> str:
    """host:port other pods use to reach this server."""
    from remoter import remoter as runtime

    return f"{self_host()}:{runtime.remoterparams.get('port', os.environ.get('REMOTERPORT', '9000'))}"


def _with_scheme(location: str) -> str:
    """A cascade location as the runtime addresses it: host:port is TCP, zenoh:// stays."""
    return location if "://" in location else f"tcp://{location}"


def _bare(location: str) -> str:
    """host:port for TCP locations (how visited lists name them), zenoh://name unchanged."""
    return location if location.startswith(ZENOH_SCHEME) else location.split("://", 1)[-1]


def is_self(location: str) -> bool:
    from remoter import remoter as runtime

    if location == self_location():
        return True
    runner = runtime.remoter
    return runner is not None and runner.islocself(_with_scheme(location))


def split_locations(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def sibling_locations(visited: tuple[str, ...] = (), extra: tuple[str, ...] = ()) -> list[str]:
    """Servers this one may cascade to, as host:port (or zenoh://name) strings, nearest first.

    ``BATCHED_POLICY_CASCADE_LOCATIONS`` overrides discovery. Otherwise every
    location in the remoter routing table counts: in Kubernetes the table lists
    every replica of this stage, including this pod, which is filtered out.
    ``BATCHED_POLICY_OVERFLOW_SERVERS`` names servers outside the stage, such as
    a cloud GPU; they come last so local replicas fill up first. ``extra`` adds
    the candidates the redirecting server still had in its own list, so a
    standalone overflow server that knows no siblings can pass a load on.
    """
    from remoter import remoter as runtime

    configured = os.environ.get(CASCADE_LOCATIONS_ENV)
    if configured is not None:
        candidates = split_locations(configured)
    else:
        runner = runtime.remoter
        candidates = []
        if runner is not None:
            with runner.loclock:
                for entry in runner.runloc.values():
                    candidates.extend(entry.get("choices", []))
    siblings: list[str] = []
    for candidate in sorted(candidates) + split_locations(os.environ.get(OVERFLOW_SERVERS_ENV)) + list(extra):
        bare = _bare(candidate)
        if bare in siblings or bare in visited or is_self(bare):
            continue
        siblings.append(bare)
    return siblings


def cascade(
    policy_config: Any,
    visited: tuple[str, ...],
    *,
    reason: str = "session cap reached",
    extra: tuple[str, ...] = (),
) -> None:
    """Send the caller to a sibling server for this load instead of taking it here.

    The redirect makes the client's own runtime repeat the load at the sibling,
    so the session it creates belongs to the client's connection there and is
    released when the client disconnects. A relayed load would instead be
    co-owned by this server's connection to the sibling, which in a long-lived
    stage never closes, and the session would outlive its client. The sibling
    receives the servers already visited and the candidates this server still
    had, so a full sibling passes the load on and a saturated fleet fails fast.
    """
    from remoter import remoter as runtime

    here = self_location()
    visited = (*visited, here)
    siblings = sibling_locations(visited, extra)
    if not siblings:
        raise SessionCapacityError(
            f"server {here} cannot take the session ({reason}; {session_count()} live sessions) "
            "and no sibling server has capacity"
        )
    sibling, remaining = siblings[0], tuple(siblings[1:])
    logger.info("Server %s cascading load to %s (%s)", here, sibling, reason)
    raise runtime.RemoteRedirect(_with_scheme(sibling), _visited=list(visited), _siblings=list(remaining))


def gpu_memory_percent() -> float | None:
    """Percent of this process's visible GPU memory in use, or None without CUDA."""
    if not torch.cuda.is_available():
        return None
    try:
        free, total = torch.cuda.mem_get_info()
    except Exception:
        return None
    return 100.0 * (total - free) / total if total else None


def gpu_utilization_percent() -> float | None:
    """GPU utilization from nvidia-smi, or None when the tool or GPU is unavailable."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=non_negative_float_env(PRESSURE_TIMEOUT_S_ENV, DEFAULT_PRESSURE_TIMEOUT_S),
            check=True,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    values = [line.strip() for line in out.stdout.splitlines() if line.strip()]
    try:
        return max(float(value) for value in values) if values else None
    except ValueError:
        return None


def remote_pressure() -> float | None:
    """Metric fetched from ``BATCHED_POLICY_PRESSURE_URL``; None when unset or unreachable.

    The endpoint returns JSON; ``BATCHED_POLICY_PRESSURE_KEY`` selects the field
    (dots descend into nested objects). An unreachable endpoint counts as no
    pressure so a metrics outage never blocks loads.
    """
    url = os.environ.get(PRESSURE_URL_ENV, "").strip()
    if not url:
        return None
    key = os.environ.get(PRESSURE_KEY_ENV, DEFAULT_PRESSURE_KEY)
    timeout = non_negative_float_env(PRESSURE_TIMEOUT_S_ENV, DEFAULT_PRESSURE_TIMEOUT_S)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        value: Any = payload
        for part in key.split("."):
            value = value[part]
        return float(value)
    except Exception as error:
        logger.warning("Pressure metric %s unavailable (%s); treating as no pressure", url, error)
        return None


def pressure_snapshot() -> dict[str, Any]:
    """Current values of every configured pressure trigger, for stats and logs."""
    snapshot: dict[str, Any] = {}
    if non_negative_float_env(GPU_MEMORY_MAX_PERCENT_ENV, 0.0):
        snapshot["gpu_memory_percent"] = gpu_memory_percent()
    if non_negative_float_env(GPU_UTILIZATION_MAX_PERCENT_ENV, 0.0):
        snapshot["gpu_utilization_percent"] = gpu_utilization_percent()
    if os.environ.get(PRESSURE_URL_ENV, "").strip():
        snapshot["remote_pressure"] = remote_pressure()
    return snapshot


def pressure_reason() -> str | None:
    """Why this server should not take another session right now, or None if it can."""
    memory_max = non_negative_float_env(GPU_MEMORY_MAX_PERCENT_ENV, 0.0)
    if memory_max:
        used = gpu_memory_percent()
        if used is not None and used > memory_max:
            return f"GPU memory {used:.1f}% above {memory_max:.1f}%"
    utilization_max = non_negative_float_env(GPU_UTILIZATION_MAX_PERCENT_ENV, 0.0)
    if utilization_max:
        used = gpu_utilization_percent()
        if used is not None and used > utilization_max:
            return f"GPU utilization {used:.1f}% above {utilization_max:.1f}%"
    if os.environ.get(PRESSURE_URL_ENV, "").strip():
        limit = non_negative_float_env(PRESSURE_MAX_ENV, DEFAULT_PRESSURE_MAX)
        value = remote_pressure()
        if value is not None and value > limit:
            return f"pressure metric {value:g} above {limit:g}"
    return None
