"""Multiprocess test: an object created on several servers (``instantiateon``)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import yaml

from tests.multi_location_client import RESULT_PREFIX
from tests.test_remoter_integration import (
    _RUNTIME_ROOT,
    _free_port,
    _start_server,
    _stop_process,
    _subprocess_env,
)


def _wait_for(path: Path, process: subprocess.Popen[str], timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.exists():
        if process.poll() is not None or time.monotonic() > deadline:
            raise AssertionError(f"{path.name} did not appear (client status {process.poll()})")
        time.sleep(0.05)


def test_an_object_lives_on_every_listed_server_and_survives_losing_one(tmp_path: Path) -> None:
    first_port, second_port, client_port = _free_port(), _free_port(), _free_port()
    config_path = tmp_path / "remote.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "remoteclasses": [
                    {
                        "tests.remoter_test_fixture/Accumulator": {
                            "instantiateon": [f"127.0.0.1:{first_port}", f"127.0.0.1:{second_port}"],
                            "servercallablemethods": ["__init__", "add", "get_*"],
                        }
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    key_path = tmp_path / "remoter.key"
    key_path.write_bytes(b"remoter-multi-location-test-key!")

    first = _start_server(config_path, key_path, first_port, tmp_path / "first.log")
    second = _start_server(config_path, key_path, second_port, tmp_path / "second.log")
    ready, killed = tmp_path / "ready", tmp_path / "killed"
    log_path = tmp_path / "client.log"
    client = subprocess.Popen(
        [sys.executable, "-m", "tests.multi_location_client"],
        cwd=_RUNTIME_ROOT,
        env={
            **_subprocess_env(config_path, key_path, client_port),
            "MULTI_LOCATION_READY_FILE": str(ready),
            "MULTI_LOCATION_KILLED_FILE": str(killed),
        },
        stdout=log_path.open("w", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_for(ready, client)
        os.kill(second.pid, signal.SIGKILL)
        second.wait(timeout=10)
        killed.write_text("killed")
        client.wait(timeout=60)
    finally:
        for process in (client, first, second):
            _stop_process(process)

    output = log_path.read_text(encoding="utf-8")
    lines = [line.removeprefix(RESULT_PREFIX) for line in output.splitlines() if line.startswith(RESULT_PREFIX)]
    assert lines, output
    result = json.loads(lines[-1])
    # the constructor ran on both servers, and calls are spread over them
    assert result["before"] == sorted([first.pid, second.pid])
    # with one server gone, the object keeps working on the other
    assert result["after"] == [first.pid]
