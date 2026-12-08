"""Multiprocess test: clients hold stub proxies while the server runs BatchedPolicy."""

# cspell:ignore REMOTERHOST

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from tests.batching.batched_policy_client import CALLS_PER_SESSION, RESULT_PREFIX, SESSIONS

_RUNTIME_ROOT = Path(__file__).resolve().parents[2]
_START_TIMEOUT_SECONDS = 20
_CLIENT_TIMEOUT_SECONDS = 60


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _subprocess_env(config_path: Path, key_path: Path, port: int) -> dict[str, str]:
    env = os.environ.copy()
    python_path = [str(_RUNTIME_ROOT)]
    if env.get("PYTHONPATH"):
        python_path.append(env["PYTHONPATH"])
    env.update(
        {
            "PRINTLOGLEVEL": "warning",
            "PYTHONPATH": os.pathsep.join(python_path),
            "PYTHONUNBUFFERED": "1",
            "REMOTER_CONFIG": str(config_path),
            "REMOTERHOST": "127.0.0.1",
            "REMOTERPORT": str(port),
            "REMOTER_KEY_FILE": str(key_path),
        }
    )
    env.pop("SERVER", None)
    return env


def _wait_for_port(process: subprocess.Popen[str], port: int, log_path: Path) -> None:
    deadline = time.monotonic() + _START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"server exited with status {process.returncode}\n{log_path.read_text()}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"server did not listen on port {port}\n{log_path.read_text()}")


def _start_server(
    config_path: Path,
    key_path: Path,
    port: int,
    log_path: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    env = _subprocess_env(config_path, key_path, port)
    env.update(
        {
            "SERVER": "true",
            "BATCHED_POLICY_MAX_BATCH": "8",
            "BATCHED_POLICY_MAX_WAIT_MS": "50",
            "REMOTER_THREADPOOL_WORKERS": "12",
        }
    )
    env.update(extra_env or {})
    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "remoter.autoremote"],
            cwd=_RUNTIME_ROOT,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
    _wait_for_port(process, port, log_path)
    return process


def _stop_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _write_config(config_path: Path, server_port: int) -> None:
    server = f"127.0.0.1:{server_port}"
    config = {
        "remoteclasses": [
            {
                "tests.batching.fake_policy/FakePolicyStub": {
                    "remoteloc": server,
                    # applies to the stubbed server class remoter.adapters.lerobot/BatchedPolicy
                    "servercallablemethods": ["select_action", "reset", "to", "eval", "get_batching_stats"],
                }
            }
        ],
        "remotefuncs": [{"tests.batching.fake_policy//load_fake_policy_stub": {"remoteloc": server}}],
        "stubs": {
            "tests.batching.fake_policy/FakePolicyStub": "remoter.adapters.lerobot/BatchedPolicy",
            "tests.batching.fake_policy//load_fake_policy_stub": "tests.batching.fake_policy//load_fake_batched_policy",
        },
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def _parse_result(output: str) -> dict[str, Any]:
    for line in output.splitlines():
        if line.startswith(RESULT_PREFIX):
            return json.loads(line.removeprefix(RESULT_PREFIX))
    raise AssertionError(f"client did not emit {RESULT_PREFIX!r}\n{output}")


def test_stubbed_clients_share_one_batched_policy(tmp_path: Path) -> None:
    server_port = _free_port()
    client_port = _free_port()
    config_path = tmp_path / "remote.yaml"
    key_path = tmp_path / "remoter.key"
    key_path.write_bytes(b"batched-policy-test-remoter-key!")
    _write_config(config_path, server_port)

    server = _start_server(config_path, key_path, server_port, tmp_path / "server.log")
    try:
        client = subprocess.run(
            [sys.executable, "-m", "tests.batching.batched_policy_client"],
            cwd=_RUNTIME_ROOT,
            env=_subprocess_env(config_path, key_path, client_port),
            capture_output=True,
            text=True,
            timeout=_CLIENT_TIMEOUT_SECONDS,
            check=False,
        )
    finally:
        _stop_process(server)

    assert client.returncode == 0, client.stdout + client.stderr
    result = _parse_result(client.stdout)
    print(f"Batched policy batch sizes: {result['batch_sizes']}")
    assert result["proxy_types"] == ["FakePolicyStub"]
    assert len(set(result["session_ids"])) == SESSIONS
    assert result["all_correct"] is True
    assert result["requests"] == SESSIONS * CALLS_PER_SESSION
    assert result["max_batch_seen"] >= 2
