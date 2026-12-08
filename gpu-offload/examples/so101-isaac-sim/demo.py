#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Drive the SO-101 fleet demo from Linux, macOS, or Windows.

The robot and offload nodes are either two Azure VMs (EDGE=azure, the default) or a
lab Kubernetes cluster (EDGE=lab, see DEMO.md); the overflow is the Azure deployment's
overflow VM either way.

    python demo.py deploy            create the resource group, VMs, and k3s cluster (Terraform)
    python demo.py jit               request just-in-time SSH for your address
    python demo.py copy              copy the repository, checkpoint, and node addresses to the VMs
    python demo.py nodes             save the VMs' addresses to nodes.json (to copy from another machine)
    python demo.py setup             prepare the cluster and start the overflow server
    python demo.py run [--per-robot] launch the fleet (batched, or one pod and server per robot)
    python demo.py status            where every robot's session landed
    python demo.py stop              stop the fleet (--overflow: the overflow server too)
    python demo.py ssh [robots]      open a shell on a node with the demo's SSH settings
    python demo.py view              one browser tab with every robot's camera, from any layout
    python demo.py destroy           delete the Azure deployment

    python demo.py --edge lab setup  the same commands against the lab cluster

Standard library only. Needs on PATH: az (logged in), terraform (deploy, destroy), and
the OpenSSH client (ssh, ssh-add), which Windows 10 and later include. Settings come from
config.env next to this file (see config.env.example).
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

EXAMPLE_DIR = Path(__file__).resolve().parent
TF_DIR = EXAMPLE_DIR / "azure" / "terraform"
GPU_OFFLOAD_DIR = EXAMPLE_DIR.parents[1]
NODE_SCRIPTS = "gpu-offload/examples/so101-isaac-sim/node"  # under the repository root on a node
ROLES = ("robots", "offload", "overflow")
EDGES = ("azure", "lab")
COPY_EXCLUDES = {
    ".venv",
    "__pycache__",
    ".pytest_cache",
    "outputs",
    ".terraform",
    ".git",
    "node_modules",
}
COPY_EXCLUDED_FILES = {
    "config.env",
    "nodes.json",
    "demo.auto.tfvars.json",
    "terraform.tfstate",
    "terraform.tfstate.backup",
}


class DemoError(RuntimeError):
    pass


def info(message: str) -> None:
    print(f"== {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- configuration


def load_config(path: Path) -> dict[str, str]:
    """Read config.env: KEY="value" lines; ~ and $HOME / ${VAR} are expanded."""
    if not path.is_file():
        raise DemoError(f"config not found: {path} (copy config.env.example to config.env and edit it)")
    os.environ.setdefault("HOME", str(Path.home()))
    config: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, sep, value = line.partition("=")
        if not sep or not key.strip().isidentifier():
            raise DemoError(f'{path}:{number}: expected KEY="value", got {raw!r}')
        value = value.strip()
        if value[:1] in ("'", '"'):
            end = value.find(value[0], 1)
            if end < 0:
                raise DemoError(f"{path}:{number}: unterminated quote in {raw!r}")
            value = value[1:end]  # anything after the closing quote is a comment
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()
        config[key.strip()] = os.path.expandvars(value)
    config.setdefault("NAME_PREFIX", "xavierdemo")
    config.setdefault("ADMIN_USERNAME", "azureuser")
    config.setdefault("LOCATION", "westus3")
    config["RESOURCE_GROUP"] = f"{config['NAME_PREFIX']}-rg"
    return config


def expand(path: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(path)))


def flag(config: dict[str, str], key: str, default: bool) -> bool:
    return config.get(key, "true" if default else "false").strip().lower() == "true"


# ---------------------------------------------------------------- external tools


def tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise DemoError(f"{name} is not on PATH")
    return found


def run(args: list[str], *, capture: bool = False, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(
        args,
        check=False,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        **kwargs,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or "").strip() if capture else ""
        raise DemoError(f"{Path(args[0]).name} {' '.join(args[1:3])} ... failed (exit {result.returncode}) {detail}")
    return result


def az(*args: str) -> str:
    return run([tool("az"), *args], capture=True).stdout.replace("\r", "").strip()


def az_json(*args: str):
    return json.loads(az(*args, "-o", "json"))


def subscription_id(config: dict[str, str]) -> str:
    sub = config.get("SUBSCRIPTION_ID", "").strip()
    if not sub:
        sub = az("account", "show", "--query", "id", "-o", "tsv")
    if not sub:
        raise DemoError("no subscription: run az login or set SUBSCRIPTION_ID")
    return sub


def terraform(*args: str, capture: bool = False) -> subprocess.CompletedProcess:
    return run([tool("terraform"), f"-chdir={TF_DIR}", *args], capture=capture)


def public_address() -> str:
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=10) as response:
            return response.read().decode().strip()
    except OSError as exc:
        raise DemoError("could not detect your public address; set SSH_SOURCE_CIDRS") from exc


def ssh_source_cidrs(config: dict[str, str]) -> list[str]:
    configured = config.get("SSH_SOURCE_CIDRS", "").split()
    return configured or [f"{public_address()}/32"]


# ---------------------------------------------------------------- SSH


def _openssh_key_is_encrypted(text: str) -> bool | None:
    """True/False for an OpenSSH- or PEM-format private key, None if unknown."""
    if "ENCRYPTED" in text or "Proc-Type: 4,ENCRYPTED" in text:
        return True
    if "BEGIN OPENSSH PRIVATE KEY" not in text:
        return None
    body = "".join(line for line in text.splitlines() if line and not line.startswith("-----"))
    try:
        blob = base64.b64decode(body)
    except ValueError:
        return None
    magic = b"openssh-key-v1\0"
    if not blob.startswith(magic):
        return None
    (length,) = struct.unpack(">I", blob[len(magic) : len(magic) + 4])
    cipher = blob[len(magic) + 4 : len(magic) + 4 + length]
    return cipher != b"none"


def _agent_public_keys() -> set[str]:
    ssh_add = shutil.which("ssh-add")
    if not ssh_add:
        return set()
    result = run([ssh_add, "-L"], capture=True, check=False)
    if result.returncode != 0:
        return set()
    return {" ".join(line.split()[:2]) for line in result.stdout.splitlines() if line.strip()}


AGENT_HELP = """\
The scripts run ssh non-interactively (BatchMode), so it cannot ask for a passphrase.
Load the key into an ssh-agent once, then re-run:

  Linux / macOS / WSL:
    eval "$(ssh-agent -s)"
    ssh-add {key}

  Windows (PowerShell; enabling the agent service needs an administrator once):
    Get-Service ssh-agent | Set-Service -StartupType Automatic
    Start-Service ssh-agent
    ssh-add {key}
"""


