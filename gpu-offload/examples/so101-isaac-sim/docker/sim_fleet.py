"""Simulated SO-101 fleet: N Isaac Lab environments, each a policy session on a remote offload server.

Every environment is one robot. For each, the client loads the checkpoint by
path on the server, wraps it in the server-side raw observation engine, and
then, every control step, ships the joint state and the two uint8 camera
frames and receives a joint-position action. Nothing here imports LeRobot:
the client-facing classes come from ``remoter.adapters.lerobot_stubs`` and
``remote.yaml`` maps them to the server implementations.

The simulator steps at a fixed control rate and never waits for a policy: each
arm keeps one call in flight and applies the newest action it has, reusing the
last one when its policy is late, the way a real 30 Hz controller behaves.
``--lockstep`` restores the alternative where every step waits for every arm,
which ties the scene's rate to the slowest call.

Sessions that the server cannot take (session cap or pressure) are redirected
by the runtime to a sibling or overflow server, so with ``--color-by-server``
each arm is painted by the server that holds its session, which makes the
cascade visible in the livestream.

Joint scaling between the USD articulation (radians) and LeRobot's follower
units (-100..100 per joint, 0..100 for the gripper) follows NVIDIA's
Sim-to-Real SO-101 workshop (``sim_to_real_so101.utils.lerobot_interface``).
"""

# cspell:ignore figcaption imencode rmtloc mjpg

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import math
import statistics
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from isaaclab.app import AppLauncher

parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
parser.add_argument(
    "--task",
    default="Lerobot-So101-Teleop-Vials-To-Rack-Eval",
    help="Isaac Lab task id; the -Eval variant ends an episode when the vial is placed, the plain variant never does",
)
parser.add_argument(
    "--scene",
    choices=("workshop", "leisaac"),
    default="workshop",
    help="which simulator package provides the task: NVIDIA's Sim-to-Real workshop (vials to rack) or "
    "LightwheelAI's leisaac (LeIsaac-SO101-LiftCube-v0 and friends); decides how observations are read",
)
parser.add_argument("--num_envs", type=int, default=2, help="simulated robots, one policy session each")
parser.add_argument(
    "--duration",
    type=float,
    default=60.0,
    help="wall-clock seconds to run after all sessions are up; 0: until told to stop",
)
parser.add_argument(
    "--standby",
    action="store_true",
    help="when a run ends, release the sessions and idle with the scene loaded instead of exiting; "
    "POST /control/restart on the view port starts a fresh run in seconds, POST /control/standby ends the current one",
)
parser.add_argument(
    "--restart_stagger_s",
    type=float,
    default=0.0,
    help="on a restart, wait this many seconds per arm number before reconnecting, so arms in separate pods take "
    "servers in number order as on a fresh start (the highest numbers land on the overflow)",
)
parser.add_argument("--policy_path", default="/policy", help="checkpoint directory as seen by the server")
parser.add_argument("--policy_device", default="cuda", help="device the server loads the checkpoint on")
parser.add_argument("--robot_type", default="so101_follower")
parser.add_argument("--task_text", default="Pick up the vial and place it in the rack")
parser.add_argument(
    "--camera_map",
    default="external_D455=top,ego=wrist",
    help="sim camera=policy camera pairs; policy names become observation.images.<name>",
)
parser.add_argument(
    "--state_units",
    choices=("follower", "degrees"),
    default="follower",
    help="joint units the checkpoint was trained on: LeRobot follower units (arm -100..100, gripper 0..100) "
    "or degrees for the arm with a 0..100 gripper percentage, as the GR00T SO-101 sim checkpoints use",
)
parser.add_argument(
    "--episode_s",
    type=float,
    default=30.0,
    help="episode time limit in simulated seconds; an episode also ends when the vial is placed on the rack",
)
parser.add_argument(
    "--init_joint_deg",
    default="",
    help="override the arm's initial joint angles as USD joint=degrees pairs, e.g. Rotation=0; a checkpoint trained "
    "from a different rest pose starts its episodes there",
)
parser.add_argument("--color_by_server", action="store_true", help="paint each arm by the server holding its session")
parser.add_argument(
    "--overflow_servers",
    default="",
    help="comma-separated host:port of the overflow servers: arms they serve are shown as overflow (teal) and every "
    "other arm as edge (orange), the same in every pod, instead of colors by the order servers were first seen; "
    "shell-style patterns match servers started on demand, e.g. zenoh://xavier/xo-*",
)
parser.add_argument(
    "--robot_number_offset",
    type=int,
    default=0,
    help="added to each arm's number in the view and status, so pods that run one arm each can be told apart",
)
parser.add_argument(
    "--web_port",
    type=int,
    default=0,
    help="serve a browser view of every arm's external camera with its server and latency on this TCP port (0 = off)",
)
parser.add_argument("--report", default="", help="write a JSON report here")
parser.add_argument("--log_every", type=float, default=10.0, help="seconds between fleet status lines")
parser.add_argument(
    "--policy_hz",
    type=float,
    default=30.0,
    help="rate at which the policy is asked for an action, in simulated time: the frame rate its training data was "
    "recorded at (LeRobot SO-101 datasets: 30). Actions are held for the simulator steps in between; 0 asks every step",
)
parser.add_argument(
    "--control_hz",
    type=float,
    default=30.0,
    help="simulator control rate in wall-clock steps per second, as a real arm's loop; 0 runs unpaced",
)
parser.add_argument(
    "--lockstep",
    action="store_true",
    help="wait for every arm's policy call before each simulator step instead of reusing late arms' last action",
)
AppLauncher.add_app_launcher_args(parser)
args = parser.parse_args()
args.enable_cameras = True
started_at = time.perf_counter()
app = AppLauncher(args).app

