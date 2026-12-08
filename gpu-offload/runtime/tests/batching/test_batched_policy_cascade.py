"""Multiprocess test: a full server cascades a session load to a sibling server.

Two fake-policy servers each cap at one session. The holder fills the first
server. The prober's load reaches the first server, cascades to the second, and
comes back as a proxy that points at the second server directly. Once both
servers are full a further load fails fast with a capacity error. Stopping the
first server afterwards must not disturb the cascaded session.
"""

# cspell:ignore rmtloc

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from tests.batching.batched_policy_cascade_client import RESULT_PREFIX
from tests.batching.test_batched_policy_remoter import (
    _RUNTIME_ROOT,
    _free_port,
    _start_server,
    _stop_process,
    _subprocess_env,
    _write_config,
)

_PROCESS_TIMEOUT_SECONDS = 120


def _wait_for_file(path: Path, timeout_s: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.1)
    raise TimeoutError(f"{path} did not appear")


def _start_client(role: str, env: dict[str, str], log_path: Path) -> subprocess.Popen[str]:
    env = {**env, "CASCADE_ROLE": role}
    return subprocess.Popen(
        [sys.executable, "-m", "tests.batching.batched_policy_cascade_client"],
        cwd=_RUNTIME_ROOT,
        env=env,
        stdout=log_path.open("w", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        text=True,
    )


def _finish(process: subprocess.Popen[str], log_path: Path) -> dict[str, Any]:
    process.wait(timeout=_PROCESS_TIMEOUT_SECONDS)
    output = log_path.read_text(encoding="utf-8")
    for line in output.splitlines():
        if line.startswith(RESULT_PREFIX):
            return json.loads(line.removeprefix(RESULT_PREFIX))
    raise AssertionError(f"client did not emit {RESULT_PREFIX!r}\n{output}")


def test_full_server_cascades_load_to_sibling(tmp_path: Path) -> None:
    port_a, port_b, client_port_1, client_port_2 = (_free_port() for _ in range(4))
    config_path = tmp_path / "remote.yaml"
    key_path = tmp_path / "remoter.key"
    key_path.write_bytes(b"batched-policy-cascade-key-32by!")
    _write_config(config_path, port_a)  # clients only ever talk to server A first

    cap = {"BATCHED_POLICY_MAX_SESSIONS": "1", "BATCHED_POLICY_CASCADE_TIMEOUT_S": "30"}
    server_a = _start_server(
        config_path,
        key_path,
        port_a,
        tmp_path / "server_a.log",
        extra_env={**cap, "BATCHED_POLICY_CASCADE_LOCATIONS": f"127.0.0.1:{port_b}"},
    )
    server_b = _start_server(
        config_path,
        key_path,
        port_b,
        tmp_path / "server_b.log",
        extra_env={**cap, "BATCHED_POLICY_CASCADE_LOCATIONS": f"127.0.0.1:{port_a}"},
    )
    files = {name: tmp_path / name for name in ("loaded", "ready", "go", "stop")}
    holder = prober = None
    try:
        holder_env = {
            **_subprocess_env(config_path, key_path, client_port_1),
            "CASCADE_LOADED_FILE": str(files["loaded"]),
        }
        holder_env["CASCADE_STOP_FILE"] = str(files["stop"])
        holder = _start_client("holder", holder_env, tmp_path / "holder.log")
        holder_result = _wait_for_file(files["loaded"])

        prober_env = {
            **_subprocess_env(config_path, key_path, client_port_2),
            "CASCADE_READY_FILE": str(files["ready"]),
        }
        prober_env["CASCADE_GO_FILE"] = str(files["go"])
        prober = _start_client("prober", prober_env, tmp_path / "prober.log")
        ready = _wait_for_file(files["ready"])

        # the cascaded session must not depend on the server that forwarded it
        _stop_process(server_a)
        files["go"].touch()
        prober_result = _finish(prober, tmp_path / "prober.log")
    finally:
        files["stop"].touch()
        for process in (holder, prober):
            if process is not None:
                _stop_process(process)
        _stop_process(server_a)
        _stop_process(server_b)

    server_a_log = (tmp_path / "server_a.log").read_text(encoding="utf-8")
    server_b_log = (tmp_path / "server_b.log").read_text(encoding="utf-8")

    assert holder_result["correct"] is True
    assert holder_result["proxy_location"].endswith(f":{port_a}")
    assert holder_result["server_location"] == f"127.0.0.1:{port_a}"

    assert ready["correct"] is True
    assert ready["proxy_location"].endswith(f":{port_b}"), ready
    assert ready["server_location"] == f"127.0.0.1:{port_b}"
    assert ready["sessions_on_server"] == 1
    assert ready["session_id"] != holder_result["session_id"]
    assert ready["third_load_error"] is not None and "SessionCapacityError" in ready["third_load_error"], ready

    assert prober_result["after_first_server_stopped"] is True, prober_result
    assert prober_result["stats_after"]["session_id"] == ready["session_id"]

    assert f"cascading load to 127.0.0.1:{port_b}" in server_a_log
    assert "Created batched policy session" in server_b_log
