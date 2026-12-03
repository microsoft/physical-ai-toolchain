"""Multiprocess test: a remote pressure metric decides whether a server takes a load.

Server A reads a metric from the in-test metrics endpoint. With the metric above
the maximum, a load reaching A cascades to server B even though A has no session
cap. A cascaded session belongs to the client alone: once that client exits, B
holds no session for it although A, which redirected the load, is still running.
After a ``PUT`` lowers the metric, the next load stays on A.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

from remoter.batching.metrics_server import PressureMetrics, serve
from tests.batching.batched_policy_pressure_client import RESULT_PREFIX
from tests.batching.test_batched_policy_remoter import (
    _RUNTIME_ROOT,
    _free_port,
    _start_server,
    _stop_process,
    _subprocess_env,
    _write_config,
)


def _put(url: str, values: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(url, data=json.dumps(values).encode(), method="PUT")
    request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode())


def _run_client(env: dict[str, str], log_path: Path) -> dict[str, Any]:
    completed = subprocess.run(
        [sys.executable, "-m", "tests.batching.batched_policy_pressure_client"],
        cwd=_RUNTIME_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    log_path.write_text(completed.stdout + completed.stderr, encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    for line in completed.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            return json.loads(line.removeprefix(RESULT_PREFIX))
    raise AssertionError(f"client did not emit {RESULT_PREFIX!r}\n{completed.stdout}")


def test_remote_pressure_metric_moves_loads_to_the_sibling(tmp_path: Path) -> None:
    metrics_port, port_a, port_b = _free_port(), _free_port(), _free_port()
    metrics = PressureMetrics({"pressure": 0.95})
    metrics_server = serve("127.0.0.1", metrics_port, metrics)
    metrics_url = f"http://127.0.0.1:{metrics_port}/"

    config_path = tmp_path / "remote.yaml"
    key_path = tmp_path / "remoter.key"
    key_path.write_bytes(b"batched-policy-pressure-key-32b!")
    _write_config(config_path, port_a)  # clients always talk to server A first

    server_a = _start_server(
        config_path,
        key_path,
        port_a,
        tmp_path / "server_a.log",
        extra_env={
            "BATCHED_POLICY_PRESSURE_URL": metrics_url,
            "BATCHED_POLICY_PRESSURE_MAX": "0.8",
            "BATCHED_POLICY_CASCADE_LOCATIONS": f"127.0.0.1:{port_b}",
            "BATCHED_POLICY_CASCADE_TIMEOUT_S": "30",
        },
    )
    server_b = _start_server(config_path, key_path, port_b, tmp_path / "server_b.log")
    try:
        # pressure 0.95 > 0.8: the load must land on B although A has room
        overloaded = _run_client(_subprocess_env(config_path, key_path, _free_port()), tmp_path / "client1.log")
        assert overloaded["correct"] is True
        assert overloaded["proxy_location"].endswith(f":{port_b}"), overloaded
        assert overloaded["server_location"] == f"127.0.0.1:{port_b}"

        # the first client has exited: its session must be gone from B even though A,
        # the server that redirected it, is still up and connected to nothing on B
        second = _run_client(_subprocess_env(config_path, key_path, _free_port()), tmp_path / "client_second.log")
        assert second["server_location"] == f"127.0.0.1:{port_b}"
        assert second["sessions_on_server"] == 1, second

        # relieve the pressure through the PUT endpoint; the next load stays on A
        assert _put(metrics_url, {"pressure": 0.1})["pressure"] == 0.1
        relieved = _run_client(_subprocess_env(config_path, key_path, _free_port()), tmp_path / "client2.log")
        assert relieved["correct"] is True
        assert relieved["proxy_location"].endswith(f":{port_a}"), relieved
        assert relieved["pressure"] == {"remote_pressure": 0.1}, relieved
    finally:
        _stop_process(server_a)
        _stop_process(server_b)
        metrics_server.shutdown()

    server_a_log = (tmp_path / "server_a.log").read_text(encoding="utf-8")
    assert "pressure metric 0.95 above 0.8" in server_a_log
    assert f"cascading load to 127.0.0.1:{port_b}" in server_a_log
