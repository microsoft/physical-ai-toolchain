"""LeRobot adapter: run the synchronous inference pipeline on the server from raw observations.

The upstream rollout prepares images on the robot (uint8 to float, permute,
normalize) and ships float32 tensors to the policy. This engine ships the
compact uint8 frames instead and does the preparation, pre-processing, policy
call, and post-processing next to the GPU. ``install_raw_observation_offload``
swaps it into the LeRobot rollout when ``ROLLOUT_RAW_OBSERVATION_OFFLOAD=true``,
and ``python -m remoter.adapters.lerobot_raw_observation`` runs the upstream
``lerobot-rollout`` entry point with that swap applied.

This adapter subclasses ``SyncInferenceEngine`` and patches
``create_inference_engine`` and ``build_dataset_frame``, so it is bound to the
LeRobot version the workload image pins and needs a look on every upgrade.
"""

from __future__ import annotations

import collections
import functools
import json
import logging
import os
import time
from collections import defaultdict
from contextlib import nullcontext
from copy import copy
from pathlib import Path
from typing import Any

import numpy as np
import torch
from lerobot.configs import PreTrainedConfig
from lerobot.policies import make_pre_post_processors
from lerobot.policies.pretrained import PreTrainedPolicy
from lerobot.policies.utils import make_robot_action
from lerobot.rollout.inference.factory import InferenceEngineConfig, SyncInferenceConfig
from lerobot.rollout.inference.sync import SyncInferenceEngine
from lerobot.rollout.robot_wrapper import ThreadSafeRobot

logger = logging.getLogger(__name__)

_ENABLED_VALUE = "true"
_INSTALLED = False
CONFIG_OVERRIDES_ENV = "LEROBOT_POLICY_CONFIG_OVERRIDES"
PREPROCESSOR_OVERRIDES_ENV = "LEROBOT_PREPROCESSOR_OVERRIDES"
POLICY_DTYPE_ENV = "LEROBOT_POLICY_DTYPE"
BASE_MODEL_DIRECTORY = "base"


def _json_object_from_env(name: str) -> dict[str, Any]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return {}
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    return value


def server_preprocessor_overrides(device: str | None) -> dict[str, dict[str, Any]]:
    """Per-step overrides for ``make_pre_post_processors`` on this server.

    ``LEROBOT_PREPROCESSOR_OVERRIDES`` is a JSON object keyed by processor step
    registry name, merged over the adapter's own device and rename settings. It
    is how a step that fetches assets by hub id is pointed at files bundled with
    the checkpoint, for example GR00T's VLM encoder:
    ``{"groot_n1_7_vlm_encode_v1": {"model_name": "/policy/base/processor"}}``.
    """
    overrides: dict[str, dict[str, Any]] = {
        "device_processor": {"device": device},
        "rename_observations_processor": {"rename_map": {}},
    }
    for step, fields in _json_object_from_env(PREPROCESSOR_OVERRIDES_ENV).items():
        if not isinstance(fields, dict):
            raise ValueError(f"{PREPROCESSOR_OVERRIDES_ENV}: overrides for step {step!r} must be a JSON object")
        overrides.setdefault(step, {}).update(fields)
    return overrides


def apply_server_policy_settings(config: PreTrainedConfig) -> PreTrainedConfig:
    """Adjust a checkpoint's config for the machine that serves it.

    Two conventions let one checkpoint run unchanged on every server:

    * A checkpoint directory may carry the base model its config names by hub id
      (GR00T's ``base_model_path``) under ``base/``; when present the config is
      pointed there, so a server needs no hub access and no cache.
    * ``LEROBOT_POLICY_CONFIG_OVERRIDES`` is a JSON object of config fields to
      set, such as ``{"model_params_fp32": false, "n_action_steps": 16}`` to
      hold a 3B model in bf16 on a 12 GB GPU and execute half of each chunk.
      A field the config does not have is an error, so a typo cannot pass.
    """
    pretrained_path = getattr(config, "pretrained_path", None)
    if pretrained_path is not None and hasattr(config, "base_model_path"):
        base = Path(pretrained_path) / BASE_MODEL_DIRECTORY
        if (base / "config.json").is_file():
            config.base_model_path = str(base)
            logger.info("Policy base model taken from %s", base)
    overrides = _json_object_from_env(CONFIG_OVERRIDES_ENV)
    if overrides:
        for name, value in overrides.items():
            if not hasattr(config, name):
                raise ValueError(f"{CONFIG_OVERRIDES_ENV}: {type(config).__name__} has no field {name!r}")
            setattr(config, name, value)
        logger.info("Policy config overrides applied: %s", overrides)
    return config


