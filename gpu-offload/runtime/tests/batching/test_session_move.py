"""Multiprocess test: a client's sessions move to another server while it keeps calling.

Server A holds a client's policy session and a holder object built around it.
The test, standing in for the orchestrator, marks the client's connection on A
to move to server B through A's admin endpoint. Both objects must end up on B
(the holder around B's policy session), whether moved in the background, the
default, or before the call is repeated, and A's session must be released. A move to a server that is not
there must leave the client on A, still served.
"""

# cspell:ignore rmtloc

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.batching.move_client import RESULT_PREFIX
from tests.batching.test_batched_policy_cascade import _wait_for_file
from tests.batching.test_batched_policy_remoter import (
    _RUNTIME_ROOT,
    _free_port,
    _start_server,
    _stop_process,
    _subprocess_env,
)

TOKEN = "move-test-token"


def _write_config(config_path: Path, server_port: int) -> None:
    server = f"127.0.0.1:{server_port}"
    config = {
        "remoteclasses": [
            {
                "tests.batching.fake_policy/FakePolicyStub": {
                    "remoteloc": server,
                    "servercallablemethods": ["select_action", "reset", "to", "eval", "get_batching_stats"],
                }
            },
            {
                "tests.batching.move_fixtures/HolderStub": {
                    "remoteloc": server,
                    "servercallablemethods": ["__init__", "policy_session", "label", "child"],
                }
            },
        ],
        "remotefuncs": [{"tests.batching.fake_policy//load_fake_policy_stub": {"remoteloc": server}}],
        "stubs": {
            "tests.batching.fake_policy/FakePolicyStub": "remoter.adapters.lerobot/BatchedPolicy",
            "tests.batching.fake_policy//load_fake_policy_stub": "tests.batching.fake_policy//load_fake_batched_policy",
            "tests.batching.move_fixtures/HolderStub": "tests.batching.move_fixtures/Holder",
        },
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def _metrics(port: int, token: str | None = TOKEN) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = urllib.request.Request(f"http://127.0.0.1:{port}/", headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def _mark(port: int, connection: str, location: str, token: str = TOKEN) -> int:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/move",
        data=json.dumps({"connection": connection, "location": location}).encode(),
        headers={"Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def _wait(predicate, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met")
        time.sleep(0.1)


def _run(
    tmp_path: Path, destination_up: bool, background: bool = True
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], int, int]:
    port_a, port_b, metrics_a, metrics_b, client_port = (_free_port() for _ in range(5))
    config_path = tmp_path / "remote.yaml"
    key_path = tmp_path / "remoter.key"
    key_path.write_bytes(b"batched-policy-move-test-key-32b")
    _write_config(config_path, port_a)
    common = {"BATCHED_POLICY_CASCADE_LOCATIONS": "", "REMOTER_ADMIN_TOKEN": TOKEN}
    server_a = server_b = client = None
    files = {name: tmp_path / name for name in ("loaded", "go", "done", "stop")}
    try:
        server_a = _start_server(
            config_path,
            key_path,
            port_a,
            tmp_path / "a.log",
            extra_env={**common, "REMOTER_METRICS_PORT": str(metrics_a)},
        )
        if destination_up:
            server_b = _start_server(
                config_path,
                key_path,
                port_b,
                tmp_path / "b.log",
                extra_env={**common, "REMOTER_METRICS_PORT": str(metrics_b)},
            )
        env = {
            **_subprocess_env(config_path, key_path, client_port),
            **{f"MOVE_{name.upper()}_FILE": str(path) for name, path in files.items()},
            "REMOTER_MOVE_IN_BACKGROUND": "1" if background else "0",
        }
        client = subprocess.Popen(
            [sys.executable, "-m", "tests.batching.move_client"],
            cwd=_RUNTIME_ROOT,
            env=env,
            stdout=(tmp_path / "client.log").open("w", encoding="utf-8"),
            stderr=subprocess.STDOUT,
            text=True,
        )
        before = _wait_for_file(files["loaded"])
        # client addresses only with the admin token
        assert "connections" not in _metrics(metrics_a, token=None)
        assert "connections" not in _metrics(metrics_a, token="wrong")
        connections = [c for c in _metrics(metrics_a)["connections"] if c["sessions"]]
        assert len(connections) == 1 and connections[0]["objects"] == 3
        connection = connections[0]["connection"]
        assert _mark(metrics_a, connection, f"tcp://127.0.0.1:{port_b}", token="wrong") == 403
        assert _mark(metrics_a, "10.9.9.9:1", f"tcp://127.0.0.1:{port_b}") == 404
        assert _mark(metrics_a, connection, f"tcp://127.0.0.1:{port_b}") == 200
        assert _metrics(metrics_a)["connections"][0]["moving"] is True
        files["go"].write_text("go", encoding="utf-8")
        done = _wait_for_file(files["done"])
        sessions_b = 0
        if destination_up:
            _wait(lambda: _metrics(metrics_a)["sessions"] == 0)
            sessions_b = _metrics(metrics_b)["sessions"]
        sessions_a = _metrics(metrics_a)["sessions"]
        files["stop"].write_text("stop", encoding="utf-8")
        client.wait(timeout=60)
        assert RESULT_PREFIX in (tmp_path / "client.log").read_text()
        return before, done["before"], done["after"], sessions_a, sessions_b
    finally:
        for process in (client, server_a, server_b):
            if process is not None:
                _stop_process(process)


@pytest.mark.parametrize("background", [True, False], ids=["background", "blocking"])
def test_sessions_move_to_the_marked_server_and_the_old_ones_are_released(tmp_path: Path, background: bool) -> None:
    loaded, before, after, sessions_a, sessions_b = _run(tmp_path, destination_up=True, background=background)
    assert loaded == before
    assert before["policy_location"].endswith(before["server_location"])
    assert after["policy_location"] == after["holder_location"] != before["policy_location"]
    assert after["policy_location"].endswith(after["server_location"])
    # the holder was rebuilt around the policy's new session, not the old one
    assert after["holder_session_id"] == after["session_id"] != before["session_id"]
    assert after["holder_label"] == "arm-0"
    # an object a method made moves too, after its maker, around the new session
    assert before["child_location"] == before["policy_location"]
    assert after["child_location"] == after["policy_location"]
    assert after["child_session_id"] == after["session_id"] and after["child_label"] == "arm-0b"
    assert (sessions_a, sessions_b) == (0, 1)


@pytest.mark.parametrize("background", [True, False], ids=["background", "blocking"])
def test_a_failed_move_leaves_the_client_where_it_was(tmp_path: Path, background: bool) -> None:
    _, before, after, sessions_a, _ = _run(tmp_path, destination_up=False, background=background)
    assert after["policy_location"] == before["policy_location"]
    assert after["session_id"] == before["session_id"] == after["holder_session_id"] == after["child_session_id"]
    assert sessions_a == 1