import gymnasium as gym  # noqa: E402
import torch  # noqa: E402

if args.scene == "leisaac":
    import leisaac  # noqa: F401  registers the LeIsaac environments
else:
    import sim_to_real_so101.tasks  # noqa: F401  registers the workshop environments
from isaaclab_tasks.utils import parse_env_cfg  # noqa: E402
from remoter import autoremote  # noqa: E402
from remoter import remoter as runtime  # noqa: E402

if runtime.remoter is None:
    autoremote.start(False)  # REMOTER_CONFIG names the server, TLS identity, and stubs

from remoter.adapters import lerobot_stubs as stubs  # noqa: E402  decorated by the runtime at start

# ---------------------------------------------------------------- joint scaling (workshop tables)
# USD joint order matches LeRobot's: shoulder_pan, shoulder_lift, elbow_flex, wrist_flex, wrist_roll, gripper
JOINT_MIN_DEG = torch.tensor([-110.0, -100.0, -100.0, -95.0, -160.0, -10.0])
JOINT_MAX_DEG = torch.tensor([110.0, 100.0, 90.0, 95.0, 160.0, 100.0])
ACTION_KEYS = [
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
]
ROLE_COLORS = {
    "edge": ("orange", (0.876, 0.317, 0.132)),
    "overflow": ("teal", (0.0, 0.8, 0.502)),
}
SERVER_COLORS = [  # painted in the order servers are first seen
    ("orange", (0.876, 0.317, 0.132)),
    ("teal", (0.0, 0.8, 0.502)),
    ("white", (0.95, 0.95, 0.95)),
    ("black", (0.08, 0.08, 0.08)),
]


class ServerPalette:
    """A server's name and color: by role with --overflow_servers patterns, else in first-seen order.

    Servers seen later (an arm the orchestrator moved) get theirs on first sight.
    """

    def __init__(self, overflow_patterns: list[str]) -> None:
        self.overflow = overflow_patterns
        self.colors: dict[str, tuple[str, tuple[float, float, float]]] = {}

    def role(self, server: str) -> str:
        return "overflow" if any(fnmatch.fnmatchcase(server, pattern) for pattern in self.overflow) else "edge"

    def get(self, server: str, default: Any = None) -> tuple[str, tuple[float, float, float]]:
        if server not in self.colors:
            if self.overflow:
                self.colors[server] = (self.role(server), ROLE_COLORS[self.role(server)][1])
            else:
                self.colors[server] = SERVER_COLORS[len(self.colors) % len(SERVER_COLORS)]
        return self.colors[server]