def policy_dtype_from_env() -> torch.dtype | None:
    """The parameter dtype ``LEROBOT_POLICY_DTYPE`` asks for (``bfloat16``, ``float16``, ``float32``), if any."""
    name = os.environ.get(POLICY_DTYPE_ENV, "").strip()
    if not name:
        return None
    dtype = getattr(torch, name, None)
    if not isinstance(dtype, torch.dtype) or not dtype.is_floating_point:
        raise ValueError(f"{POLICY_DTYPE_ENV} must name a floating point torch dtype, not {name!r}")
    return dtype


def load_policy_for_server(config: PreTrainedConfig) -> PreTrainedPolicy:
    """Load the checkpoint ``config`` describes onto ``config.device``, honoring ``LEROBOT_POLICY_DTYPE``.

    Checkpoints that keep fp32 master weights next to a bf16 backbone, as GR00T
    fine-tunes do, only fit a 12 GB GPU once cast: the model computes in bf16
    either way. LeRobot streams the safetensors file to the target device, so
    with a cast requested the weights are staged in host memory, cast there,
    and moved afterwards; loading 12.6 GB of fp32 straight into 12 GB of VRAM
    fails before any cast could run.
    """
    from lerobot.rollout.context import _load_pretrained_policy

    target_device = config.device
    dtype = policy_dtype_from_env()
    if dtype is not None:
        config.device = "cpu"
    try:
        policy = _load_pretrained_policy(config)
    finally:
        config.device = target_device
    if dtype is not None:
        policy.to(dtype)
        logger.info("Policy parameters cast to %s", dtype)
    return policy.to(target_device)


def load_pretrained_policy(config: PreTrainedConfig) -> PreTrainedPolicy:
    apply_server_policy_settings(config)
    policy = load_policy_for_server(config)
    policy.eval()
    return policy


def policy_config_from_path(pretrained_path: str, device: str | None = None) -> PreTrainedConfig:
    """Read a checkpoint's config on the server; the client only names the path."""
    config = PreTrainedConfig.from_pretrained(pretrained_path)
    config.pretrained_path = Path(pretrained_path)
    if device:
        config.device = device
    return apply_server_policy_settings(config)


def load_pretrained_policy_from_path(pretrained_path: str, device: str | None = None) -> PreTrainedPolicy:
    """Load a checkpoint by path so clients without LeRobot installed can start a session.

    A simulator or any non-LeRobot client sends only the path and device; the
    server builds the ``PreTrainedConfig`` itself, so no config object crosses
    the wire and the two sides need not run the same LeRobot version. Under the
    batched stubs this maps to ``remoter.adapters.lerobot//load_batched_policy_from_path``.
    The load is done inline rather than through ``load_pretrained_policy``,
    which on a server is a remoted function and would be routed, not run.
    """
    config = policy_config_from_path(pretrained_path, device)
    policy = load_policy_for_server(config)
    policy.eval()
    return policy


def action_feature_names(pretrained_path: str) -> list[str]:
    """Ordered action names of a checkpoint, for clients that build their own engine arguments."""
    config = PreTrainedConfig.from_pretrained(pretrained_path)
    dimension = config.output_features["action"].shape[0]
    return list(getattr(config, "action_feature_names", None) or [f"action_{index}" for index in range(dimension)])


def _percentile(sorted_values: list[float], percentile: float) -> float:
    if not sorted_values:
        return 0.0
    index = (len(sorted_values) - 1) * percentile
    lower = int(index)
    upper = min(lower + 1, len(sorted_values) - 1)
    fraction = index - lower
    return sorted_values[lower] * (1 - fraction) + sorted_values[upper] * fraction