def ssh_identity(config: dict[str, str]) -> Path | None:
    """The private key to offer, checked for a passphrase that ssh could not ask for."""
    key = config.get("SSH_PRIVATE_KEY_FILE", "").strip()
    if key:
        path = expand(key)
        if not path.is_file():
            raise DemoError(f"SSH_PRIVATE_KEY_FILE not found: {path}")
    else:
        publics = config.get("SSH_PUBLIC_KEY_FILES", "").split()
        candidate = expand(publics[0]).with_suffix("") if publics else None
        path = candidate if candidate and candidate.is_file() else None
    if path is None:
        return None  # plain ssh: agent and ~/.ssh/config
    try:
        encrypted = _openssh_key_is_encrypted(path.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        encrypted = None
    if encrypted:
        public = path.with_name(path.name + ".pub")
        loaded = _agent_public_keys()
        wanted = " ".join(public.read_text().split()[:2]) if public.is_file() else None
        if not loaded or (wanted and wanted not in loaded):
            raise DemoError(
                f"{path} is protected by a passphrase and is not loaded in an ssh-agent.\n"
                + AGENT_HELP.format(key=path)
            )
    return path


def ssh_base(config: dict[str, str], *, batch: bool = True) -> list[str]:
    args = [
        tool("ssh"),
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=20",
        "-o", "ServerAliveInterval=30",
    ]  # fmt: skip
    if not batch:
        # an interactive shell may prompt for a passphrase itself
        key = config.get("SSH_PRIVATE_KEY_FILE", "").strip()
        return args + (["-i", str(expand(key)), "-o", "IdentitiesOnly=yes"] if key else [])
    args += ["-o", "BatchMode=yes"]
    identity = ssh_identity(config)
    if identity is not None:
        args += ["-i", str(identity), "-o", "IdentitiesOnly=yes"]
    return args


# ---------------------------------------------------------------- node addresses


NODES_FILE = EXAMPLE_DIR / "nodes.json"


def _nodes_from_terraform() -> dict[str, dict[str, str]] | None:
    if not shutil.which("terraform") or not any(TF_DIR.glob("terraform.tfstate")):
        return None
    result = run([tool("terraform"), f"-chdir={TF_DIR}", "output", "-json"], capture=True, check=False)
    if result.returncode != 0:
        return None
    outputs = json.loads(result.stdout or "{}")
    public = outputs.get("public_ips", {}).get("value") or {}
    private = outputs.get("private_ips", {}).get("value") or {}
    if not all(role in public and role in private for role in ROLES):
        return None
    return {role: {"public": public[role], "private": private[role]} for role in ROLES}


def _nodes_from_az(config: dict[str, str]) -> dict[str, dict[str, str]]:
    vms = az_json("vm", "list-ip-addresses", "-g", config["RESOURCE_GROUP"])
    nodes: dict[str, dict[str, str]] = {}
    for role in ROLES:
        name = f"{config['NAME_PREFIX']}-{role}"
        for vm in vms:
            net = vm["virtualMachine"]
            if net["name"] == name:
                nodes[role] = {
                    "public": net["network"]["publicIpAddresses"][0]["ipAddress"],
                    "private": net["network"]["privateIpAddresses"][0],
                }
        if role not in nodes:
            raise DemoError(f"VM {name} not found in {config['RESOURCE_GROUP']}; run deploy first")
    return nodes


_NODES_CACHE: dict[str, tuple[dict[str, dict[str, str]], str]] = {}


def node_addresses(
    config: dict[str, str], nodes_file: str | None = None, *, announce: bool = False
) -> dict[str, dict[str, str]]:
    """The Azure VMs' addresses from, in order: --nodes FILE, nodes.json here, the local
    Terraform state, az. Looked up once per run; ``announce`` lists them.

    The first two let a machine without az or Terraform state (a faster one near the
    checkpoint, say) run copy and ssh: write the file with `demo.py nodes` where you deployed.
    """
    if nodes_file or "" not in _NODES_CACHE:
        _NODES_CACHE[nodes_file or ""] = _load_node_addresses(config, nodes_file)
    nodes, source = _NODES_CACHE[nodes_file or ""]
    if announce:
        for role in ROLES:
            info(f"{role} VM: public {nodes[role]['public']}, private {nodes[role]['private']} (from {source})")
    return nodes


def _load_node_addresses(config: dict[str, str], nodes_file: str | None) -> tuple[dict[str, dict[str, str]], str]:
    path = Path(nodes_file) if nodes_file else NODES_FILE
    if nodes_file or path.is_file():
        if not path.is_file():
            raise DemoError(f"nodes file not found: {path}")
        nodes, source = json.loads(path.read_text(encoding="utf-8")), str(path)
    elif (nodes := _nodes_from_terraform()) is not None:
        source = "the Terraform outputs"
    else:
        info(f"looking up node addresses in {config['RESOURCE_GROUP']} with az")
        nodes, source = _nodes_from_az(config), "az"
    missing = [role for role in ROLES if role not in nodes]
    if missing:
        raise DemoError(f"{source} has no addresses for {', '.join(missing)}")
    return nodes, source


def _resolve(host: str) -> str:
    """The IPv4 address of an ssh target (user@host or host), or of this machine if empty."""
    try:
        if not host:
            # the address this machine leaves by; no packet is sent
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("192.0.2.1", 9))
                return probe.getsockname()[0]
        return socket.gethostbyname(host.rsplit("@", 1)[-1])
    except OSError:
        return "address unknown"


def announce_topology(config: dict[str, str], args: argparse.Namespace) -> None:
    """Say which machines this command works with: the edge chosen with --edge, the overflow
    with OVERFLOW (Azure edge) or LAB_OVERFLOW_TRANSPORT (lab edge)."""
    if args.edge == "lab":
        control = config.get("LAB_CONTROL_HOST", "").strip()
        info(f"edge: lab cluster, control plane {control or socket.gethostname() + ' (this machine)'}")
        info(f"robots: {config.get('LAB_ROBOTS_NODE', '?')} (view on {config.get('LAB_VIEW_ADDRESS', '?')})")
        info(f"offload: {config.get('LAB_OFFLOAD_NODE', '?')}")
        vm = node_addresses(config, args.nodes)["overflow"]
        if (config.get("LAB_OVERFLOW_TRANSPORT", "") or "tcp").strip() == "zenoh":
            info(f"overflow: zenoh://xavier/overflow-lab on the Azure overflow VM {vm['public']}, via Zenoh routers")
        else:
            port = config.get("LAB_OVERFLOW_PORT", "30003") or "30003"
            info(f"overflow: {vm['public']}:{port}, the Azure overflow VM")
        return
    nodes = node_addresses(config, args.nodes)
    source = _NODES_CACHE[args.nodes or ""][1]
    info(f"edge: Azure k3s cluster (addresses from {source})")
    for role in ("robots", "offload"):
        info(f"{role}: Azure VM, public {nodes[role]['public']}, private {nodes[role]['private']}")
    if overflow_location(config, args.edge) == "lab-machine":
        machine = config.get("OVERFLOW_MACHINE", "").strip()
        name = machine or f"{socket.gethostname()} (this machine)"
        address = _resolve(machine)
        info(f"overflow: lab machine {name}, {address}, as zenoh://{LAB_MACHINE_OVERFLOW} through the Zenoh hub")
    else:
        vm = nodes["overflow"]
        info(f"overflow: Azure VM, public {vm['public']}, private {vm['private']}")


def cmd_nodes(config: dict[str, str], args: argparse.Namespace) -> None:
    nodes = _nodes_from_terraform() or _nodes_from_az(config)
    out = Path(args.output) if args.output else NODES_FILE
    out.write_text(json.dumps(nodes, indent=2) + "\n", encoding="utf-8")
    info(f"wrote {out}; copy it next to demo.py on another machine (with config.env) to run copy and ssh there")


