"""Docker host agent: starts, lists, and stops inference servers for the orchestrator.

Runs on a GPU host outside the cluster (the cloud overflow). It connects out to
a Zenoh router and answers the orchestrator under ``xavier/agent/<name>/``:

    start {profile, name, key, maxSessions, idleExitS}
                                             run a server; answers once it serves
    list  {}                                 servers, their load, and the host's GPUs
    move  {name, connection, location}       move a client connection's sessions elsewhere
    stop  {name}                             remove a server

It runs only the commands in its profiles file, with a fixed set of per-server
arguments appended, so a caller can choose what to run among those, never how.
Only requests signed with the shared token run, and the token itself never
travels (``zenohlink.Auth``). Only the standard library and ``eclipse-zenoh``
are needed:

    XAVIER_ZENOH_CONNECT=tls/10.0.0.4:31448 XAVIER_ZENOH_TLS_DIR=tls XAVIER_AGENT_TOKEN=... \\
      uv run --with eclipse-zenoh==1.10.1 python agent.py --name azure-overflow --profiles profiles.json

profiles.json maps a profile to a command that runs one server in a container,
for example ``examples/so101-real-hardware/scripts/run_overflow_server.sh`` with
everything but the per-server options:

    {"so101-groot": {"command": ["/path/run_overflow_server.sh", "--image", "...", "--policy", "...",
                                 "--zenoh-connect", "tcp/10.0.0.4:31447", "--tls-dir", "/path/server-tls",
                                 "--no-tcp"],
                     "zenohPrefix": "xavier"}}

The agent appends ``--name --port --zenoh-name --max-sessions --metrics-port`` and
``--label`` options, and ``--idle-exit-s`` when the request sets ``idleExitS``; the
command must print the server's location as its last output line once the server
answers. Each server gets its own ``REMOTER_ADMIN_TOKEN`` in the command's
environment (``run_overflow_server.sh`` passes it into the container), kept in
a container label so ``move`` can mark connections on the server's admin port.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zenohlink

logger = logging.getLogger("xavier-agent")

TOKEN_ENV = "XAVIER_AGENT_TOKEN"
LABEL_PREFIX = "xavier.orchestrator"
NAME_PATTERN = re.compile(r"^xo-[a-z0-9-]{1,40}$")
KEY_PATTERN = re.compile(r"^[0-9a-f]{1,64}$")
MAX_SESSIONS_LIMIT = 64
MOVE_LOCATION = re.compile(r"^(tcp://[A-Za-z0-9.:\[\]-]{1,255}|zenoh://[A-Za-z0-9/_.-]{1,255})$")
IDLE_EXIT_LIMIT_S = 7 * 24 * 3600
START_TIMEOUT_S = 900.0
METRICS_TIMEOUT_S = 2.0


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def parse_labels(raw: str) -> dict[str, str]:
    """``docker ps --format '{{json .}}'`` gives labels as one ``k=v,k=v`` string."""
    labels = {}
    for item in raw.split(","):
        key, sep, value = item.partition("=")
        if sep:
            labels[key.strip()] = value.strip()
    return labels


def gpus() -> list[dict[str, Any]]:
    query = "index,memory.used,memory.total,utilization.gpu"
    try:
        out = subprocess.run(
            ["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        fields = [field.strip() for field in line.split(",")]
        try:
            index, used, total, utilization = (int(float(field)) for field in fields)
        except ValueError:
            continue
        rows.append(
            {"index": index, "memory_used_mib": used, "memory_total_mib": total, "utilization_percent": utilization}
        )
    return rows


def metrics(port: str, token: str = "") -> dict[str, Any] | None:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = urllib.request.Request(f"http://127.0.0.1:{int(port)}/", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=METRICS_TIMEOUT_S) as response:
            return json.loads(response.read())
    except (OSError, ValueError):
        return None


class Agent:
    """The operations; requests reach them only once ``zenohlink.serve`` checked their signature."""

    def __init__(self, profiles: dict[str, dict[str, Any]], runner=subprocess.run) -> None:
        self.profiles = profiles
        self.run = runner
        self.lock = threading.Lock()
        self.starting: set[str] = set()

    def start(self, request: dict[str, Any]) -> dict[str, Any]:
        profile_name = str(request.get("profile", ""))
        profile = self.profiles.get(profile_name)
        if profile is None:
            raise ValueError(f"unknown profile {profile_name!r}")
        name = str(request.get("name", ""))
        key = str(request.get("key", ""))
        max_sessions = request.get("maxSessions", 1)
        if not NAME_PATTERN.match(name):
            raise ValueError(f"bad server name {name!r}")
        if not KEY_PATTERN.match(key):
            raise ValueError(f"bad server key {key!r}")
        if not isinstance(max_sessions, int) or not 0 <= max_sessions <= MAX_SESSIONS_LIMIT:
            raise ValueError(f"maxSessions must be an integer from 0 to {MAX_SESSIONS_LIMIT}")
        idle_exit_s = request.get("idleExitS", 0)
        if not isinstance(idle_exit_s, int) or not 0 <= idle_exit_s <= IDLE_EXIT_LIMIT_S:
            raise ValueError(f"idleExitS must be an integer from 0 to {IDLE_EXIT_LIMIT_S}")
        with self.lock:
            if name in self.starting:
                raise ValueError(f"{name} is already starting")
            self.starting.add(name)
        try:
            prefix = str(profile.get("zenohPrefix", "xavier")).strip("/")
            location = f"zenoh://{prefix}/{name}"
            metrics_port = free_port()
            admin_token = secrets.token_hex(16)
            labels = {
                "managed": "true",
                "key": key,
                "profile": profile_name,
                "metrics-port": str(metrics_port),
                "location": location,
                "admin-token": admin_token,
            }
            command = [os.path.expanduser(str(item)) for item in profile["command"]]
            command += ["--name", name, "--port", str(free_port()), "--zenoh-name", f"{prefix}/{name}"]
            command += ["--max-sessions", str(max_sessions), "--metrics-port", str(metrics_port)]
            if idle_exit_s:
                command += ["--idle-exit-s", str(idle_exit_s)]
            for label, value in labels.items():
                command += ["--label", f"{LABEL_PREFIX}/{label}={value}"]
            logger.info("starting %s from profile %s", name, profile_name)
            # the server and its container get their own admin token, never the agent's
            env = {key: value for key, value in os.environ.items() if key != TOKEN_ENV}
            env["REMOTER_ADMIN_TOKEN"] = admin_token
            result = self.run(command, capture_output=True, text=True, timeout=START_TIMEOUT_S, check=False, env=env)
            if result.returncode != 0:
                tail = (result.stderr or result.stdout or "").strip().splitlines()[-5:]
                raise RuntimeError(f"{name} did not start: {' | '.join(tail)}")
            logger.info("%s serves as %s", name, location)
            return {"name": name, "location": location}
        finally:
            with self.lock:
                self.starting.discard(name)

    def list(self, request: dict[str, Any]) -> dict[str, Any]:
        out = self.run(
            ["docker", "ps", "-a", "--filter", f"label={LABEL_PREFIX}/managed=true", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
        servers = []
        for line in out.splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            labels = parse_labels(item.get("Labels", ""))
            name = item.get("Names", "")
            running = item.get("State") == "running"
            servers.append(
                {
                    "name": name,
                    "key": labels.get(f"{LABEL_PREFIX}/key", ""),
                    "profile": labels.get(f"{LABEL_PREFIX}/profile", ""),
                    "location": labels.get(f"{LABEL_PREFIX}/location", ""),
                    "running": running,
                    "starting": name in self.starting,
                    "metrics": metrics(
                        labels.get(f"{LABEL_PREFIX}/metrics-port", "0"), labels.get(f"{LABEL_PREFIX}/admin-token", "")
                    )
                    if running
                    else None,
                }
            )
        return {"servers": servers, "gpus": gpus()}

    def _labels(self, name: str) -> dict[str, str]:
        out = self.run(
            ["docker", "inspect", "--format", "{{json .Config.Labels}}", name],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
        labels = json.loads(out or "{}") or {}
        if labels.get(f"{LABEL_PREFIX}/managed") != "true":
            raise ValueError(f"{name} is not a server of this agent")
        return labels

    def move(self, request: dict[str, Any]) -> dict[str, Any]:
        name = str(request.get("name", ""))
        if not NAME_PATTERN.match(name):
            raise ValueError(f"bad server name {name!r}")
        connection = str(request.get("connection", ""))
        location = str(request.get("location", ""))
        if not connection or len(connection) > 512:
            raise ValueError("bad connection")
        if not MOVE_LOCATION.match(location):
            raise ValueError(f"bad move location {location!r}")
        labels = self._labels(name)
        port = int(labels.get(f"{LABEL_PREFIX}/metrics-port", "0"))
        body = json.dumps({"connection": connection, "location": location}).encode()
        http_request = urllib.request.Request(
            f"http://127.0.0.1:{port}/move",
            data=body,
            headers={"Authorization": f"Bearer {labels.get(f'{LABEL_PREFIX}/admin-token', '')}"},
            method="POST",
        )
        with urllib.request.urlopen(http_request, timeout=METRICS_TIMEOUT_S) as response:
            response.read()
        return {"name": name, "marked": True}

    def stop(self, request: dict[str, Any]) -> dict[str, Any]:
        name = str(request.get("name", ""))
        if not NAME_PATTERN.match(name):
            raise ValueError(f"bad server name {name!r}")
        try:
            self._labels(name)  # only this agent's servers, as for move
        except subprocess.CalledProcessError:
            return {"name": name, "stopped": True}  # already gone
        self.run(["docker", "rm", "-f", name], capture_output=True, text=True, timeout=60, check=False)
        return {"name": name, "stopped": True}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", required=True, help="agent name; served under xavier/agent/<name>/")
    parser.add_argument("--profiles", required=True, help="JSON file of profile -> {command, zenohPrefix}")
    parser.add_argument("--token-file", help=f"file holding the shared token (default: ${TOKEN_ENV})")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    token = Path(args.token_file).read_text().strip() if args.token_file else os.environ.get(TOKEN_ENV, "")
    if not token:
        raise SystemExit(f"{TOKEN_ENV} or --token-file must be set: the agent runs containers on request")
    auth = zenohlink.Auth(token)
    agent = Agent(json.loads(Path(args.profiles).read_text()))
    session = zenohlink.open_session()
    queryables = [
        zenohlink.serve(session, args.name, op, getattr(agent, op), auth) for op in ("start", "list", "move", "stop")
    ]
    logger.info("agent %s serving %s on %s", args.name, sorted(agent.profiles), zenohlink.agent_key(args.name, "*"))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()
    for queryable in queryables:
        queryable.undeclare()
    session.close()


if __name__ == "__main__":
    main()