def radians_to_lerobot(joint_pos: torch.Tensor) -> torch.Tensor:
    """Sim joint positions (radians) to the checkpoint's state units.

    ``follower``: LeRobot follower units, arm joints -100..100 across the
    workshop's joint ranges and gripper 0..100. ``degrees``: arm joints in
    degrees as the simulator reports them and gripper 0..100, the convention
    of the GR00T SO-101 checkpoints trained on simulated data.
    """
    degrees = joint_pos.cpu() * 180.0 / torch.pi
    normalized = (degrees - JOINT_MIN_DEG) / (JOINT_MAX_DEG - JOINT_MIN_DEG)
    units = degrees.clone() if args.state_units == "degrees" else normalized * 200.0 - 100.0
    units[..., -1] = normalized[..., -1] * 100.0
    return units.float()


def lerobot_to_radians(units: torch.Tensor) -> torch.Tensor:
    """Checkpoint action units (see ``radians_to_lerobot``) to sim joint targets (radians)."""
    units = units.cpu().float()
    normalized = (units + 100.0) / 200.0
    normalized[..., -1] = units[..., -1] / 100.0
    degrees = JOINT_MIN_DEG + normalized * (JOINT_MAX_DEG - JOINT_MIN_DEG)
    if args.state_units == "degrees":
        degrees[..., :-1] = units[..., :-1]
    return degrees * torch.pi / 180.0


def scene_joint_pos(obs: dict[str, Any]) -> torch.Tensor:
    """Joint positions in radians, (num_envs, 6), from either scene's observation dict."""
    policy = obs["policy"]
    return policy["joint_pos"] if args.scene == "leisaac" else policy["joint_pos_obs"]


def scene_images(obs: dict[str, Any]) -> dict[str, torch.Tensor]:
    """Camera name to uint8 (num_envs, H, W, 3) frames. leisaac keeps cameras in the policy group,
    the workshop in a ``visual`` group under ``rgb_<name>``."""
    if args.scene == "leisaac":
        policy = obs["policy"]
        return {name: value for name, value in policy.items() if isinstance(value, torch.Tensor) and value.ndim == 4}
    return {name.removeprefix("rgb_"): value for name, value in obs["visual"].items() if name.startswith("rgb_")}


def parse_camera_map(spec: str) -> dict[str, str]:
    pairs = [item.split("=", 1) for item in spec.split(",") if item.strip()]
    if not pairs or any(len(pair) != 2 for pair in pairs):
        raise SystemExit("--camera_map must look like sim_name=policy_name,...")
    return {sim.strip(): policy.strip() for sim, policy in pairs}


def paint_robot(env_index: int, color: tuple[float, float, float]) -> bool:
    """Set the arm's 3D-printed material color for one environment; False if the prim was not found."""
    try:
        import isaaclab.sim as sim_utils
        from pxr import Gf, Sdf

        prims = sim_utils.find_matching_prims(f"/World/envs/env_{env_index}/Robot/Looks/material_a_3d_printed/Shader")
        if not prims:
            return False
        with Sdf.ChangeBlock():
            for prim in prims:
                prim.GetAttribute("inputs:diffuse_color_constant").Set(Gf.Vec3f(*color))
        return True
    except Exception as error:
        print(f"[fleet] could not paint robot {env_index}: {error}", flush=True)
        return False


class FleetControl:
    """Requests from the view's control endpoint, read by the main loop, and the fleet's state."""

    def __init__(self) -> None:
        self.state = "starting"  # starting, connecting, running, releasing, standby
        self.run = 0  # runs started; the first is 1
        self.restart = threading.Event()
        self.standby = threading.Event()


