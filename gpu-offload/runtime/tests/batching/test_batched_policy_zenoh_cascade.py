"""Multiprocess test: a full TCP server cascades a session load to an overflow reached over Zenoh.

Server A listens on TCP only and caps at one session; its overflow list names
``zenoh://test/overflow``. Server B has no TCP listener at all (USE_TCP=false):
it serves only under that Zenoh name, through a Zenoh session that listens on
a local port, standing in for a router. The holder fills A over TCP. The
prober's load reaches A, is redirected to the Zenoh name, and comes back as a
proxy that points there. Once both are full a further load fails fast. Stopping
A afterwards must not disturb the session on B. Clients use the same payload
encryption key as the TCP tests, so the frames are encrypted end to end.
"""

# cspell:ignore rmtloc

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("zenoh")

from tests.batching.test_batched_policy_cascade import _finish, _start_client, _wait_for_file
from tests.batching.test_batched_policy_remoter import (
    _RUNTIME_ROOT,
    _free_port,
    _start_server,
    _stop_process,
    _subprocess_env,
    _write_config,
)

OVERFLOW = "zenoh://test/overflow"


def _zenoh_config(path: Path, *, listen: str | None = None, connect: str | None = None) -> Path:
    config: dict[str, object] = {"mode": "peer", "scouting": {"multicast": {"enabled": False}}}
    if listen:
        config["listen"] = {"endpoints": [listen]}
    if connect:
        config["connect"] = {"endpoints": [connect]}
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _start_zenoh_server(env: dict[str, str], log_path: Path, timeout_s: float = 20.0) -> subprocess.Popen[str]:
    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "remoter.autoremote"],
            cwd=_RUNTIME_ROOT,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"server exited with status {process.returncode}\n{log_path.read_text()}")
        if f"Zenoh server listening as {OVERFLOW}" in log_path.read_text(encoding="utf-8"):
            return process
        time.sleep(0.1)
    raise TimeoutError(f"server did not start its Zenoh listener\n{log_path.read_text()}")


def test_full_server_cascades_load_to_zenoh_overflow(tmp_path: Path) -> None:
    port_a, port_b, zenoh_port, client_port_1, client_port_2 = (_free_port() for _ in range(5))
    config_path = tmp_path / "remote.yaml"
    key_path = tmp_path / "remoter.key"
    key_path.write_bytes(b"batched-policy-cascade-key-32by!")
    _write_config(config_path, port_a)  # clients only ever talk to server A first
    router = f"tcp/127.0.0.1:{zenoh_port}"
    client_zenoh = _zenoh_config(tmp_path / "client.json5", connect=router)

    cap = {
        "BATCHED_POLICY_MAX_SESSIONS": "1",
        "BATCHED_POLICY_CASCADE_TIMEOUT_S": "30",
        "BATCHED_POLICY_CASCADE_LOCATIONS": "",  # no siblings: only the overflow
    }
    server_a = _start_server(
        config_path,
        key_path,
        port_a,
        tmp_path / "server_a.log",
        extra_env={**cap, "BATCHED_POLICY_OVERFLOW_SERVERS": OVERFLOW},
    )
    server_b_env = {
        **_subprocess_env(config_path, key_path, port_b),
        "SERVER": "true",
        "BATCHED_POLICY_MAX_BATCH": "8",
        "BATCHED_POLICY_MAX_WAIT_MS": "50",
        "REMOTER_THREADPOOL_WORKERS": "12",
        "PRINTLOGLEVEL": "info",  # the startup line the test waits for
        "USE_TCP": "false",
        "REMOTER_ZENOH_NAME": OVERFLOW.removeprefix("zenoh://"),
        "REMOTER_ZENOH_CONFIG": str(_zenoh_config(tmp_path / "overflow.json5", listen=router)),
        **cap,
    }
    server_b = _start_zenoh_server(server_b_env, tmp_path / "server_b.log")
    files = {name: tmp_path / name for name in ("loaded", "ready", "go", "stop")}
    holder = prober = None
    try:
        holder_env = {
            **_subprocess_env(config_path, key_path, client_port_1),
            "CASCADE_LOADED_FILE": str(files["loaded"]),
            "CASCADE_STOP_FILE": str(files["stop"]),
        }
        holder = _start_client("holder", holder_env, tmp_path / "holder.log")
        holder_result = _wait_for_file(files["loaded"])

        prober_env = {
            **_subprocess_env(config_path, key_path, client_port_2),
            "CASCADE_READY_FILE": str(files["ready"]),
            "CASCADE_GO_FILE": str(files["go"]),
            "REMOTER_ZENOH_CONFIG": str(client_zenoh),
        }
        prober = _start_client("prober", prober_env, tmp_path / "prober.log")
        ready = _wait_for_file(files["ready"])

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

    assert ready["correct"] is True, ready
    assert ready["proxy_location"] == OVERFLOW, ready
    assert ready["sessions_on_server"] == 1
    assert ready["session_id"] != holder_result["session_id"]
    assert ready["third_load_error"] is not None and "SessionCapacityError" in ready["third_load_error"], ready

    assert prober_result["after_first_server_stopped"] is True, prober_result
    assert prober_result["stats_after"]["session_id"] == ready["session_id"]

    assert f"cascading load to {OVERFLOW}" in server_a_log
    assert "Created batched policy session" in server_b_log