# ---------------------------------------------------------------- deploy / destroy


def write_tfvars(config: dict[str, str], *, for_destroy: bool = False) -> None:
    keys = []
    for file in config.get("SSH_PUBLIC_KEY_FILES", "").split():
        path = expand(file)
        if path.is_file():
            keys.append(path.read_text(encoding="utf-8").strip())
        elif not for_destroy:
            raise DemoError(f"public key not found: {path}")
    if not keys:
        if not for_destroy:
            raise DemoError("set SSH_PUBLIC_KEY_FILES in config.env")
        keys = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPlaceholderOnlyUsedForDestroy00000000000"]
    corpnet = flag(config, "ALLOW_CORPNET", False)
    jit = flag(config, "ENABLE_JIT_POLICY", True)
    view = config.get("VIEW_ALLOWED_CIDRS", "").split()
    if not view and not corpnet and for_destroy:
        view = ["127.0.0.1/32"]  # destroy only needs the variable to be set
    if not view and not corpnet:
        raise DemoError(
            'set VIEW_ALLOWED_CIDRS (or ALLOW_CORPNET="true" in a Microsoft tenant) so the browser view can be opened'
        )
    if corpnet and jit:
        info(
            "warning: ALLOW_CORPNET with ENABLE_JIT_POLICY: JIT's deny rule for port 22 overrides the CorpNet rule; "
            'set ENABLE_JIT_POLICY="false"'
        )
    ssh_cidrs: list[str] = []
    if not jit and not for_destroy and (config.get("SSH_SOURCE_CIDRS") or not corpnet):
        ssh_cidrs = ssh_source_cidrs(config)
    tfvars = {
        "subscription_id": subscription_id(config),
        "location": config["LOCATION"],
        "name_prefix": config["NAME_PREFIX"],
        "admin_username": config["ADMIN_USERNAME"],
        "ssh_public_keys": keys,
        "robot_vm_size": config.get("ROBOT_VM_SIZE", "Standard_NV36ads_A10_v5"),
        "offload_vm_size": config.get("OFFLOAD_VM_SIZE", "Standard_NV18ads_A10_v5"),
        "overflow_vm_size": config.get("OVERFLOW_VM_SIZE", "Standard_NV18ads_A10_v5"),
        "view_allowed_cidrs": view,
        "enable_jit_policy": jit,
        "allow_corpnet": corpnet,
        "first_party_usage_tag": config.get("FIRST_PARTY_USAGE_TAG", ""),
        "ssh_allowed_cidrs": ssh_cidrs,
        "lab_overflow_port": int(config.get("LAB_OVERFLOW_PORT", "30003") or 30003),
        "overflow_allowed_cidrs": config.get("OVERFLOW_ALLOWED_CIDRS", "").split(),
        "zenoh_router_port": int(config.get("ZENOH_ROUTER_PORT", "31448") or 31448),
    }
    (TF_DIR / "demo.auto.tfvars.json").write_text(json.dumps(tfvars, indent=2) + "\n", encoding="utf-8")
    info(f"subscription {tfvars['subscription_id']}, {config['LOCATION']}, resource group {config['RESOURCE_GROUP']}")


def terraform_ready() -> bool:
    """True when .terraform holds the providers the lock file selects.

    A .terraform directory alone is not enough: after a provider upgrade, a copy of the
    working tree, or a lock file from another platform, Terraform refuses to run with
    "Required plugins are not installed". validate fails the same way and is quick.
    """
    if not (TF_DIR / ".terraform").is_dir():
        return False
    result = run([tool("terraform"), f"-chdir={TF_DIR}", "validate", "-no-color"], capture=True, check=False)
    output = result.stdout + result.stderr
    stale = ("terraform init", "Required plugins are not installed", "cached in .terraform", "Module not installed")
    return result.returncode == 0 or not any(marker in output for marker in stale)


def cmd_deploy(config: dict[str, str], args: argparse.Namespace) -> None:
    tfvars = TF_DIR / "demo.auto.tfvars.json"
    if args.destroy and tfvars.is_file():
        # Tearing down needs Terraform's variables to be set, not correct: reuse the
        # ones the deployment was made with instead of re-checking keys and addresses.
        info(f"reusing {tfvars.name} from the deployment")
    elif args.destroy:
        write_tfvars(config, for_destroy=True)
    else:
        write_tfvars(config)
    if args.init or not terraform_ready():
        info("terraform init (downloads the providers on first use)")
        terraform("init", "-input=false")
    action = "destroy" if args.destroy else "apply"
    info(f"terraform {action}")
    terraform(action, *(["-auto-approve"] if args.yes else []))
    if action == "apply":
        terraform("output", "next_steps")


# ---------------------------------------------------------------- JIT


def cmd_jit(config: dict[str, str], args: argparse.Namespace) -> None:
    if not flag(config, "ENABLE_JIT_POLICY", True):
        info("ENABLE_JIT_POLICY is false: SSH is already open to CorpNet or SSH_SOURCE_CIDRS; nothing to request")
        return
    sub = subscription_id(config)
    rg, prefix, location = config["RESOURCE_GROUP"], config["NAME_PREFIX"], config["LOCATION"]
    cidrs = ssh_source_cidrs(config)
    hours = int(config.get("JIT_DURATION_HOURS", "3") or 3)
    ids = [az("vm", "show", "-g", rg, "-n", f"{prefix}-{role}", "--query", "id", "-o", "tsv") for role in ROLES]
    body = {
        "virtualMachines": [
            {
                "id": vm,
                "ports": [{"number": 22, "duration": f"PT{hours}H", "allowedSourceAddressPrefixes": cidrs}],
            }
            for vm in ids
        ]
    }
    uri = (
        f"https://management.azure.com/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Security/"
        f"locations/{location}/jitNetworkAccessPolicies/{prefix}-jit/initiate?api-version=2020-01-01"
    )
    # the body goes through a file: quoting JSON on a Windows command line is fragile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
        json.dump(body, handle)
    try:
        info(f"requesting SSH for {' '.join(cidrs)} for {hours} h")
        az("rest", "--method", "post", "--uri", uri, "--body", f"@{handle.name}", "--output", "none")
    finally:
        os.unlink(handle.name)
    info("granted; the network rules appear within a minute")


# ---------------------------------------------------------------- copy


class Progress:
    def __init__(self, label: str, total: int) -> None:
        self.label, self.total, self.done, self.start = label, max(total, 1), 0, time.monotonic()
        self.last = 0.0
        self.tty = sys.stderr.isatty()

    def add(self, count: int) -> None:
        self.done += count
        now = time.monotonic()
        if now - self.last >= 0.5 or self.done >= self.total:
            self.last = now
            self.draw(now)

    def draw(self, now: float) -> None:
        fraction = min(self.done / self.total, 1.0)
        rate = self.done / max(now - self.start, 1e-6) / 1e6
        eta = (self.total - self.done) / (rate * 1e6) if rate > 0 else 0
        bar = "#" * int(fraction * 30)
        line = (
            f"   {self.label:<9} [{bar:<30}] {fraction * 100:5.1f}% "
            f"{self.done / 1e6:7.0f}/{self.total / 1e6:.0f} MB {rate:6.1f} MB/s "
            f"eta {int(eta) // 60}:{int(eta) % 60:02d}"
        )
        if self.tty:
            print("\r" + line, end="", file=sys.stderr, flush=True)
        elif fraction >= 1.0 or int(fraction * 10) != int((self.done - 1) / self.total * 10):
            print(line, file=sys.stderr, flush=True)

    def finish(self) -> None:
        if self.tty:
            self.draw(time.monotonic())
            print(file=sys.stderr, flush=True)