class FleetView:
    """Browser view over plain TCP: one MJPEG stream per arm, framed in its server's color.

    WebRTC livestreaming needs UDP into the simulator host, which corporate
    networks often block; this page needs only the one TCP port and shows what
    the offload is doing, which the 3D scene alone does not: which server holds
    each arm's session and how long each call takes.
    """

    def __init__(self, port: int, robots: list[Robot], robot_count: int, camera: str, control: FleetControl) -> None:
        import cv2

        self._cv2 = cv2
        self._robots = robots  # replaced in place on every run
        self._control = control
        self._camera = camera
        self._frames: dict[int, bytes] = {}
        self._lock = threading.Lock()
        self._colors: dict[str, tuple[str, tuple[float, float, float]]] = {}
        view = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                # /control/restart starts a fresh run (from standby, or ending the current one);
                # /control/standby ends the current run and releases its sessions
                if self.path == "/control/restart":
                    control.restart.set()
                elif self.path == "/control/standby":
                    control.standby.set()
                else:
                    self.send_error(404)
                    return
                body = json.dumps({"state": control.state, "run": control.run, "requested": self.path}).encode()
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path == "/":
                    body = view.page(robot_count).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/status.json":
                    body = json.dumps(view.status()).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/robot/") and self.path.endswith(".mjpg"):
                    index = int(self.path[len("/robot/") : -len(".mjpg")])
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.end_headers()
                    last = None
                    try:
                        while True:
                            frame = view.frame(index)
                            if frame is not None and frame is not last:
                                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n")
                                self.wfile.write(f"Content-Length: {len(frame)}\r\n\r\n".encode())
                                self.wfile.write(frame + b"\r\n")
                                self.wfile.flush()
                                last = frame
                            time.sleep(0.05)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                else:
                    self.send_error(404)

        self._server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        threading.Thread(target=self._server.serve_forever, name="fleet-view", daemon=True).start()

    def set_colors(self, palette: ServerPalette) -> None:
        self._colors = palette

    def update(self, images_by_camera: dict[str, torch.Tensor]) -> None:
        """Encode the latest external camera frame of every arm with its server and latency drawn in."""
        cv2 = self._cv2
        images = images_by_camera[self._camera]
        for robot in self._robots:
            rgb = images[robot.index].cpu().numpy()
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR).copy()
            name, color = self._colors.get(robot.server, ("", (1.0, 1.0, 1.0)))
            bgr_color = tuple(int(c * 255) for c in reversed(color))
            cv2.rectangle(bgr, (0, 0), (bgr.shape[1] - 1, bgr.shape[0] - 1), bgr_color, 12)
            latest = robot.latency_ms[-1] if robot.latency_ms else 0.0
            state = robot.dead or f"{latest:.0f} ms"
            if self._control.state != "running":
                state = self._control.state
            # two lines, measured: a public server address does not fit one line of a 640-pixel frame
            lines = [
                "  ".join(part for part in (f"robot {robot.number}", name, robot.server) if part),
                f"{state}  success {robot.successes}/{robot.episodes}",
            ]
            font, scale = cv2.FONT_HERSHEY_SIMPLEX, 0.6
            width = max(cv2.getTextSize(line, font, scale, 1)[0][0] for line in lines)
            room = bgr.shape[1] - 2 * 18
            if width > room:  # still too wide on a small frame: shrink to fit
                scale, width = scale * room / width, room
            cv2.rectangle(bgr, (12, 12), (24 + width, 20 + int(52 * scale / 0.6)), (0, 0, 0), -1)
            for row, line in enumerate(lines):
                y = 36 + int(row * 26 * scale / 0.6)
                cv2.putText(bgr, line, (18, y), font, scale, (255, 255, 255), 1, cv2.LINE_AA)
            ok, encoded = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            if ok:
                with self._lock:
                    self._frames[robot.index] = encoded.tobytes()

    def frame(self, index: int) -> bytes | None:
        with self._lock:
            return self._frames.get(index)

    def status(self) -> dict[str, Any]:
        return {
            "state": self._control.state,
            "run": self._control.run,
            "robots": [robot.summary() for robot in list(self._robots)],
        }

    def page(self, robot_count: int) -> str:
        tile = (
            '<figure><img src="/robot/{i}.mjpg" alt="robot {i}"><figcaption id="cap{i}">robot {i}</figcaption></figure>'
        )
        tiles = "".join(tile.format(i=i) for i in range(robot_count))
        return f"""<!doctype html><html><head><meta charset="utf-8"><title>SO-101 simulated fleet</title>
<style>body{{background:#111;color:#eee;font-family:sans-serif;margin:1rem}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(480px,1fr));gap:1rem}}
figure{{margin:0}} img{{width:100%;display:block}}
figcaption{{padding:.3rem 0;font-size:.9rem;color:#bbb}}</style></head>
<body><h2>SO-101 simulated fleet: external camera per arm, framed by the server holding its session</h2>
<div class="grid">{tiles}</div>
<script>
setInterval(async () => {{
  const s = await (await fetch('/status.json')).json();
  for (const r of s.robots) {{
    const c = document.getElementById('cap' + r.robot);
    if (c) c.textContent = `robot ${{r.robot}} on ${{r.server}}: ${{r.calls}} calls, `
      + `mean ${{r.latency_mean_ms}} ms, p95 ${{r.latency_p95_ms}} ms`
      + (r.role ? ` [${{r.role}}]` : '') + (r.dead ? ` (${{r.dead}})` : '');
  }}
}}, 1000);
</script></body></html>"""


