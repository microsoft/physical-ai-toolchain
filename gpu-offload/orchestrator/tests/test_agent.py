"""The Docker host agent runs only its profiles, with fixed per-server arguments."""

from __future__ import annotations

import json
import subprocess

import agent
import pytest

PROFILES = {
    "so101": {"command": ["/opt/run_overflow_server.sh", "--image", "img", "--no-tcp"], "zenohPrefix": "xavier"}
}


class Runner:
    def __init__(self, stdout="", returncode=0):
        self.commands = []
        self.stdout = stdout
        self.returncode = returncode

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        return subprocess.CompletedProcess(command, self.returncode, stdout=self.stdout, stderr="boom")


def test_start_appends_only_per_server_options():
    runner = Runner(stdout="zenoh://xavier/xo-ab-1\n")
    answer = agent.Agent(PROFILES, runner).start(
        {"profile": "so101", "name": "xo-ab-1", "key": "abcd", "maxSessions": 2}
    )
    assert answer == {"name": "xo-ab-1", "location": "zenoh://xavier/xo-ab-1"}
    command = runner.commands[0]
    assert command[:4] == ["/opt/run_overflow_server.sh", "--image", "img", "--no-tcp"]
    options = dict(zip(command[4::2], command[5::2], strict=False))
    assert options["--name"] == "xo-ab-1" and options["--zenoh-name"] == "xavier/xo-ab-1"
    assert options["--max-sessions"] == "2" and "--idle-exit-s" not in options
    labels = [command[i + 1] for i, item in enumerate(command) if item == "--label"]
    assert "xavier.orchestrator/key=abcd" in labels and "xavier.orchestrator/location=zenoh://xavier/xo-ab-1" in labels


@pytest.mark.parametrize(
    ("request_", "error"),
    [
        ({"profile": "rm -rf", "name": "xo-a", "key": "ab"}, "unknown profile"),
        ({"profile": "so101", "name": "../x", "key": "ab"}, "bad server name"),
        ({"profile": "so101", "name": "xo-a", "key": "--privileged"}, "bad server key"),
        ({"profile": "so101", "name": "xo-a", "key": "ab", "maxSessions": "1; reboot"}, "maxSessions"),
        ({"profile": "so101", "name": "xo-a", "key": "ab", "idleExitS": "60 --rm"}, "idleExitS"),
        ({"profile": "so101", "name": "xo-a", "key": "ab", "idleExitS": -1}, "idleExitS"),
    ],
)
def test_requests_outside_the_profiles_are_refused(request_, error):
    runner = Runner()
    with pytest.raises((ValueError, PermissionError), match=error):
        agent.Agent(PROFILES, runner).start(request_)
    assert runner.commands == []


def test_a_failed_start_reports_the_command_output():
    with pytest.raises(RuntimeError, match="boom"):
        agent.Agent(PROFILES, Runner(returncode=1)).start({"profile": "so101", "name": "xo-a", "key": "ab"})


def test_list_reads_the_labels_back(monkeypatch):
    row = {"Names": "xo-a", "State": "running",
           "Labels": "xavier.orchestrator/key=ab,xavier.orchestrator/location=zenoh://xavier/xo-a,"
                     "xavier.orchestrator/metrics-port=9123,xavier.orchestrator/managed=true"}  # fmt: skip
    monkeypatch.setattr(agent, "metrics", lambda port, token="": {"sessions": 1, "reserved": 0, "port": port})
    monkeypatch.setattr(agent, "gpus", lambda: [{"index": 0}])
    answer = agent.Agent(PROFILES, Runner(stdout=json.dumps(row) + "\n")).list({})
    assert answer["gpus"] == [{"index": 0}]
    assert answer["servers"] == [{"name": "xo-a", "key": "ab", "profile": "", "location": "zenoh://xavier/xo-a",
                                  "running": True, "starting": False,
                                  "metrics": {"sessions": 1, "reserved": 0, "port": "9123"}}]  # fmt: skip


def test_start_passes_the_idle_exit_time():
    runner = Runner(stdout="zenoh://xavier/xo-ab-1\n")
    agent.Agent(PROFILES, runner).start({"profile": "so101", "name": "xo-ab-1", "key": "abcd", "idleExitS": 600})
    command = runner.commands[0]
    assert command[command.index("--idle-exit-s") + 1] == "600"


