"""Multiprocess test: a placement front redirects a client's load to the server an orchestrator chose.

The client talks only to the front, as an orchestrated stage's client would. The
front runs with ``remoter.placementfront:dispatch`` as its dispatch hook and a
stand-in orchestrator (an HTTP server in this test) that always picks server B.
The session must end up on B, the front must never load anything, and both
servers' metrics endpoints must say so.
"""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from tests.batching.test_batched_policy_cascade import _finish, _start_client, _wait_for_file
from tests.batching.test_batched_policy_remoter import (
    _free_port,
    _start_server,
    _stop_process,
    _subprocess_env,
    _write_config,
)


class _Orchestrator:
    """Answers every placement with one location and records the requests."""

    def __init__(self, location: str) -> None:
        self.location = location
        self.requests: list[dict[str, Any]] = []
        self.authorization: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                outer.requests.append(json.loads(self.rfile.read(length)))
                outer.authorization.append(self.headers.get("Authorization", ""))
                body = json.dumps({"location": outer.location}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _metrics(port: int) -> dict[str, Any]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
        return json.loads(response.read())


def test_front_redirects_the_load_to_the_chosen_server(tmp_path: Path) -> None:
    front_port, server_port, front_metrics, server_metrics, client_port = (_free_port() for _ in range(5))
    config_path = tmp_path / "remote.yaml"
    key_path = tmp_path / "remoter.key"
    key_path.write_bytes(b"batched-policy-placement-key-32b")
    _write_config(config_path, front_port)  # the client only knows the front
    orchestrator = _Orchestrator(f"tcp://127.0.0.1:{server_port}")
    front = server = holder = None
    try:
        front = _start_server(
            config_path,
            key_path,
            front_port,
            tmp_path / "front.log",
            extra_env={
                "REMOTER_DISPATCH_HOOK": "remoter.placementfront:dispatch",
                "XAVIER_ORCHESTRATOR_URL": orchestrator.url,
                "XAVIER_PLACEMENT_WORKLOAD": "robots/Job/robot-0",
                "XAVIER_PLACEMENT_STAGE": "gpu",
                "REMOTER_METRICS_PORT": str(front_metrics),
            },
        )
        server = _start_server(
            config_path,
            key_path,
            server_port,
            tmp_path / "server.log",
            extra_env={"REMOTER_METRICS_PORT": str(server_metrics), "BATCHED_POLICY_CASCADE_LOCATIONS": ""},
        )
        files = {name: tmp_path / name for name in ("loaded", "stop")}
        holder_env = {
            **_subprocess_env(config_path, key_path, client_port),
            "CASCADE_LOADED_FILE": str(files["loaded"]),
            "CASCADE_STOP_FILE": str(files["stop"]),
        }
        holder = _start_client("holder", holder_env, tmp_path / "holder.log")
        loaded = _wait_for_file(files["loaded"])

        assert loaded["correct"] is True
        assert loaded["proxy_location"] == f"tcp://127.0.0.1:{server_port}"
        assert loaded["server_location"] == f"127.0.0.1:{server_port}"
        assert _metrics(server_metrics)["sessions"] == 1
        assert _metrics(front_metrics)["sessions"] == 0  # the front never loads anything

        sessions = [request for request in orchestrator.requests if request["session"]]
        assert len(sessions) == 1
        assert sessions[0]["workload"] == "robots/Job/robot-0"
        assert sessions[0]["stage"] == "gpu"
        assert sessions[0]["function"].rsplit("/", 1)[-1].startswith("load")

        files["stop"].write_text("stop", encoding="utf-8")
        assert _finish(holder, tmp_path / "holder.log")["correct"] is True
    finally:
        for process in (holder, front, server):
            if process is not None:
                _stop_process(process)
        orchestrator.close()


class _Refusing:
    """Refuses the first ``refusals`` placements with ``body``, then places at ``location``."""

    def __init__(self, body: dict[str, Any], refusals: int = 1_000_000, location: str = "tcp://10.0.0.5:30001") -> None:
        self.attempts = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                outer.attempts += 1
                status, answer = (503, body) if outer.attempts <= refusals else (200, {"location": location})
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _fast_retries(monkeypatch, timeout_s: float = 5.0) -> None:
    from remoter import placementfront

    monkeypatch.setattr(placementfront, "RETRY_FIRST_S", 0.01)
    monkeypatch.setattr(placementfront, "RETRY_MAX_S", 0.02)
    monkeypatch.setenv("XAVIER_PLACEMENT_TIMEOUT_S", str(timeout_s))


def test_front_reports_a_final_refusal_to_the_caller_at_once(monkeypatch) -> None:
    import pytest

    from remoter import placementfront

    _fast_retries(monkeypatch)
    refusing = _Refusing({"error": "server for robot-0 did not start: image missing", "retry": False})
    try:
        monkeypatch.setenv("XAVIER_ORCHESTRATOR_URL", refusing.url)
        with pytest.raises(placementfront.PlacementError, match="did not start"):
            placementfront.dispatch("m//load_policy", {"key": "10.0.0.9:4000"})
        assert refusing.attempts == 1  # a failed start is not tried again: each try could start a server
        monkeypatch.delenv("XAVIER_ORCHESTRATOR_URL")
        with pytest.raises(placementfront.PlacementError, match="not set"):
            placementfront.dispatch("m//load_policy", {"key": "10.0.0.9:4000"})
    finally:
        refusing.close()


def test_front_holds_a_call_until_there_is_room(monkeypatch) -> None:
    import pytest

    from remoter import placementfront
    from remoter.remoter import RemoteRedirect

    _fast_retries(monkeypatch)
    refusing = _Refusing({"error": "no room for robot-2: edge: 1/1 servers", "retry": True}, refusals=3)
    try:
        monkeypatch.setenv("XAVIER_ORCHESTRATOR_URL", refusing.url)
        with pytest.raises(RemoteRedirect) as redirect:
            placementfront.dispatch("m//load_policy", {"key": "10.0.0.9:4200"})
        assert redirect.value.location == "tcp://10.0.0.5:30001"
        assert refusing.attempts == 4
    finally:
        refusing.close()


def test_front_gives_up_on_room_at_the_timeout(monkeypatch) -> None:
    import pytest

    from remoter import placementfront

    _fast_retries(monkeypatch, timeout_s=0.2)
    refusing = _Refusing({"error": "no room for robot-2", "retry": True})
    try:
        monkeypatch.setenv("XAVIER_ORCHESTRATOR_URL", refusing.url)
        with pytest.raises(placementfront.PlacementError, match="no room"):
            placementfront.dispatch("m//load_policy", {"key": "10.0.0.9:4300"})
        assert refusing.attempts > 1
    finally:
        refusing.close()


def test_front_waits_out_an_orchestrator_restart(monkeypatch) -> None:
    import pytest

    from remoter import placementfront
    from remoter.remoter import RemoteRedirect

    _fast_retries(monkeypatch)
    port = _free_port()
    monkeypatch.setenv("XAVIER_ORCHESTRATOR_URL", f"http://127.0.0.1:{port}")
    calls = 0
    real_ask = placementfront._ask

    def ask(url: str, payload: dict[str, Any], timeout: float) -> str:
        nonlocal calls
        calls += 1
        if calls == 3:  # the orchestrator is back
            placed = _Refusing({}, refusals=0)
            try:
                return real_ask(placed.url, payload, timeout)
            finally:
                placed.close()
        return real_ask(url, payload, timeout)  # nothing listens: connection refused

    monkeypatch.setattr(placementfront, "_ask", ask)
    with pytest.raises(RemoteRedirect):
        placementfront.dispatch("m//load_policy", {"key": "10.0.0.9:4400"})
    assert calls == 3


def test_session_calls_are_loads_unless_configured(monkeypatch) -> None:
    from remoter import placementfront

    assert placementfront.is_session_call("remoter.adapters.lerobot_stubs//load_pretrained_policy_from_path")
    assert not placementfront.is_session_call("remoter.adapters.lerobot_stubs//action_feature_names")
    monkeypatch.setenv("XAVIER_PLACEMENT_SESSION_FUNCS", "m//open, m//start")
    assert placementfront.is_session_call("m//open")
    assert not placementfront.is_session_call("m//load_policy")


def test_gpu_rows_parse_and_skip_unreported_fields() -> None:
    from remoter import serverstats

    rows = serverstats.parse_gpus("0, 9120, 23034, 41\n1, [N/A], 23034, 3\nnoise\n")
    assert rows == [{"index": 0, "memory_used_mib": 9120, "memory_total_mib": 23034, "utilization_percent": 41}]


def test_calls_without_a_session_ask_for_the_connections_last_server(monkeypatch) -> None:
    import pytest

    from remoter import placementfront
    from remoter.remoter import RemoteRedirect

    orchestrator = _Orchestrator("tcp://10.0.0.5:30001")
    try:
        monkeypatch.setenv("XAVIER_ORCHESTRATOR_URL", orchestrator.url)
        conn = {"key": "10.0.0.9:4100"}
        with pytest.raises(RemoteRedirect):
            placementfront.dispatch("m//load_policy", conn)
        orchestrator.location = "tcp://10.0.0.6:30001"  # the first server was retired
        with pytest.raises(RemoteRedirect) as redirect:
            placementfront.dispatch("m//action_feature_names", conn)
        # the front asks every time, so a retired server is never handed out from its cache
        assert redirect.value.location == "tcp://10.0.0.6:30001"
        load, names = orchestrator.requests
        assert load["session"] is True and load["prefer"] == ""
        assert names["session"] is False and names["prefer"] == "tcp://10.0.0.5:30001"
    finally:
        orchestrator.close()


def test_an_idle_server_exits_after_the_configured_time(monkeypatch) -> None:
    from remoter import serverstats

    counts = iter([(1, 0), (0, 1), (0, 0), (0, 0), (0, 0)])
    monkeypatch.setattr(serverstats, "sessions", lambda: next(counts, (0, 0)))
    exited = threading.Event()
    codes: list[int] = []

    def fake_exit(code: int) -> None:
        codes.append(code)
        exited.set()

    serverstats.watch_idle(0.05, exit_fn=fake_exit, poll_s=0.02)
    assert exited.wait(5)
    assert codes == [0]


def test_the_front_proves_which_pod_it_is_with_its_current_token(monkeypatch, tmp_path: Path) -> None:
    import pytest

    from remoter import placementfront
    from remoter.remoter import RemoteRedirect

    token = tmp_path / "token"
    token.write_text("first-token\n")
    orchestrator = _Orchestrator("tcp://10.0.0.5:30001")
    try:
        monkeypatch.setenv("XAVIER_ORCHESTRATOR_URL", orchestrator.url)
        monkeypatch.setenv("XAVIER_ORCHESTRATOR_TOKEN_FILE", str(token))
        with pytest.raises(RemoteRedirect):
            placementfront.dispatch("m//load_policy", {"key": "c1"})
        token.write_text("rotated-token")  # the kubelet refreshes the projected token
        with pytest.raises(RemoteRedirect):
            placementfront.dispatch("m//load_policy", {"key": "c2"})
        assert orchestrator.authorization == ["Bearer first-token", "Bearer rotated-token"]
    finally:
        orchestrator.close()