class Robot:
    """One simulated arm and its session on whichever server took the load."""

    def __init__(self, index: int, number: int) -> None:
        self.index = index  # position in this pod's environments, and its stream path
        self.number = number  # shown in the view: index plus --robot_number_offset
        self.policy: Any = None
        self.remote_engine: Any = None  # the server-side engine behind the client-side queue
        self.engine: Any = None
        self.role = ""  # edge or overflow when --overflow_servers is given, else the color name
        self.shown_server = ""  # the server the view and the arm's paint show
        self.latency_ms: list[float] = []
        self.calls = 0
        self.episodes = 0  # finished episodes: the task's success termination or the time limit
        self.successes = 0
        self.errors = 0
        self.dead: str | None = None
        self.load_s = 0.0
        self.future: Any = None  # the one policy call in flight, if any
        self.generation = 0  # bumps on reset so a pre-reset action is not applied afterwards
        self.action: torch.Tensor | None = None  # newest action in sim units
        self.action_age = 0  # simulator steps the current action has been reused
        self.fresh_steps = 0  # steps that applied a newly arrived action
        self.stale_steps = 0  # steps that reused the previous action
        self.ages: list[int] = []  # age of the action at each fresh arrival

    def connect(self, policy_path: str, device: str, task_text: str, robot_type: str) -> None:
        """Open this arm's session; a failure (a full or out-of-memory server) sidelines the arm, not the fleet."""
        started = time.perf_counter()
        try:
            self._connect(policy_path, device, task_text, robot_type)
        except Exception as error:
            self.dead = f"session failed: {error}".splitlines()[0][:200]
            print(f"[fleet] robot {self.index} has no session: {self.dead}", flush=True)
        self.load_s = time.perf_counter() - started

    def _connect(self, policy_path: str, device: str, task_text: str, robot_type: str) -> None:
        self.policy = stubs.load_pretrained_policy_from_path(policy_path, device)
        keys = list(stubs.action_feature_names(policy_path)) or ACTION_KEYS
        remote_engine = self.remote_engine = stubs.RawObservationEngineStub(
            policy=self.policy,
            dataset_features={"action": {"names": keys}},
            ordered_action_keys=keys,
            task=task_text,
            device=device,
            robot_type=robot_type,
        )
        # the queue pops a chunk's actions here; frames cross the wire once per chunk
        self.engine = stubs.QueuedActionEngine(remote_engine)

    @property
    def server(self) -> str:
        """Where this arm's session is now: the orchestrator may have moved it since it connected."""
        return str(getattr(self.policy, "rmtloc_rmt0bf", "unknown")).removeprefix("tcp://")

    def act(self, frame: dict[str, torch.Tensor]) -> torch.Tensor | None:
        if self.dead:
            return None
        chunks_before = getattr(self.engine, "chunks", None)
        started = time.perf_counter()
        try:
            action = self.engine.get_action(frame)
        except runtime.ServerLostError as error:
            self.dead = f"server lost: {error}".splitlines()[0]
            print(f"[fleet] robot {self.index} stopped: {self.dead}", flush=True)
            return None
        except Exception as error:
            self.errors += 1
            if self.errors <= 3:
                print(f"[fleet] robot {self.index} call failed: {error}".splitlines()[0], flush=True)
            return None
        if chunks_before is None or self.engine.chunks != chunks_before:
            # latency is the server round trip; a pop from the client-side queue is not one
            self.latency_ms.append((time.perf_counter() - started) * 1000.0)
        self.calls += 1
        return action

    def release(self) -> None:
        """Give the session back. The server frees it once both remote objects are deallocated
        (the runtime does not do that when a proxy is merely dropped)."""
        if self.future is not None:
            with contextlib.suppress(Exception):  # the call in flight finishes or fails; either way it is over
                self.future.result(timeout=30)
            self.future = None
        if self.engine is not None and not self.dead:
            with contextlib.suppress(Exception):
                self.engine.stop()
        for remote in (self.remote_engine, self.policy):
            if remote is not None:
                with contextlib.suppress(Exception):  # a lost server has nothing left to free
                    runtime.remoter.deallocateClass(remote)
        self.engine = self.remote_engine = self.policy = None

    def reset(self) -> None:
        self.generation += 1  # whatever is in flight was computed for the episode that just ended
        self.action = None
        if self.engine is not None and not self.dead:
            with contextlib.suppress(Exception):  # a reset failure surfaces on the next call
                self.engine.reset()

    def summary(self) -> dict[str, Any]:
        latency = sorted(self.latency_ms)
        applied = self.fresh_steps + self.stale_steps
        return {
            "robot": self.index,
            "number": self.number,
            "server": self.server,
            "role": self.role,
            "load_s": round(self.load_s, 2),
            "calls": self.calls,
            "chunk_calls": getattr(self.engine, "chunks", None),
            "errors": self.errors,
            "dead": self.dead,
            "latency_mean_ms": round(statistics.fmean(latency), 2) if latency else None,
            "latency_p95_ms": round(latency[int(0.95 * (len(latency) - 1))], 2) if latency else None,
            "fresh_steps": self.fresh_steps,
            "stale_steps": self.stale_steps,
            "stale_fraction": round(self.stale_steps / applied, 3) if applied else None,
            "action_age_mean_steps": round(statistics.fmean(self.ages), 2) if self.ages else None,
            "action_age_max_steps": max(self.ages) if self.ages else None,
            "episodes": self.episodes,
            "successes": self.successes,
            "success_rate": round(self.successes / self.episodes, 3) if self.episodes else None,
        }


