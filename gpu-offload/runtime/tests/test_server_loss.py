"""Multiprocess test: a client whose server dies fails fast instead of hanging."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from tests.server_loss_client import RESULT_PREFIX
from tests.test_remoter_integration import (
    _RUNTIME_ROOT,
    _free_port,
    _start_server,
    _stop_process,
    _subprocess_env,
)

_MAX_SECONDS_TO_FAIL = 20.0


def _write_config(config_path: Path, server_port: int) -> None:
    config = {
        "remoteclasses": [
            {
                "tests.server_loss_fixture/Session": {
                    "remoteloc": f"127.0.0.1:{server_port}",
                    "servercallablemethods": ["__init__", "add", "wait"],
                }
            }
        ]
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def _wait_for_file(path: Path, process: subprocess.Popen[str], timeout_s: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        if process.poll() is not None:
            raise RuntimeError(f"client exited with status {process.returncode} before creating its session")
        time.sleep(0.1)
    raise TimeoutError(f"{path} did not appear")


def test_call_in_flight_fails_fast_when_its_server_is_killed(tmp_path: Path) -> None:
    server_port, client_port = _free_port(), _free_port()
    config_path = tmp_path / "remote.yaml"
    key_path = tmp_path / "remoter.key"
    key_path.write_bytes(b"remoter-server-loss-test-key-32b")
    _write_config(config_path, server_port)

    server = _start_server(config_path, key_path, server_port, tmp_path / "server.log")
    loaded_file = tmp_path / "loaded"
    env = {
        **_subprocess_env(config_path, key_path, client_port),
        "SERVER_LOSS_LOADED_FILE": str(loaded_file),
        "REMOTER_CONNECT_TIMEOUT_S": "2",
    }
    log_path = tmp_path / "client.log"
    client = subprocess.Popen(
        [sys.executable, "-m", "tests.server_loss_client"],
        cwd=_RUNTIME_ROOT,
        env=env,
        stdout=log_path.open("w", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        loaded = _wait_for_file(loaded_file, client)
        assert loaded["location"].endswith(f":{server_port}")
        time.sleep(0.5)  # let the client's wait() reach the server

        killed_at = time.monotonic()
        os.kill(server.pid, signal.SIGKILL)
        server.wait(timeout=10)
        client.wait(timeout=_MAX_SECONDS_TO_FAIL + 30)
        finished_at = time.monotonic()
    finally:
        _stop_process(client)
        _stop_process(server)

    output = log_path.read_text(encoding="utf-8")
    result = None
    for line in output.splitlines():
        if line.startswith(RESULT_PREFIX):
            result = json.loads(line.removeprefix(RESULT_PREFIX))
    assert result is not None, output

    assert result["in_flight"]["type"] == "ServerLostError", result
    assert finished_at - killed_at < _MAX_SECONDS_TO_FAIL, f"took {finished_at - killed_at:.1f}s to fail"
    assert result["next_call"]["type"] == "ServerLostError", result
    assert result["next_call"]["seconds"] < 1.0, result
