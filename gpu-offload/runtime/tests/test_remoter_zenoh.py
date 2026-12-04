"""Multiprocess test: a remoter client and server that reach each other only through Zenoh."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytest.importorskip("zenoh")

from tests.remoter_zenoh_client import RESULT_PREFIX
from tests.test_remoter_integration import (
    _RUNTIME_ROOT,
    _free_port,
    _stop_process,
    _subprocess_env,
    _wait_for_port,
)

_SERVER_NAME = "xavier/test-e2e"


def _zenoh_config(path: Path, *, listen: str | None = None, connect: str | None = None) -> Path:
    config = {"mode": "peer", "scouting": {"multicast": {"enabled": False}}}
    if listen:
        config["listen"] = {"endpoints": [listen]}
    if connect:
        config["connect"] = {"endpoints": [connect]}
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_calls_reach_a_server_that_listens_only_on_zenoh(tmp_path: Path) -> None:
    zenoh_port, unused_tcp_port, client_port = _free_port(), _free_port(), _free_port()
    config_path = tmp_path / "remote.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "remoteclasses": [
                    {
                        "tests.remoter_test_fixture/Accumulator": {
                            "remoteloc": f"zenoh://{_SERVER_NAME}",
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
    key_path.write_bytes(b"remoter-zenoh-e2e-test-key-32byt")
    endpoint = f"tcp/127.0.0.1:{zenoh_port}"

    server_env = {
        "USE_TCP": "false",
        "REMOTER_ZENOH_NAME": _SERVER_NAME,
        "REMOTER_ZENOH_CONFIG": str(_zenoh_config(tmp_path / "server.json5", listen=endpoint)),
    }
    # with TCP off, the server's Zenoh listener is the port that tells the test it is up
    server_log = tmp_path / "server.log"
    with server_log.open("w", encoding="utf-8") as log_file:
        server = subprocess.Popen(
            [sys.executable, "-m", "remoter.autoremote"],
            cwd=_RUNTIME_ROOT,
            env={**_subprocess_env(config_path, key_path, unused_tcp_port), "SERVER": "true", **server_env},
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
    _wait_for_port(server, zenoh_port, server_log)
    log_path = tmp_path / "client.log"
    try:
        env = {
            **_subprocess_env(config_path, key_path, client_port),
            "REMOTER_ZENOH_CONFIG": str(_zenoh_config(tmp_path / "client.json5", connect=endpoint)),
        }
        with log_path.open("w", encoding="utf-8") as log_file:
            subprocess.run(
                [sys.executable, "-m", "tests.remoter_zenoh_client"],
                cwd=_RUNTIME_ROOT,
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=60,
                check=False,
            )
    finally:
        _stop_process(server)

    output = log_path.read_text(encoding="utf-8")
    lines = [line.removeprefix(RESULT_PREFIX) for line in output.splitlines() if line.startswith(RESULT_PREFIX)]
    result = json.loads(lines[-1]) if lines else None
    assert result is not None, f"{output}\n--- server ---\n{server_log.read_text(encoding='utf-8')}"
    assert result["location"] == f"zenoh://{_SERVER_NAME}"
    assert result["added"] == 15
    assert result["value"] == 15
    assert result["server_pid"] == server.pid
    assert result["server_pid"] != result["client_pid"]