def main() -> None:
    camera_map = parse_camera_map(args.camera_map)
    cfg = parse_env_cfg(args.task, device=args.device, num_envs=args.num_envs)
    cfg.episode_length_s = args.episode_s  # the workshop's 7.5 s teleop limit is shorter than most demonstrations
    if args.scene == "leisaac":
        cfg.use_teleop_device("so101leader")  # absolute joint targets in radians, as the tutorial recorded them
        cfg.recorders = None
    for pair in filter(None, args.init_joint_deg.split(",")):
        joint, _, degrees = pair.partition("=")
        joint_pos = cfg.scene.robot.init_state.joint_pos
        if joint not in joint_pos:
            raise SystemExit(f"--init_joint_deg: unknown joint {joint!r}; known: {sorted(joint_pos)}")
        joint_pos[joint] = float(degrees) * math.pi / 180.0
    env = gym.make(args.task, cfg=cfg)
    obs, _ = env.reset()
    print(f"[fleet] {args.num_envs} simulated robot(s) ready in {time.perf_counter() - started_at:.1f}s", flush=True)

    control = FleetControl()
    robots: list[Robot] = []
    view = None
    if args.web_port:
        external = next((sim for sim, policy in camera_map.items() if policy == "top"), next(iter(camera_map)))
        view = FleetView(args.web_port, robots, args.num_envs, external, control)
        print(f"[fleet] browser view on http://0.0.0.0:{args.web_port}/ (external camera {external})", flush=True)

    try:
        while True:
            control.run += 1
            control.restart.clear()
            control.standby.clear()
            if control.run > 1:
                obs, _ = env.reset()
            robots[:] = [Robot(index, index + args.robot_number_offset) for index in range(args.num_envs)]
            control.state = "connecting"
            palette = connect_fleet(robots, stagger_s=args.restart_stagger_s if control.run > 1 else 0.0)
            if view is not None:
                view.set_colors(palette)
            control.state = "running"
            obs = drive(env, obs, robots, view, control, palette)
            control.state = "releasing"
            release_fleet(robots)
            if not args.standby or not app.is_running():
                break
            control.state = "standby"
            if view is not None:
                view.update(scene_images(obs))  # the tiles say standby
            print("[fleet] standby: sessions released, scene loaded; POST /control/restart to run again", flush=True)
            while not control.restart.wait(1.0):
                if not app.is_running():
                    break
            if not app.is_running():
                break
            print(f"[fleet] restart: run {control.run + 1}", flush=True)
    finally:
        env.close()
        app.close()