class _CountingReader(io.RawIOBase):
    def __init__(self, handle, progress: Progress) -> None:
        self.handle, self.progress = handle, progress

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        data = self.handle.read(len(buffer))
        buffer[: len(data)] = data
        self.progress.add(len(data))
        return len(data)


def _is_text_with_crlf(data: bytes) -> bool:
    return b"\0" not in data[:8192] and b"\r\n" in data


def collect_files(checkpoint: Path) -> list[tuple[Path, str]]:
    """(source, path in the remote home) for the gpu-offload tree and the checkpoint."""
    files: list[tuple[Path, str]] = []
    for root, dirs, names in os.walk(GPU_OFFLOAD_DIR):
        dirs[:] = sorted(d for d in dirs if d not in COPY_EXCLUDES)
        rel_root = Path(root).relative_to(GPU_OFFLOAD_DIR)
        for name in sorted(names):
            if name in COPY_EXCLUDED_FILES or name.endswith(".tfstate"):
                continue
            source = Path(root) / name
            if source.is_file() and not source.is_symlink():
                files.append((source, (Path("physical-ai-toolchain/gpu-offload") / rel_root / name).as_posix()))
    for source in sorted(checkpoint.rglob("*")):
        if source.is_file():
            files.append((source, (Path("xavier-demo/checkpoint") / source.relative_to(checkpoint)).as_posix()))
    return files