class RawObservationSyncInferenceEngine(SyncInferenceEngine):
    """Run the synchronous policy pipeline remotely from compact observation tensors."""

    def __init__(
        self,
        policy: PreTrainedPolicy,
        dataset_features: dict[str, dict[str, Any]],
        ordered_action_keys: list[str],
        task: str,
        device: str | None,
        robot_type: str,
    ) -> None:
        self._policy = policy
        self._dataset_features = dataset_features
        self._ordered_action_keys = ordered_action_keys
        self._task = task
        self._device = torch.device(device or "cpu")
        self._robot_type = robot_type
        policy_config = policy.config
        self._n_action_steps = max(1, int(getattr(policy_config, "n_action_steps", 1)))
        # Chunk mode predicts the executable actions of a chunk in one pass and
        # post-processes them together. It is what lets a client take a whole chunk
        # in one call (``get_action_chunk``) instead of shipping frames every tick,
        # and it is mandatory for relative-action policies (GR00T N1.7 fine-tunes),
        # whose ``select_action`` refuses to decode cached actions against newer
        # states. Policies that ensemble across chunks (ACT with
        # ``temporal_ensemble_coeff``) or execute one action per prediction keep the
        # upstream per-step ``select_action`` path.
        ensembles = getattr(policy_config, "temporal_ensemble_coeff", None) is not None
        self._chunk_mode = bool(getattr(policy_config, "use_relative_actions", False)) or (
            self._n_action_steps > 1 and not ensembles
        )
        self._action_queue: collections.deque[torch.Tensor] = collections.deque()
        self._preprocessor, self._postprocessor = make_pre_post_processors(
            policy_cfg=policy_config,
            pretrained_path=policy_config.pretrained_path,
            pretrained_revision=policy_config.pretrained_revision,
            dataset_stats=None,
            preprocessor_overrides=server_preprocessor_overrides(device),
        )
        self._server_timings: dict[str, list[float]] = defaultdict(list)
        logger.info(
            "RawObservationSyncInferenceEngine initialized (device=%s, action_keys=%d)",
            self._device,
            len(ordered_action_keys),
        )

    def reset(self) -> None:
        super().reset()
        self._action_queue.clear()
        self._server_timings.clear()

    def stop(self) -> None:
        for stage in sorted(self._server_timings):
            values_ms = sorted(duration * 1000 for duration in self._server_timings[stage])
            logger.warning(
                "RAW_OBSERVATION_SERVER_TIMING stage=%s calls=%d mean_ms=%.3f p50_ms=%.3f p95_ms=%.3f max_ms=%.3f",
                stage,
                len(values_ms),
                sum(values_ms) / len(values_ms),
                _percentile(values_ms, 0.50),
                _percentile(values_ms, 0.95),
                values_ms[-1],
            )

    def get_action(self, obs_frame: dict[str, torch.Tensor] | None) -> torch.Tensor | None:
        """One action per call, as LeRobot's engine contract: the rest of a chunk waits here."""
        if obs_frame is None:
            return None

        total_started_at = time.perf_counter()
        if not self._action_queue:
            self._action_queue.extend(self._infer(obs_frame))
        result = self._action_queue.popleft()
        self._server_timings["get_action_total"].append(time.perf_counter() - total_started_at)
        return result

    def get_action_chunk(self, obs_frame: dict[str, torch.Tensor] | None) -> torch.Tensor | None:
        """Every executable action of one prediction, (steps, action_dim), for a client that queues them itself.

        Per-step policies return a single row. Anything the per-step ``get_action``
        still held is dropped: the client owns the queue from here on.
        """
        if obs_frame is None:
            return None

        total_started_at = time.perf_counter()
        self._action_queue.clear()
        actions = torch.stack(self._infer(obs_frame))
        self._server_timings["get_action_chunk_total"].append(time.perf_counter() - total_started_at)
        return actions

    def _infer(self, obs_frame: dict[str, torch.Tensor]) -> list[torch.Tensor]:
        """Run the pipeline once and return the executable actions in the caller's key order."""
        observation = copy(obs_frame)

        autocast_ctx = (
            torch.autocast(device_type=self._device.type)
            if self._device.type == "cuda" and self._policy.config.use_amp
            else nullcontext()
        )
        with torch.inference_mode(), autocast_ctx:
            started_at = time.perf_counter()
            for name, value in observation.items():
                if not isinstance(value, torch.Tensor):
                    raise TypeError(f"Raw observation value {name!r} must be a torch.Tensor")
                if "image" in name:
                    if value.dtype == torch.uint8:
                        value = value.to(device=self._device, dtype=torch.float32).div_(255)
                    else:
                        value = value.to(self._device)
                    value = value.permute(2, 0, 1).contiguous()
                else:
                    value = value.to(self._device)
                observation[name] = value.unsqueeze(0)
            observation["task"] = self._task or ""
            observation["robot_type"] = self._robot_type or ""
            self._server_timings["prepare_observation"].append(time.perf_counter() - started_at)

            started_at = time.perf_counter()
            observation = self._preprocessor(observation)
            self._server_timings["preprocessor"].append(time.perf_counter() - started_at)

            started_at = time.perf_counter()
            if self._chunk_mode:
                actions = self._policy.predict_action_chunk(observation)[:, : self._n_action_steps]
                self._server_timings["policy_predict_action_chunk"].append(time.perf_counter() - started_at)
            else:
                actions = self._policy.select_action(observation)
                self._server_timings["policy_select_action"].append(time.perf_counter() - started_at)

            started_at = time.perf_counter()
            actions = self._postprocessor(actions)
            self._server_timings["postprocessor"].append(time.perf_counter() - started_at)

        rows = actions.reshape(-1, actions.shape[-1]).cpu()
        return [self._ordered(row) for row in rows]

    def _ordered(self, action: torch.Tensor) -> torch.Tensor:
        action_dict = make_robot_action(action, self._dataset_features)
        return torch.tensor([action_dict[key] for key in self._ordered_action_keys])