def connect_fleet(robots: list[Robot], stagger_s: float = 0.0) -> ServerPalette:
    """Open every arm's session, report where each landed, and color the arms by server."""

    def connect(robot: Robot) -> None:
        if stagger_s:
            time.sleep(robot.number * stagger_s)
        robot.connect(args.policy_path, args.policy_device, args.task_text, args.robot_type)

    with ThreadPoolExecutor(max_workers=len(robots)) as pool:
        list(pool.map(connect, robots))
    by_server: dict[str, list[int]] = defaultdict(list)
    for robot in robots:
        if not robot.dead:
            by_server[robot.server].append(robot.index)
    for server, members in by_server.items():
        print(f"[fleet] server {server}: robots {members}", flush=True)
    # by role with patterns, so the colors mean the same in every pod of a fleet split across pods
    palette = ServerPalette([server.strip() for server in args.overflow_servers.split(",") if server.strip()])
    for server in sorted(by_server):
        palette.get(server)
    for robot in robots:
        if not robot.dead:
            show_server(robot, palette)
    return palette


def servers_now(robots: list[Robot]) -> dict[str, list[int]]:
    """Which arms each server holds at this moment."""
    by_server: dict[str, list[int]] = defaultdict(list)
    for robot in robots:
        if not robot.dead:
            by_server[robot.server].append(robot.index)
    return dict(by_server)


def show_server(robot: Robot, palette: ServerPalette) -> None:
    """Record where the arm's session is, and paint the arm for that server."""
    robot.shown_server = robot.server
    name, color = palette.get(robot.server)
    robot.role = name
    if args.color_by_server and paint_robot(robot.index, color):
        print(f"[fleet] robot {robot.index} painted {name} for {robot.server}", flush=True)


def release_fleet(robots: list[Robot]) -> None:
    """Free every session, then close the connections to the servers, so the next run's loads
    cascade from the first server again instead of reusing this run's connections."""
    for robot in robots:
        robot.release()
    runner = runtime.remoter
    if runner is None:
        return
    with runner.connlock:
        connections = [entry["conn"] for entry in runner.conns.values()]
    for connection in connections:
        with contextlib.suppress(Exception):
            connection.close()
    deadline = time.perf_counter() + 10.0
    while runner.conns and time.perf_counter() < deadline:  # dropped by each connection's receive thread
        time.sleep(0.1)