def test_each_server_gets_its_own_admin_token_in_env_and_label():
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs.get("env", {})))
        return subprocess.CompletedProcess(command, 0, stdout="zenoh://xavier/xo-ab-1\n", stderr="")

    server = agent.Agent(PROFILES, runner)
    for name in ("xo-ab-1", "xo-ab-2"):
        server.start({"profile": "so101", "name": name, "key": "abcd"})
    tokens = [env["REMOTER_ADMIN_TOKEN"] for _, env in calls]
    assert len(set(tokens)) == 2 and all(len(token) == 32 for token in tokens)
    first = calls[0][0]
    labels = [first[i + 1] for i, item in enumerate(first) if item == "--label"]
    assert f"xavier.orchestrator/admin-token={tokens[0]}" in labels


def test_move_marks_the_connection_on_the_servers_admin_port(monkeypatch):
    labels = {"xavier.orchestrator/managed": "true", "xavier.orchestrator/metrics-port": "9123",
              "xavier.orchestrator/admin-token": "s3cret"}  # fmt: skip
    sent = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return b"{}"

    def urlopen(request, timeout):
        sent.append((request.full_url, request.headers["Authorization"], json.loads(request.data)))
        return Response()

    monkeypatch.setattr(agent.urllib.request, "urlopen", urlopen)
    runner = Runner(stdout=json.dumps(labels))
    answer = agent.Agent(PROFILES, runner).move(
        {
            "name": "xo-ab-1",
            "connection": "zenoh://xavier/xo-ab-1/9f",
            "location": "tcp://10.0.0.5:30001",
        }
    )
    assert answer == {"name": "xo-ab-1", "marked": True}
    assert sent == [("http://127.0.0.1:9123/move", "Bearer s3cret",
                     {"connection": "zenoh://xavier/xo-ab-1/9f", "location": "tcp://10.0.0.5:30001"})]  # fmt: skip
    for bad in ({"location": "http://evil"}, {"location": "tcp://a b"}, {"connection": ""}):
        request = {"name": "xo-ab-1", "connection": "c", "location": "tcp://h:1", **bad}
        with pytest.raises(ValueError):
            agent.Agent(PROFILES, runner).move(request)
    unmanaged = Runner(stdout=json.dumps({"xavier.orchestrator/managed": "false"}))
    with pytest.raises(ValueError, match="not a server"):
        agent.Agent(PROFILES, unmanaged).move({"name": "xo-ab-1", "connection": "c", "location": "tcp://h:1"})


def test_a_server_never_sees_the_agents_token(monkeypatch):
    monkeypatch.setenv(agent.TOKEN_ENV, "agent-secret")
    calls = []

    def runner(command, **kwargs):
        calls.append(kwargs.get("env", {}))
        return subprocess.CompletedProcess(command, 0, stdout="zenoh://xavier/xo-ab-1\n", stderr="")

    agent.Agent(PROFILES, runner).start({"profile": "so101", "name": "xo-ab-1", "key": "abcd"})
    assert agent.TOKEN_ENV not in calls[0] and calls[0]["REMOTER_ADMIN_TOKEN"]


def test_stop_removes_only_this_agents_servers():
    def runner(labels):
        commands = []

        def run(command, **kwargs):
            commands.append(command)
            if command[:2] == ["docker", "inspect"]:
                if labels is None:
                    raise subprocess.CalledProcessError(1, command, stderr="No such object")
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(labels), stderr="")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        return run, commands

    run, commands = runner({"xavier.orchestrator/managed": "true"})
    assert agent.Agent(PROFILES, run).stop({"name": "xo-ab-1"}) == {"name": "xo-ab-1", "stopped": True}
    assert ["docker", "rm", "-f", "xo-ab-1"] in commands

    run, commands = runner({"com.example": "someone-elses"})
    with pytest.raises(ValueError, match="not a server of this agent"):
        agent.Agent(PROFILES, run).stop({"name": "xo-db"})
    assert not any(command[:2] == ["docker", "rm"] for command in commands)

    run, commands = runner(None)  # already gone
    assert agent.Agent(PROFILES, run).stop({"name": "xo-ab-2"})["stopped"] is True
