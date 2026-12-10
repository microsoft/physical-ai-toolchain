"""Decode-only fused RMSNorm for the in-process Qwen3-VL judge.

Single-token text forwards (generation decode steps) dispatch every dense
(``Qwen3VLTextRMSNorm``) or MoE (``Qwen3VLMoeTextRMSNorm``) text norm to PyTorch's
fused ``torch.nn.functional.rms_norm``,
which replaces several small eager kernels with one. For norms that Accelerate
hooks (``device_map`` placement or CPU offload), the dispatch replaces the
hook's inner ``_old_forward``, so the hook still loads offloaded weights before
the call and releases them after. Prefill, vision,
weights, epsilon and dtype stay native. The fused kernel rounds differently
from the native float32 path, so outputs are close but not bitwise equal.

The single-token flag is thread-local so concurrent judgments on one model
cannot route each other's prefill through the fused path.
"""

from __future__ import annotations

import threading
from types import MethodType
from typing import Any

DISABLE_HINT = (
    "it is opt-in; leave VLM_JUDGE_FUSED_DECODE_RMSNORM unset (viewer), drop --fused-decode-rmsnorm (CLI) "
    "or unset VLM_SHIM_FUSED_DECODE_RMSNORM (shim)"
)


def text_norm_classes() -> tuple[type, ...]:
    """Qwen3-VL text RMSNorm classes; the MoE class does not subclass the dense one."""
    from transformers.models.qwen3_vl.modeling_qwen3_vl import Qwen3VLTextRMSNorm
    from transformers.models.qwen3_vl_moe.modeling_qwen3_vl_moe import Qwen3VLMoeTextRMSNorm

    return (Qwen3VLTextRMSNorm, Qwen3VLMoeTextRMSNorm)


class FusedDecodeRMSNorm:
    """Install decode-only fused RMSNorm on a loaded Qwen3-VL model."""

    def __init__(self, model: Any) -> None:
        import torch
        import torch.nn.functional as functional

        self._functional = functional
        self._state = threading.local()
        targets = [module for module in model.modules() if isinstance(module, text_norm_classes())]
        if not targets:
            raise RuntimeError(f"Model exposes no Qwen3-VL text RMSNorm modules; {DISABLE_HINT}")
        for module in targets:
            if module.weight.dtype != torch.bfloat16:
                raise RuntimeError(
                    f"Fused decode RMSNorm requires BF16 text norm weights, found {module.weight.dtype}; {DISABLE_HINT}"
                )
        self._originals: list[tuple[Any, str, Any, Any]] = []
        for module in targets:
            hooked = hasattr(module, "_hf_hook") and hasattr(module, "_old_forward")
            attribute = "_old_forward" if hooked else "forward"
            native = getattr(module, attribute)
            dispatcher = MethodType(self._make_forward(native), module)
            self._originals.append((module, attribute, module.__dict__.get(attribute), dispatcher))
            setattr(module, attribute, dispatcher)
        self._handles = [
            model.register_forward_pre_hook(self._before, with_kwargs=True),
            model.register_forward_hook(self._after, with_kwargs=True, always_call=True),
        ]

    def _make_forward(self, native: Any) -> Any:
        state = self._state
        functional = self._functional

        def forward(module: Any, hidden_states: Any) -> Any:
            if not getattr(state, "single_token", False):
                return native(hidden_states)
            return functional.rms_norm(hidden_states, (module.weight.numel(),), module.weight, module.variance_epsilon)

        return forward

    def _before(self, module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        tokens = kwargs.get("input_ids")
        if tokens is None:
            tokens = kwargs.get("inputs_embeds")
        if tokens is None and args:
            tokens = args[0]
        self._state.single_token = getattr(tokens, "ndim", 0) >= 2 and tokens.shape[1] == 1

    def _after(self, module: Any, args: tuple[Any, ...], kwargs: dict[str, Any], result: Any) -> None:
        self._state.single_token = False

    def remove(self) -> None:
        """Restore native normalization and remove the dispatch hooks.

        The dispatcher is restored wherever it now sits: removing Accelerate's
        hook first moves ``_old_forward`` back to ``forward``, so the original
        callable goes there and ``_old_forward`` is not recreated.
        """
        for handle in self._handles:
            handle.remove()
        for module, attribute, previous, dispatcher in self._originals:
            location = next(
                (name for name in (attribute, "forward", "_old_forward") if module.__dict__.get(name) is dispatcher),
                None,
            )
            if location is None:
                continue
            if previous is None:
                delattr(module, location)
            else:
                setattr(module, location, previous)
        self._handles = []
        self._originals = []
        self._state.single_token = False