def drive(
    env: Any, obs: Any, robots: list[Robot], view: FleetView | None, control: FleetControl, palette: ServerPalette
) -> Any:
    """Step the simulator with the policy's actions until the run's time is up or a control request ends it."""
    camera_map = parse_camera_map(args.camera_map)
    steps = 0
    sim_device = env.unwrapped.device
    step_dt = float(getattr(env.unwrapped, "step_dt", 1.0 / 60.0))
    hold = max(1, round(1.0 / (args.policy_hz * step_dt))) if args.policy_hz > 0 else 1
    print(
        f"[fleet] policy asked every {hold} simulator step(s) of {step_dt * 1000:.1f} ms simulated time"
        f" ({1.0 / (hold * step_dt):.1f} Hz in simulated time)",
        flush=True,
    )
    deadline = time.perf_counter() + args.duration if args.duration > 0 else math.inf
    next_log = time.perf_counter() + args.log_every
    loop_started = time.perf_counter()
    actions = torch.zeros(args.num_envs, 6, device=sim_device)
    pool = ThreadPoolExecutor(max_workers=args.num_envs)
    period = 1.0 / args.control_hz if args.control_hz > 0 else 0.0
    next_step_at = time.perf_counter()

    def frame_for(robot: Robot, state_units: torch.Tensor, visual: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
        frame: dict[str, torch.Tensor] = {"observation.state": state_units[robot.index].contiguous()}
        if getattr(robot.engine, "pending", 0):
            return frame  # the next action comes from the client-side queue; no frame leaves the host
        for sim_name, policy_name in camera_map.items():
            frame[f"observation.images.{policy_name}"] = visual[sim_name][robot.index].cpu().contiguous()
        return frame

    def apply(robot: Robot, action: Any) -> None:
        robot.action = lerobot_to_radians(torch.as_tensor(action).reshape(-1)[:6]).to(sim_device)
        actions[robot.index] = robot.action

    try:
        while (
            time.perf_counter() < deadline
            and app.is_running()
            and not control.restart.is_set()
            and not control.standby.is_set()
        ):
            state_units = radians_to_lerobot(scene_joint_pos(obs))
            visual = scene_images(obs)
            if steps % hold == 0:  # between policy ticks every arm holds its action, as a real arm does between frames
                if args.lockstep:
                    results = list(pool.map(lambda r, s=state_units, v=visual: r.act(frame_for(r, s, v)), robots))
                    for robot, action in zip(robots, results, strict=True):
                        if action is not None:
                            apply(robot, action)
                            robot.fresh_steps += 1
                        else:
                            robot.stale_steps += 1
                else:
                    for robot in robots:
                        if robot.dead:
                            continue
                        if robot.future is not None and robot.future.done():
                            action, generation = robot.future.result()
                            robot.future = None
                            if action is not None and generation == robot.generation:
                                apply(robot, action)
                                robot.ages.append(robot.action_age)
                                robot.action_age = 0
                                robot.fresh_steps += 1
                            else:
                                robot.stale_steps += 1
                                robot.action_age += 1
                        else:
                            robot.stale_steps += 1
                            robot.action_age += 1
                        if robot.future is None:  # keep exactly one call in flight per arm
                            frame = frame_for(robot, state_units, visual)
                            generation = robot.generation
                            robot.future = pool.submit(lambda r=robot, f=frame, g=generation: (r.act(f), g))
            obs, _, terminated, truncated, _ = env.step(actions)
            steps += 1
            if view is not None and steps % 2 == 0:  # about 15 frames per second per arm at most
                view.update(scene_images(obs))
            done = (terminated | truncated).nonzero().flatten().tolist()
            for index in done:  # the env auto-resets; the session's action queue must follow
                robots[index].episodes += 1
                if bool(terminated[index]):  # the task's own terminations land here, time-outs are truncated
                    robots[index].successes += 1
                robots[index].reset()
                actions[index] = 0.0
            if period:
                next_step_at += period
                delay = next_step_at - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_step_at = time.perf_counter()  # the simulator itself is slower than the control rate
            for robot in robots:
                if not robot.dead and robot.server != robot.shown_server:
                    print(f"[fleet] robot {robot.index} moved: {robot.shown_server} -> {robot.server}", flush=True)
                    show_server(robot, palette)
            if time.perf_counter() >= next_log:
                next_log = time.perf_counter() + args.log_every
                elapsed = time.perf_counter() - loop_started
                live = [r for r in robots if not r.dead]
                recent = [r.latency_ms[-1] for r in live if r.latency_ms]
                stale = sum(r.stale_steps for r in live)
                applied = stale + sum(r.fresh_steps for r in live)
                print(
                    f"[fleet] t={elapsed:6.1f}s steps={steps} ({steps / elapsed:.1f}/s) robots live={len(live)}"
                    f" last latency mean={statistics.fmean(recent) if recent else 0:.1f} ms"
                    f" stale steps={100 * stale / applied if applied else 0:.0f}%"
                    f" task success={sum(r.successes for r in robots)}/{sum(r.episodes for r in robots)} episodes",
                    flush=True,
                )
    finally:
        pool.shutdown(wait=False)
        elapsed = time.perf_counter() - loop_started
        report = {
            "task": args.task,
            "num_envs": args.num_envs,
            "mode": "lockstep" if args.lockstep else "decoupled",
            "control_hz": args.control_hz,
            "policy_hz": args.policy_hz,
            "policy_period_steps": hold,
            "steps": steps,
            "elapsed_s": round(elapsed, 2),
            "steps_per_s": round(steps / elapsed, 2) if elapsed else 0.0,
            "servers": servers_now(robots),
            "robots": [robot.summary() for robot in robots],
        }
        report["run"] = control.run
        print("SIM_FLEET_REPORT=" + json.dumps(report, sort_keys=True), flush=True)
        if args.report:
            Path(args.report).write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return obs


if __name__ == "__main__":
    main()
