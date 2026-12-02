"""Decode-only fused RMSNorm for the in-process Qwen3-VL judge.

Single-token text forwards (generation decode steps) dispatch every
``Qwen3VLTextRMSNorm`` to PyTorch's fused ``torch.nn.functional.rms_norm``,
which replaces several small eager kernels with one. Prefill, vision,
weights, epsilon and dtype stay native. The fused kernel rounds differently
from the native float32 path, so outputs are close but not bitwise equal.

The single-token flag is thread-local so concurrent judgments on one model
cannot route each other's prefill through the fused path.
"""

from __future__ import annotations

import threading
from collections import Counter
from types import MethodType
from typing import Any

DISABLE_HINT = (
    "disable decode-only fused RMSNorm with VLM_JUDGE_FUSED_DECODE_RMSNORM=false (viewer), "
    "--no-fused-decode-rmsnorm (CLI) or VLM_SHIM_FUSED_DECODE_RMSNORM=false (shim)"
)


class FusedDecodeRMSNorm:
    """Install decode-only fused RMSNorm on a loaded Qwen3-VL model."""

    def __init__(self, model: Any, *, require_cuda: bool = True) -> None:
        import torch
        import torch.nn.functional as functional
        from transformers.models.qwen3_vl.modeling_qwen3_vl import Qwen3VLTextRMSNorm

        self._functional = functional
        self._state = threading.local()
        self.counts: Counter[str] = Counter()
        targets = [module for module in model.modules() if isinstance(module, Qwen3VLTextRMSNorm)]
        if not targets:
            raise RuntimeError(f"Model exposes no Qwen3-VL text RMSNorm modules; {DISABLE_HINT}")
        for module in targets:
            weight = module.weight
            if weight.dtype != torch.bfloat16 or (require_cuda and weight.device.type != "cuda"):
                raise RuntimeError(
                    f"Fused decode RMSNorm requires CUDA BF16 text norm weights, found {weight.dtype} on "
                    f"{weight.device.type}; {DISABLE_HINT}"
                )
        self._originals: list[tuple[Any, Any]] = []
        for module in targets:
            self._originals.append((module, module.__dict__.get("forward")))
            module.forward = MethodType(self._make_forward(module.forward), module)
        self.target_count = len(targets)
        self._handles = [
            model.register_forward_pre_hook(self._before, with_kwargs=True),
            model.register_forward_hook(self._after, with_kwargs=True, always_call=True),
        ]

    def _make_forward(self, native: Any) -> Any:
        state = self._state
        counts = self.counts
        functional = self._functional

        def forward(module: Any, hidden_states: Any) -> Any:
            if not getattr(state, "single_token", False):
                return native(hidden_states)
            counts["fused"] += 1
            return functional.rms_norm(hidden_states, (module.weight.numel(),), module.weight, module.variance_epsilon)

        return forward

    def _before(self, module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        tokens = kwargs.get("input_ids")
        if tokens is None:
            tokens = kwargs.get("inputs_embeds")
        if tokens is None and args:
            tokens = args[0]
        single = getattr(tokens, "ndim", 0) >= 2 and tokens.shape[1] == 1
        self._state.single_token = single
        self.counts["single_token_forwards" if single else "other_forwards"] += 1

    def _after(self, module: Any, args: tuple[Any, ...], kwargs: dict[str, Any], result: Any) -> None:
        self._state.single_token = False

    def remove(self) -> None:
        """Restore native normalization and remove the dispatch hooks."""
        for handle in self._handles:
            handle.remove()
        for module, previous in self._originals:
            if previous is None:
                del module.forward
            else:
                module.forward = previous
        self._handles = []
        self._originals = []
        self._state.single_token = False