def _tensorize_dataset_frame(function: Any) -> Any:
    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        frame = function(*args, **kwargs)
        return {
            name: torch.from_numpy(value) if isinstance(value, np.ndarray) else value for name, value in frame.items()
        }

    return wrapper


def _create_inference_engine(
    original: Any,
    config: InferenceEngineConfig,
    **kwargs: Any,
) -> Any:
    if not isinstance(config, SyncInferenceConfig):
        return original(config, **kwargs)

    robot_wrapper = kwargs["robot_wrapper"]
    if not isinstance(robot_wrapper, ThreadSafeRobot):
        raise TypeError("robot_wrapper must be a ThreadSafeRobot")
    from remoter.adapters.lerobot_stubs import QueuedActionEngine

    engine = RawObservationSyncInferenceEngine(
        policy=kwargs["policy"],
        dataset_features=kwargs["dataset_features"],
        ordered_action_keys=kwargs["ordered_action_keys"],
        task=kwargs["task"],
        device=kwargs["device"],
        robot_type=robot_wrapper.robot_type,
    )
    # On an offloading robot the engine is remote; the queue keeps the rollout's
    # per-tick get_action while frames cross the wire once per chunk.
    return QueuedActionEngine(engine)


def install_raw_observation_offload() -> None:
    global _INSTALLED
    if _INSTALLED or os.environ.get("ROLLOUT_RAW_OBSERVATION_OFFLOAD", "false").lower() != _ENABLED_VALUE:
        return

    from lerobot.rollout import context as rollout_context
    from lerobot.rollout.inference import factory as inference_factory
    from lerobot.rollout.strategies import core as strategy_core

    original_create_inference_engine = inference_factory.create_inference_engine
    create_inference_engine = functools.partial(_create_inference_engine, original_create_inference_engine)
    inference_factory.create_inference_engine = create_inference_engine
    rollout_context.create_inference_engine = create_inference_engine
    strategy_core.build_dataset_frame = _tensorize_dataset_frame(strategy_core.build_dataset_frame)
    _INSTALLED = True


def validate_raw_observation_offload(policy_path: str, robot_type: str) -> None:
    from lerobot.configs import FeatureType

    config = PreTrainedConfig.from_pretrained(policy_path)
    config.pretrained_path = Path(policy_path)
    policy = load_pretrained_policy(config)
    observation = {}
    for name, feature in config.input_features.items():
        shape = tuple(feature.shape)
        if feature.type == FeatureType.VISUAL:
            channels, height, width = shape
            observation[name] = torch.zeros((height, width, channels), dtype=torch.uint8)
        else:
            observation[name] = torch.zeros(shape, dtype=torch.float32)

    action_dimension = config.output_features["action"].shape[0]
    action_keys = getattr(config, "action_feature_names", None) or [
        f"action_{index}" for index in range(action_dimension)
    ]
    dataset_features = {"action": {"names": action_keys}}
    engine = RawObservationSyncInferenceEngine(
        policy=policy,
        dataset_features=dataset_features,
        ordered_action_keys=action_keys,
        task="raw observation validation",
        device=config.device,
        robot_type=robot_type,
    )
    engine.notify_observation({name: value.numpy() for name, value in observation.items()})
    engine.reset()
    action = engine.get_action(observation)
    engine.stop()
    if action is None or tuple(action.shape) != (action_dimension,) or not torch.isfinite(action).all():
        raise RuntimeError("Raw observation validation returned an invalid action")
    print(
        f"Raw {config.type} action: shape={tuple(action.shape)}, "
        f"inference_device={config.device}, returned_action_device={action.device}"
    )


def main() -> None:
    install_raw_observation_offload()

    from lerobot.scripts.lerobot_rollout import main as rollout_main

    rollout_main()


if __name__ == "__main__":
    main()