def stream_tar(target_stdin, files: list[tuple[Path, str]], extra: dict[str, bytes], progress: Progress) -> None:
    with tarfile.open(fileobj=target_stdin, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for name, data in extra.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode, entry.mtime = len(data), 0o644, int(time.time())
            tar.addfile(entry, io.BytesIO(data))
        for source, name in files:
            entry = tarfile.TarInfo(name)
            entry.mtime = int(source.stat().st_mtime)
            size = source.stat().st_size
            if size < 4 * 1024 * 1024:
                data = source.read_bytes()
                # a Windows checkout may carry CRLF line endings; the VMs need LF
                if _is_text_with_crlf(data):
                    data = data.replace(b"\r\n", b"\n")
                # Windows has no executable bit: mark scripts by their shebang
                entry.mode = 0o755 if data.startswith(b"#!") else 0o644
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
                progress.add(size)
            else:
                entry.mode, entry.size = 0o644, size
                with source.open("rb") as handle:
                    tar.addfile(entry, io.BufferedReader(_CountingReader(handle, progress), 1024 * 1024))


CHECKPOINT_REMOTE = "xavier-demo/checkpoint"


def remote_checkpoint_sizes(ssh: list[str], target: str) -> dict[str, int]:
    """Size of every checkpoint file already on a VM, by its path in the remote home."""
    listing = run(
        [*ssh, target, f"cd ~/{CHECKPOINT_REMOTE} 2>/dev/null && find . -type f -printf '%P\\t%s\\n' || true"],
        capture=True,
        check=False,
    )
    sizes: dict[str, int] = {}
    for line in (listing.stdout or "").splitlines():
        name, _, size = line.rpartition("\t")
        if name and size.isdigit():
            sizes[f"{CHECKPOINT_REMOTE}/{name}"] = int(size)
    return sizes


def cmd_copy(config: dict[str, str], args: argparse.Namespace) -> None:
    checkpoint = expand(config.get("CHECKPOINT_DIR", ""))
    if not (checkpoint / "config.json").is_file() or not (checkpoint / "model.safetensors").is_file():
        raise DemoError(
            f"CHECKPOINT_DIR must be the pretrained_model directory (config.json, model.safetensors): {checkpoint}"
        )
    ssh = ssh_base(config)
    nodes = node_addresses(config, args.nodes, announce=True)
    admin = config["ADMIN_USERNAME"]
    nodes_env = "\n".join(
        [
            f"# written by demo.py copy on {time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())}",
            "EDGE=azure",
            f"DEMO_ADMIN={admin}",
            *(f"{role.upper()}_PUBLIC_IP={nodes[role]['public']}" for role in ROLES),
            *(f"{role.upper()}_PRIVATE_IP={nodes[role]['private']}" for role in ROLES),
            f"ROBOTS={config.get('ROBOTS', '3')}",
            f"MAX_SESSIONS={config.get('MAX_SESSIONS', '2')}",
            "VIEW_NODE_PORT=30211",
            "OVERFLOW_PORT=30002",
            f"CHECKPOINT_DIR=/home/{admin}/xavier-demo/checkpoint",
            "",
        ]
    ).encode()
    all_files = collect_files(checkpoint)
    total = sum(source.stat().st_size for source, _ in all_files)
    info(f"{len(all_files)} files, {total / 1e9:.2f} GB per node (repository and checkpoint)")
    roles = [args.node] if args.node else list(ROLES)
    for role in roles:
        target = f"{admin}@{nodes[role]['public']}"
        probe = run([*ssh, target, "true"], capture=True, check=False)
        if probe.returncode != 0:
            message = (probe.stderr or "").strip().splitlines()[-1:] or ["no output"]
            hint = (
                "the key was refused: set SSH_PRIVATE_KEY_FILE to the private key of a key in SSH_PUBLIC_KEY_FILES, "
                "or leave it empty to use your agent and ~/.ssh/config"
                if "Permission denied" in message[0]
                else "the network: CorpNet rule, JIT access (python demo.py jit), or SSH_SOURCE_CIDRS"
            )
            raise DemoError(f"cannot reach {target}: {message[0]}\n  likely cause: {hint}")
        files = all_files
        if not args.full:
            # a checkpoint file already there at the same size is the same file: the repository
            # (a few MB) goes every time, the checkpoint (about 1.2 GB) only when it changed
            present = remote_checkpoint_sizes(ssh, target)
            files = [(source, name) for source, name in all_files if present.get(name) != source.stat().st_size]
            skipped = len(all_files) - len(files)
            if skipped:
                info(f"{role}: {skipped} checkpoint files already there, skipped (--full copies them anyway)")
        size = sum(source.stat().st_size for source, _ in files)
        info(f"copying to {role} ({target}): {size / 1e6:.0f} MB")
        progress = Progress(role, size)
        remote = subprocess.Popen(
            [*ssh, target, "mkdir -p ~/physical-ai-toolchain ~/xavier-demo && tar -xf - -C ~"],
            stdin=subprocess.PIPE,
        )
        try:
            stream_tar(remote.stdin, files, {"xavier-demo/nodes.env": nodes_env}, progress)
        except BrokenPipeError as exc:
            raise DemoError(f"the copy to {role} was cut off; the remote tar failed (see above)") from exc
        finally:
            if remote.stdin:
                remote.stdin.close()
        if remote.wait() != 0:
            raise DemoError(f"extracting on {role} failed (exit {remote.returncode})")
        progress.finish()
    if not getattr(args, "quiet", False):
        print("\nNext:\n  python demo.py setup\n")


# ---------------------------------------------------------------- ssh


VIEW_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>SO-101 fleet</title>
<style>body{background:#111;color:#eee;font-family:sans-serif;margin:1rem}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(440px,1fr));gap:1rem}
figure{margin:0;border:6px solid #444} img{width:100%;display:block}
figcaption{padding:.35rem .5rem;font-size:.9rem;background:#000}
.edge,.orange{border-color:#e05022} .overflow,.teal{border-color:#00cc80}
#summary{margin:.5rem 0 1rem;font-size:1.05rem}
button{font-size:1rem;margin-right:.5rem;padding:.3rem .9rem}</style></head>
<body><h2>SO-101 simulated fleet</h2>
<div><button onclick="control('restart')">Restart</button><button onclick="control('standby')">Standby</button>
<span id="control"></span></div>
<div id="summary">connecting...</div><div class="grid" id="grid"></div>
<script>
const tiles = {};
async function control(action) {
  document.getElementById('control').textContent = `${action}...`;
  const r = await (await fetch(`/control/${action}`, {method: 'POST'})).json();
  document.getElementById('control').textContent = `${action} sent to ${r.answered} pod(s)`;
}
async function refresh() {
  const s = await (await fetch('/status.json')).json();
  const grid = document.getElementById('grid');
  let edge = 0, overflow = 0, lifted = 0, episodes = 0;
  for (const r of s.robots) {
    let t = tiles[r.key];
    if (!t) {
      t = document.createElement('figure');
      t.innerHTML = `<img src="${r.stream}" alt="${r.key}"><figcaption></figcaption>`;
      grid.appendChild(t); tiles[r.key] = t;
    }
    t.className = r.role || '';
    if (r.role === 'overflow') overflow++; else edge++;
    lifted += r.successes || 0; episodes += r.episodes || 0;
    t.querySelector('figcaption').textContent = `${r.label}: ${r.role || 'server'} ${r.server}  `
      + `chunk ${r.latency_mean_ms ?? '-'} ms mean, ${r.latency_p95_ms ?? '-'} ms p95  `
      + `lifted ${r.successes ?? 0}/${r.episodes ?? 0}` + (r.dead ? `  (${r.dead})` : '');
  }
  const states = [...new Set(s.robots.map(r => r.state).filter(Boolean))].join(', ');
  document.getElementById('summary').textContent = s.robots.length
    ? `${s.robots.length} robots (${states || 'running'}): ${edge} on edge servers, ${overflow} on overflow; `
      + `${lifted}/${episodes} cubes lifted`
      + (s.unreachable.length ? `; unreachable: ${s.unreachable.join(', ')}` : '')
    : `no robot views answered (${s.unreachable.join(', ')})`;
}
refresh(); setInterval(() => refresh().catch(() => {}), 1000);
</script></body></html>"""


def _fetch_status(base: str) -> tuple[str, dict | None]:
    try:
        with urllib.request.urlopen(f"{base}/status.json", timeout=3) as response:
            return base, json.loads(response.read().decode())
    except (OSError, ValueError):
        return base, None


def view_bases(config: dict[str, str], args: argparse.Namespace) -> list[str]:
    """Base URLs of the robots' view ports (one per fleet pod), from --url or the edge's robot node."""
    if getattr(args, "url", None):
        return [url.rstrip("/") for url in args.url]
    if args.edge == "lab":
        host = lab_setting(config, "LAB_VIEW_ADDRESS")
    else:
        host = node_addresses(config, args.nodes)["robots"]["public"]
    first = int(config.get("VIEW_NODE_PORT", "30211") or 30211)
    return [f"http://{host}:{port}" for port in range(first, first + args.ports)]


def _post_control(base: str, action: str) -> tuple[str, dict | None]:
    request = urllib.request.Request(f"{base}/control/{action}", data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return base, json.loads(response.read().decode())
    except (OSError, ValueError):
        return base, None


def send_control(bases: list[str], action: str) -> dict[str, dict]:
    """POST /control/<action> to every view that answers; their replies by base URL."""
    with ThreadPoolExecutor(max_workers=len(bases)) as pool:
        return {base: reply for base, reply in pool.map(lambda b: _post_control(b, action), bases) if reply}


def cmd_control(config: dict[str, str], args: argparse.Namespace) -> None:
    """restart: every fleet pod starts a fresh run with the scene already loaded; standby: they
    end the current run and release their sessions. Needs a fleet started with standby (run)."""
    action = args.command
    bases = view_bases(config, args)
    replies = send_control(bases, action)
    if not replies:
        raise DemoError(
            f"no fleet pod answered on {bases[0]} .. {bases[-1].rsplit(':', 1)[-1]}; start one with python demo.py run"
        )
    runs = {base: reply.get("run", 0) for base, reply in replies.items()}
    info(f"{action} sent to {len(replies)} fleet pod(s)")
    if action != "restart" or args.no_wait:
        return
    info("waiting for every robot to hold a session again")
    deadline = time.monotonic() + args.timeout
    while True:
        with ThreadPoolExecutor(max_workers=len(runs)) as pool:
            statuses = dict(pool.map(_fetch_status, runs))
        ready = [
            status
            for base, status in statuses.items()
            if status and status.get("run", 0) > runs[base] and status.get("state") == "running"
        ]
        if len(ready) == len(runs):
            break
        if time.monotonic() > deadline:
            raise DemoError(f"{len(ready)} of {len(runs)} fleet pod(s) running again after {args.timeout} s")
        time.sleep(2)
    for status in sorted(ready, key=lambda st: min(r.get("number", r["robot"]) for r in st["robots"])):
        for robot in status["robots"]:
            where = robot.get("dead") or f"{robot.get('role') or 'server'} {robot['server']}"
            info(f"robot {robot.get('number', robot['robot'])}: {where}")


def cmd_view(config: dict[str, str], args: argparse.Namespace) -> None:
    """Serve one page that shows every robot's view, whichever layout is running.

    Video streams go straight from the robot node to the browser; only the small
    status documents pass through here, merged from every view port.
    """
    bases = view_bases(config, args)

    def merged() -> dict:
        robots, unreachable = [], []
        with ThreadPoolExecutor(max_workers=len(bases)) as pool:
            for base, status in pool.map(_fetch_status, bases):
                if status is None:
                    continue
                port = base.rsplit(":", 1)[-1]
                for robot in status.get("robots", []):
                    robot["state"] = status.get("state")
                    robot["key"] = f"port {port} robot {robot['robot']}"  # unique across views
                    robot["label"] = f"robot {robot.get('number', robot['robot'])}"
                    robot["stream"] = f"{base}/robot/{robot['robot']}.mjpg"
                    robots.append(robot)
        if not robots:
            unreachable = bases
        return {"robots": robots, "unreachable": unreachable}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_POST(self) -> None:
            action = self.path.removeprefix("/control/")
            if action not in ("restart", "standby"):
                self.send_error(404)
                return
            body = json.dumps({"answered": len(send_control(bases, action))}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/status.json":
                body, kind = json.dumps(merged()).encode(), "application/json"
            elif self.path in ("/", "/index.html"):
                body, kind = VIEW_PAGE.encode(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    info(f"fleet view on {url} (watching {bases[0]} .. {bases[-1].rsplit(':', 1)[-1]}); Ctrl+C to stop")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def cmd_ssh(config: dict[str, str], args: argparse.Namespace) -> None:
    if args.edge == "lab" and args.node != "overflow":
        host = config.get("LAB_CONTROL_HOST", "").strip()
        if not host:
            raise DemoError("LAB_CONTROL_HOST is empty: the lab cluster is this machine")
        sys.exit(subprocess.call([tool("ssh"), "-t", host, *args.command]))
    ssh = ssh_base(config, batch=False)
    address = node_addresses(config, args.nodes, announce=True)[args.node]["public"]
    sys.exit(subprocess.call([*ssh, "-t", f"{config['ADMIN_USERNAME']}@{address}", *args.command]))


# ---------------------------------------------------------------- the demo on the cluster


def lab_setting(config: dict[str, str], key: str) -> str:
    value = config.get(key, "").strip()
    if not value:
        raise DemoError(f"set {key} in config.env for the lab cluster (see config.env.example)")
    return value


def run_node_script(
    config: dict[str, str], args: argparse.Namespace, script: str, *script_args: str, stdin: bytes | None = None
) -> int:
    """Run a node/ script on the cluster's control plane: the robot VM, the lab's
    LAB_CONTROL_HOST over SSH, or this machine when LAB_CONTROL_HOST is empty.

    With stdin, run `cat > FILE` style commands instead: script is then a shell command.
    """
    interactive = sys.stdin.isatty() and stdin is None
    if args.edge == "lab":
        host = config.get("LAB_CONTROL_HOST", "").strip()
        repo = config.get("LAB_REPO_DIR", "~/physical-ai-toolchain").strip().rstrip("/")
        if not host:
            if stdin is not None:
                return subprocess.run(["bash", "-c", script], input=stdin, check=False).returncode
            return subprocess.call(["bash", str(EXAMPLE_DIR / "node" / script), *script_args])
        # -A: the lab node reaches the overflow VM with your keys
        ssh = [tool("ssh"), "-A", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", host]
    else:
        repo = "~/physical-ai-toolchain"
        address = node_addresses(config, args.nodes)["robots"]["public"]
        ssh = [*ssh_base(config), f"{config['ADMIN_USERNAME']}@{address}"]
    if stdin is not None:
        return subprocess.run([*ssh, script], input=stdin, check=False).returncode
    # ~ in the path stays unquoted so the node's shell expands it
    command = " ".join([f"{repo}/{NODE_SCRIPTS}/{script}", *map(shlex.quote, script_args)])
    return subprocess.call([*ssh[:1], *(["-t"] if interactive else []), *ssh[1:], command])


def lab_nodes_env(config: dict[str, str], args: argparse.Namespace) -> bytes:
    """nodes.env for a lab cluster: its nodes from config.env, the overflow VM from Azure."""
    azure = node_addresses(config, args.nodes)
    overflow = azure["overflow"]
    admin = config["ADMIN_USERNAME"]
    port = config.get("LAB_OVERFLOW_PORT", "30003") or "30003"
    transport = (config.get("LAB_OVERFLOW_TRANSPORT", "") or "tcp").strip()
    if transport not in ("tcp", "zenoh"):
        raise DemoError(f'LAB_OVERFLOW_TRANSPORT must be "tcp" or "zenoh", not {transport!r}')
    if transport == "zenoh":
        # the overflow is a name behind Zenoh routers (node/setup_lab.sh), not an address
        zenoh_tls_port = config.get("ZENOH_ROUTER_PORT", "31448") or "31448"
        zenoh = [
            "OVERFLOW_TRANSPORT=zenoh",
            "OVERFLOW_ADDRESS=zenoh://xavier/overflow-lab",
            "ZENOH_CONNECT=tcp/zenoh-router.lerobot.svc.cluster.local:7447",
            f"ZENOH_TLS_PORT={zenoh_tls_port}",
            "ZENOH_PRIVATE_PORT=31447",
            f"AZURE_SSH={admin}@{azure['robots']['public']}",
            f"AZURE_ROBOTS_PUBLIC_IP={azure['robots']['public']}",
            f"AZURE_ROBOTS_PRIVATE_IP={azure['robots']['private']}",
        ]
    else:
        zenoh = ["OVERFLOW_TRANSPORT=tcp", f"OVERFLOW_ADDRESS={overflow['public']}:{port}"]
    return "\n".join(
        [
            f"# written by demo.py --edge lab setup on {time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())}",
            "EDGE=lab",
            f"DEMO_ADMIN={admin}",
            f"ROBOTS_NODE={lab_setting(config, 'LAB_ROBOTS_NODE')}",
            f"OFFLOAD_NODE={lab_setting(config, 'LAB_OFFLOAD_NODE')}",
            f"ROBOTS_PUBLIC_IP={lab_setting(config, 'LAB_VIEW_ADDRESS')}",
            f"OVERFLOW_PUBLIC_IP={overflow['public']}",
            f"OVERFLOW_PRIVATE_IP={overflow['private']}",
            f"OVERFLOW_PORT={port}",
            *zenoh,
            f"OVERFLOW_SSH={admin}@{overflow['public']}",
            "OVERFLOW_CONTAINER=lerobot-overflow-lab",
            "OVERFLOW_IMAGE=lerobot-so101:demo-compat",
            f"OVERFLOW_CHECKPOINT_DIR=/home/{admin}/xavier-demo/checkpoint",
            f"ROBOTS={config.get('ROBOTS', '3')}",
            f"MAX_SESSIONS={config.get('MAX_SESSIONS', '2')}",
            "VIEW_NODE_PORT=30211",
            f"CHECKPOINT_DIR={lab_setting(config, 'LAB_CHECKPOINT_DIR')}",
            f"ASSETS_DIR={lab_setting(config, 'LAB_ASSETS_DIR')}",
            f"WORKLOAD_IMAGE={config.get('LAB_WORKLOAD_IMAGE', '') or 'lerobot-so101:groot'}",
            "",
        ]
    ).encode()


def node_script_result(code: int, what: str) -> None:
    if code != 0:
        raise DemoError(f"{what} failed (exit {code}); the output above says why")


REMOTE_CLASS = "lerobot.policies.smolvla.modeling_smolvla/SmolVLAPolicy"
POLICY_CONFIG_OVERRIDES = '{"vlm_model_name": "/policy/base"}'
PREPROCESSOR_OVERRIDES = '{"tokenizer_processor": {"tokenizer_name": "/policy/base"}}'
LAUNCHER = "gpu-offload/examples/so101-real-hardware/scripts/run_overflow_server.sh"  # under a repository root
# the Azure edge's overflow on a lab machine (OVERFLOW="lab-machine"), reached only through Zenoh
LAB_MACHINE_OVERFLOW = "xavier/overflow-lab-machine"
LAB_MACHINE_CONTAINER = "lerobot-overflow-azure-edge"
HUB_CONNECT = "tcp/zenoh-router.xavier-zenoh.svc.cluster.local:7447"


def refresh_robot_repository(config: dict[str, str], args: argparse.Namespace) -> None:
    """The Zenoh hub script and chart run from the robot VM's copy; send the repository (a few MB)."""
    info("refreshing the repository on the Azure robot VM (the Zenoh hub runs from it)")
    cmd_copy(config, argparse.Namespace(node="robots", nodes=args.nodes, full=False, quiet=True))


def overflow_location(config: dict[str, str], edge: str) -> str:
    """OVERFLOW for the Azure edge: "vm" (the Azure overflow VM) or "lab-machine".

    The lab edge's overflow is always the Azure VM, so there OVERFLOW does not apply:
    one config.env serves both edges, switched with --edge.
    """
    where = (config.get("OVERFLOW", "") or "vm").strip()
    if where not in ("vm", "lab-machine"):
        raise DemoError(f'OVERFLOW must be "vm" or "lab-machine", not {where!r}')
    return "vm" if edge == "lab" else where


def run_on_lab_machine(config: dict[str, str], command: str, stdin: bytes | None = None) -> int:
    """A shell command on the Azure edge's lab overflow machine: OVERFLOW_MACHINE, or here."""
    host = config.get("OVERFLOW_MACHINE", "").strip()
    if not host:
        return subprocess.run(["bash", "-c", command], input=stdin, check=False).returncode
    return subprocess.run([tool("ssh"), "-o", "BatchMode=yes", host, command], input=stdin, check=False).returncode


def start_lab_machine_overflow(config: dict[str, str], args: argparse.Namespace) -> None:
    """Serve the Azure edge's overflow from a lab machine the Azure VMs cannot reach.

    The lab machine connects out to the Zenoh hub in the Azure k3s cluster over mutual
    TLS, with an identity from that cluster's CA; the robots there reach it by name.
    """
    robots = node_addresses(config, args.nodes)["robots"]
    port = config.get("ZENOH_ROUTER_PORT", "31448") or "31448"
    repo = config.get("LAB_REPO_DIR", "~/physical-ai-toolchain").strip().rstrip("/")
    tls_dir = f"~/xavier-demo/{LAB_MACHINE_CONTAINER}-tls"
    where = config.get("OVERFLOW_MACHINE", "").strip() or "this machine"
    overflow_env = "\n".join(
        [
            f"# written by demo.py setup (OVERFLOW=lab-machine) on {time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())}",
            "OVERFLOW_TRANSPORT=zenoh",
            f"OVERFLOW_ADDRESS=zenoh://{LAB_MACHINE_OVERFLOW}",
            f"ZENOH_CONNECT={HUB_CONNECT}",
            "OVERFLOW_SSH=none",
            f"OVERFLOW_CONTAINER={LAB_MACHINE_CONTAINER}",
            "",
        ]
    ).encode()
    node_script_result(
        run_node_script(config, args, "cat > ~/xavier-demo/overflow.env", stdin=overflow_env), "writing overflow.env"
    )
    node_script_result(run_node_script(config, args, "zenoh_hub.sh", "install"), "zenoh_hub.sh install")

    info(f"identity for the overflow on {where}, from the Azure cluster's CA")
    hub = f"~/physical-ai-toolchain/{NODE_SCRIPTS}/zenoh_hub.sh"
    issue = subprocess.run(
        [*ssh_base(config), f"{config['ADMIN_USERNAME']}@{robots['public']}", f"{hub} issue overflow-lab-machine"],
        stdout=subprocess.PIPE,
        check=False,
    )
    node_script_result(issue.returncode, "issuing the overflow identity")
    extract = f"rm -rf {tls_dir} && mkdir -p {tls_dir} && tar -xf - -C {tls_dir}"
    code = run_on_lab_machine(config, extract, stdin=issue.stdout)
    node_script_result(code, "copying the overflow identity")

    image = config.get("LAB_WORKLOAD_IMAGE", "") or "lerobot-so101:groot"
    hub_tls = f"tls/{robots['public']}:{port}"
    info(f"overflow server {LAB_MACHINE_CONTAINER} on {where} as zenoh://{LAB_MACHINE_OVERFLOW}, out to {hub_tls}")
    launch = " ".join(
        [
            f"{repo}/{LAUNCHER}",
            *map(
                shlex.quote,
                [
                    "--name", LAB_MACHINE_CONTAINER,
                    "--image", image,
                    "--policy", lab_setting(config, "LAB_CHECKPOINT_DIR"),
                    "--remote-class", REMOTE_CLASS,
                    "--zenoh-name", LAB_MACHINE_OVERFLOW,
                    "--zenoh-connect", hub_tls,
                    "--max-batch", "4",
                    "--policy-config-overrides", POLICY_CONFIG_OVERRIDES,
                    "--preprocessor-overrides", PREPROCESSOR_OVERRIDES,
                ],
            ),
            "--zenoh-tls-dir", tls_dir,  # ~ expands on the lab machine
            # the same identity, from the cluster CA the robots' certificates come from, signs
            # the key each Zenoh connection agrees on
            "--tls-dir", tls_dir,
            "--no-tcp",
        ]
    )  # fmt: skip
    node_script_result(run_on_lab_machine(config, launch), "starting the overflow server")

    info(f"asking for zenoh://{LAB_MACHINE_OVERFLOW} from a pod in the Azure cluster")
    node_script_result(
        run_node_script(config, args, "zenoh_hub.sh", "probe", LAB_MACHINE_OVERFLOW),
        f"zenoh://{LAB_MACHINE_OVERFLOW} did not answer through the hub",
    )
    info(f"the Azure edge's overflow is zenoh://{LAB_MACHINE_OVERFLOW} on {where}")


def cmd_setup(config: dict[str, str], args: argparse.Namespace) -> None:
    extra = [arg for arg in args.script_args if arg != "--"]
    if args.edge == "lab":
        if (config.get("LAB_OVERFLOW_TRANSPORT", "") or "tcp").strip() == "zenoh":
            refresh_robot_repository(config, args)
        info("writing ~/xavier-demo/nodes.env on the lab control plane")
        env = lab_nodes_env(config, args)
        write = "mkdir -p ~/xavier-demo && cat > ~/xavier-demo/nodes.env"
        node_script_result(run_node_script(config, args, write, stdin=env), "writing nodes.env")
        node_script_result(run_node_script(config, args, "setup_lab.sh"), "setup_lab.sh")
        return
    lab_overflow = overflow_location(config, args.edge) == "lab-machine"
    if lab_overflow:
        refresh_robot_repository(config, args)
        if "--skip-overflow" not in extra:
            extra.append("--skip-overflow")  # the overflow VM is not this cluster's overflow now
    else:
        node_script_result(run_node_script(config, args, "rm -f ~/xavier-demo/overflow.env", stdin=b""), "overflow.env")
    info("setup_demo.sh on the robot VM: about 15 minutes when new; safe to re-run if the connection drops")
    node_script_result(run_node_script(config, args, "setup_demo.sh", *extra), "setup_demo.sh")
    if lab_overflow:
        start_lab_machine_overflow(config, args)


def cmd_run(config: dict[str, str], args: argparse.Namespace) -> None:
    script = "run_demo_per_robot.sh" if args.per_robot else "run_demo.sh"
    extra = [arg for arg in args.script_args if arg != "--"]
    node_script_result(run_node_script(config, args, script, *extra), script)


def cmd_status(config: dict[str, str], args: argparse.Namespace) -> None:
    script = "demo_status_per_robot.sh" if args.per_robot else "demo_status.sh"
    node_script_result(run_node_script(config, args, script), script)


def cmd_stop(config: dict[str, str], args: argparse.Namespace) -> None:
    for script in ("run_demo.sh", "run_demo_per_robot.sh"):
        node_script_result(run_node_script(config, args, script, "--stop"), f"{script} --stop")
    if args.overflow and overflow_location(config, args.edge) == "lab-machine":
        launcher = f"{config.get('LAB_REPO_DIR', '~/physical-ai-toolchain').strip().rstrip('/')}/{LAUNCHER}"
        node_script_result(run_on_lab_machine(config, f"{launcher} --stop --name {LAB_MACHINE_CONTAINER}"), "stop")
        info(f"overflow server {LAB_MACHINE_CONTAINER} stopped")
    elif args.overflow:
        # each edge has its own server on the overflow VM; stop only this one
        name = "lerobot-overflow-lab" if args.edge == "lab" else "lerobot-overflow-server"
        address = node_addresses(config, args.nodes)["overflow"]["public"]
        launcher = "~/physical-ai-toolchain/gpu-offload/examples/so101-real-hardware/scripts/run_overflow_server.sh"
        run([*ssh_base(config), f"{config['ADMIN_USERNAME']}@{address}", f"{launcher} --stop --name {name}"])
        info(f"overflow server {name} stopped")


# ---------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", help="settings file (default: config.env next to demo.py)")
    parser.add_argument(
        "--edge",
        choices=EDGES,
        help="robot and offload nodes: the Azure VMs or the lab cluster (default: EDGE in config.env)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    deploy = sub.add_parser("deploy", help="create the deployment with Terraform")
    deploy.add_argument("--init", action="store_true", help="re-run terraform init")
    deploy.add_argument("-y", "--yes", action="store_true", help="skip Terraform's confirmation")
    deploy.set_defaults(func=cmd_deploy, destroy=False)

    destroy = sub.add_parser("destroy", help="delete the resource group and everything in it")
    destroy.add_argument("--init", action="store_true", help="re-run terraform init")
    destroy.add_argument("-y", "--yes", action="store_true", help="skip Terraform's confirmation")
    destroy.set_defaults(func=cmd_deploy, destroy=True)

    jit = sub.add_parser("jit", help="request just-in-time SSH for your address")
    jit.set_defaults(func=cmd_jit)

    copy = sub.add_parser("copy", help="copy the repository, checkpoint, and node addresses to the VMs")
    copy.add_argument("--node", choices=ROLES, help="copy to one VM only")
    copy.add_argument("--full", action="store_true", help="copy the checkpoint even where the VM already has it")
    copy.add_argument("--nodes", help="node addresses file from `demo.py nodes` (default: nodes.json here if present)")
    copy.set_defaults(func=cmd_copy)

    nodes = sub.add_parser(
        "nodes", help="write the VMs' addresses to nodes.json, for running copy/ssh on another machine"
    )
    nodes.add_argument("-o", "--output", help="file to write (default: nodes.json next to demo.py)")
    nodes.set_defaults(func=cmd_nodes)

    shell = sub.add_parser("ssh", help="open a shell (or run a command) on a VM")
    shell.add_argument("node", nargs="?", default="robots", choices=ROLES)
    shell.add_argument("--nodes", help="node addresses file from `demo.py nodes`")
    shell.add_argument("command", nargs=argparse.REMAINDER, help="command to run instead of a shell")
    shell.set_defaults(func=cmd_ssh)

    setup = sub.add_parser("setup", help="prepare the cluster and start the overflow server")
    setup.add_argument("--nodes", help="node addresses file from `demo.py nodes`")
    setup.add_argument(
        "script_args",
        nargs=argparse.REMAINDER,
        help="Azure: arguments for setup_demo.sh after --, e.g. -- --rebuild-fleet --skip-overflow",
    )
    setup.set_defaults(func=cmd_setup)

    launch = sub.add_parser(
        "run", help="launch the fleet; arguments after -- go to the node script, e.g. -- --robots 4"
    )
    launch.add_argument("--per-robot", action="store_true", help="one pod and one unbatched server per robot")
    launch.add_argument("--nodes", help="node addresses file from `demo.py nodes`")
    launch.add_argument("script_args", nargs=argparse.REMAINDER, help="passed to run_demo.sh / run_demo_per_robot.sh")
    launch.set_defaults(func=cmd_run)

    status = sub.add_parser("status", help="where every robot's session landed")
    status.add_argument("--per-robot", action="store_true", help="the one-pod-per-robot layout")
    status.add_argument("--nodes", help="node addresses file from `demo.py nodes`")
    status.set_defaults(func=cmd_status)

    stop = sub.add_parser("stop", help="stop the fleet, either layout")
    stop.add_argument("--overflow", action="store_true", help="also stop this edge's server on the overflow VM")
    stop.add_argument("--nodes", help="node addresses file from `demo.py nodes`")
    stop.set_defaults(func=cmd_stop)

    for name, text in (
        ("restart", "start a fresh run in the fleet pods already running: seconds instead of a reinstall"),
        ("standby", "end the current run; the pods release their sessions and wait for restart"),
    ):
        control = sub.add_parser(name, help=text)
        control.add_argument("--ports", type=int, default=8, help="view ports to reach from 30211 (default: 8)")
        control.add_argument("--url", action="append", help="a fleet pod's view base URL instead; repeatable")
        control.add_argument("--nodes", help="node addresses file from `demo.py nodes`")
        control.set_defaults(func=cmd_control)
        if name == "restart":
            control.add_argument("--no-wait", action="store_true", help="return once the pods have the request")
            control.add_argument("--timeout", type=int, default=300, help="seconds to wait for the sessions")
        else:
            control.set_defaults(no_wait=True, timeout=0)  # standby does not wait

    view = sub.add_parser("view", help="one local browser tab showing every robot's camera")
    view.add_argument("--port", type=int, default=8300, help="local port for the page (default: 8300)")
    view.add_argument("--ports", type=int, default=8, help="view ports to watch from 30211 (default: 8)")
    view.add_argument(
        "--url", action="append", help="view base URL to watch instead, e.g. http://1.2.3.4:30211; repeatable"
    )
    view.add_argument("--nodes", help="node addresses file from `demo.py nodes`")
    view.add_argument("--no-browser", action="store_true", help="print the address instead of opening a browser")
    view.set_defaults(func=cmd_view)

    args = parser.parse_args()
    try:
        config_path = Path(args.config) if args.config else EXAMPLE_DIR / "config.env"
        if not args.config and not config_path.is_file() and (EXAMPLE_DIR / "azure" / "config.env").is_file():
            config_path = EXAMPLE_DIR / "azure" / "config.env"  # where it lived before demo.py moved up
            info(f"using {config_path}; move it next to demo.py")
        # explicit view URLs need no deployment settings
        standalone = args.command == "view" and args.url and not config_path.is_file()
        config = {} if standalone else load_config(config_path)
        args.edge = args.edge or config.get("EDGE", "azure").strip() or "azure"
        if args.edge not in EDGES:
            raise DemoError(f"EDGE must be one of {', '.join(EDGES)}, not {args.edge!r}")
        if args.command in ("setup", "run", "status", "stop", "restart", "standby") or (
            args.command in ("view",) and not args.url
        ):
            announce_topology(config, args)
        if args.edge == "lab" and args.command == "copy":
            raise DemoError("copy is for the Azure VMs; the lab nodes use their own checkout and checkpoint (DEMO.md)")
        args.func(config, args)
    except DemoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
