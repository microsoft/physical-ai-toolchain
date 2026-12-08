"""Batched outcome votes, decode-only fused RMSNorm and their configuration."""

from __future__ import annotations

import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import torch
from pytest_mock import MockerFixture
from transformers import DynamicCache
from transformers.models.qwen3_vl.modeling_qwen3_vl import Qwen3VLTextRMSNorm
from transformers.models.qwen3_vl_moe.modeling_qwen3_vl_moe import Qwen3VLMoeTextRMSNorm

from evaluation.vlm_judge.backend import GenerationConfig, JudgeBackend, Qwen3VLBackend, _batched_sample_generate
from evaluation.vlm_judge.fused_rmsnorm import FusedDecodeRMSNorm
from evaluation.vlm_judge.judge import score_episode
from evaluation.vlm_judge.prompts import OUTCOME_SYSTEM_PROMPT
from evaluation.vlm_judge.service import BackendConfig, JudgeService, ServiceConfig

PROMPT = [[11, 12, 13, 14]]


class RecordingBackend(JudgeBackend):
    name = "recording"

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def generate(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return self.responses.pop(0)


def _fake_qwen(monkeypatch: pytest.MonkeyPatch, calls: dict[str, Any], *, cache_length: int | None = None) -> None:
    """Install fake processor and model classes that record the batched-sampling protocol."""

    class Processor:
        @classmethod
        def from_pretrained(cls, model_id: str, **kwargs: Any) -> Processor:
            return cls()

        def apply_chat_template(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
            return "prompt"

        def __call__(self, **kwargs: Any) -> dict[str, torch.Tensor]:
            calls["processor"] = calls.get("processor", 0) + 1
            return {
                "input_ids": torch.tensor(PROMPT),
                "attention_mask": torch.ones(1, 4, dtype=torch.long),
                "mm_token_type_ids": torch.tensor([[0, 1, 1, 0]]),
                "pixel_values": torch.ones(2, 3),
                "image_grid_thw": torch.tensor([[1, 1, 2]]),
            }

        def batch_decode(self, tokens: torch.Tensor, **kwargs: Any) -> list[str]:
            return [" ".join(str(int(token)) for token in row) for row in tokens]

    class Model:
        device = torch.device("cpu")

        @classmethod
        def from_pretrained(cls, model_id: str, **kwargs: Any) -> Model:
            return cls()

        def eval(self) -> None:
            pass

        def __call__(self, **kwargs: Any) -> SimpleNamespace:
            calls.setdefault("prefill", []).append(kwargs)
            cache = DynamicCache()
            length = kwargs["input_ids"].shape[1] if cache_length is None else cache_length
            cache.update(torch.zeros(1, 1, length, 2), torch.zeros(1, 1, length, 2), layer_idx=0)
            return SimpleNamespace(past_key_values=cache)

        def generate(self, **kwargs: Any) -> torch.Tensor:
            calls.setdefault("generate", []).append(kwargs)
            rows = kwargs["input_ids"].shape[0]
            suffix = torch.arange(rows).unsqueeze(1).repeat(1, 2) + 100
            return torch.cat([kwargs["input_ids"], suffix], dim=1)

    transformers = ModuleType("transformers")
    transformers.AutoProcessor = Processor
    transformers.Qwen3VLForConditionalGeneration = Model
    transformers.DynamicCache = DynamicCache
    monkeypatch.setitem(sys.modules, "transformers", transformers)


def _sample(backend: JudgeBackend, n: int, temperature: float = 0.6) -> list[str]:
    return backend.generate_samples(
        system_prompt="system",
        user_prompt="user",
        images=[],
        config=GenerationConfig(max_new_tokens=5, temperature=temperature, top_p=0.9),
        n=n,
    )


class TestSampleContract:
    def test_given_default_backend_when_sampling_then_calls_generate_once_per_sample(self) -> None:
        backend = RecordingBackend(["a", "b", "c"])

        assert _sample(backend, 3) == ["a", "b", "c"]
        assert len(backend.calls) == 3
        assert all(call == backend.calls[0] for call in backend.calls)

    def test_given_zero_samples_when_sampling_then_rejects(self) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            _sample(RecordingBackend([]), 0)

    @pytest.mark.parametrize(
        ("samples", "responses", "expected"),
        [
            (0, ["<answer>A</answer>"], (True, 1.0, 1)),
            (3, ["<answer>A</answer>", "nonsense", "<answer>B</answer>"], (None, 0.5, 2)),
            (3, ["<answer>B</answer>", "<answer>B</answer>", "nonsense"], (False, 1.0, 2)),
        ],
        ids=["zero-clamps-to-one", "split-tie-with-invalid", "failure-with-invalid"],
    )
    def test_given_outcome_votes_when_scoring_then_requests_all_votes_in_one_call(
        self, mocker: Any, samples: int, responses: list[str], expected: tuple[bool | None, float, int]
    ) -> None:
        backend = RecordingBackend([*responses, "[0, 100]"])
        spy = mocker.spy(backend, "generate_samples")

        result = score_episode(
            backend=backend, episode_id="e", instruction="Pick", frames=[object(), object()], n_outcome_samples=samples
        )

        assert spy.call_count == 1
        assert spy.call_args.kwargs["n"] == max(1, samples)
        assert spy.call_args.kwargs["system_prompt"] == OUTCOME_SYSTEM_PROMPT
        assert (result.outcome_success, result.outcome_confidence, result.outcome_n_valid_votes) == expected


class TestQwenBatchedSamples:
    def test_given_default_backend_when_sampling_then_prefills_once_and_decodes_rows_together(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = {}
        _fake_qwen(monkeypatch, calls)
        backend = Qwen3VLBackend(model_id="synthetic", revision="a" * 40, device_map="cpu")

        rows = _sample(backend, 3)

        assert rows == ["100 100", "101 101", "102 102"]
        assert calls["processor"] == 1
        (prefill,) = calls["prefill"]
        assert prefill["input_ids"].tolist() == [PROMPT[0][:-1]]
        assert prefill["mm_token_type_ids"].shape[1] == 3
        assert "pixel_values" in prefill and prefill["logits_to_keep"] == 1
        (generation,) = calls["generate"]
        assert generation["input_ids"].tolist() == PROMPT * 3
        assert generation["attention_mask"].shape == (3, 4)
        assert not {"pixel_values", "image_grid_thw", "mm_token_type_ids"} & set(generation)
        assert generation["past_key_values"].layers[0].keys.shape[0] == 3
        assert generation["do_sample"] is True and generation["temperature"] == 0.6

    @pytest.mark.parametrize(("batching", "n"), [(False, 3), (True, 1)])
    def test_given_batching_off_or_single_sample_when_sampling_then_uses_native_generation(
        self, monkeypatch: pytest.MonkeyPatch, batching: bool, n: int
    ) -> None:
        calls = {}
        _fake_qwen(monkeypatch, calls)
        backend = Qwen3VLBackend(model_id="synthetic", revision="a" * 40, device_map="cpu", vote_batching=batching)

        assert len(_sample(backend, n)) == n
        assert "prefill" not in calls
        assert calls["processor"] == n

    @pytest.mark.parametrize("as_dict", [False, True], ids=["tensor", "generate-output"])
    def test_given_generate_output_request_when_batching_then_returns_validated_result(
        self, monkeypatch: pytest.MonkeyPatch, as_dict: bool
    ) -> None:
        calls = {}
        _fake_qwen(monkeypatch, calls)
        backend = Qwen3VLBackend(model_id="synthetic", revision="a" * 40, device_map="cpu")
        model = backend._model
        native_generate = type(model).generate

        def generate(**kwargs: Any) -> Any:
            tokens = native_generate(model, **kwargs)
            return (
                SimpleNamespace(sequences=tokens, logits=("step",)) if kwargs.get("return_dict_in_generate") else tokens
            )

        model.__dict__["generate"] = generate
        inputs = backend._prepare_inputs(system_prompt="system", user_prompt="user", images=[])
        result = _batched_sample_generate(model, inputs, {"return_dict_in_generate": as_dict}, 3)

        tokens = result.sequences if as_dict else result
        assert tokens.shape == (3, 6)
        assert (getattr(result, "logits", None) == ("step",)) is as_dict

    def test_given_short_cache_when_sampling_then_raises_without_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = {}
        _fake_qwen(monkeypatch, calls, cache_length=1)
        backend = Qwen3VLBackend(model_id="synthetic", revision="a" * 40, device_map="cpu", vote_batching=True)

        with pytest.raises(RuntimeError, match="dynamic cache"):
            _sample(backend, 3)
        assert "generate" not in calls

    @pytest.mark.parametrize(
        ("token_ids", "message"),
        [
            ([[11, 12], [11, 12]], "requires batch-one token IDs"),
            ([[11]], "requires at least two prompt tokens"),
        ],
        ids=["already-batched", "single-token"],
    )
    def test_given_invalid_prompt_shape_when_sampling_then_does_not_prefill(
        self, mocker: MockerFixture, token_ids: list[list[int]], message: str
    ) -> None:
        model = mocker.Mock()

        with pytest.raises(ValueError, match=message):
            _batched_sample_generate(model, {"input_ids": torch.tensor(token_ids)}, {}, 3)

        model.assert_not_called()

    @pytest.mark.parametrize(("rows", "length"), [(2, 6), (3, 3)], ids=["missing-row", "truncated-prompt"])
    def test_given_malformed_generated_tokens_when_sampling_then_rejects_result(
        self, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, rows: int, length: int
    ) -> None:
        _fake_qwen(monkeypatch, {})
        backend = Qwen3VLBackend(model_id="synthetic", revision="a" * 40, device_map="cpu")
        mocker.patch.object(backend._model, "generate", return_value=torch.zeros(rows, length, dtype=torch.long))

        with pytest.raises(RuntimeError, match="Batched sample generation returned an unexpected result"):
            _sample(backend, 3)

    def test_given_concurrent_callers_when_sampling_then_model_calls_never_overlap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = {}
        _fake_qwen(monkeypatch, calls)
        backend = Qwen3VLBackend(model_id="synthetic", revision="a" * 40, device_map="cpu", vote_batching=True)
        model = backend._model
        state = {"active": 0, "overlap": False}
        native_call, native_generate = type(model).__call__, type(model).generate

        def guarded(native: Any) -> Any:
            def call(*args: Any, **kwargs: Any) -> Any:
                state["active"] += 1
                state["overlap"] |= state["active"] > 1
                time.sleep(0.01)
                try:
                    return native(model, *args, **kwargs)
                finally:
                    state["active"] -= 1

            return call

        model.__dict__["generate"] = guarded(native_generate)
        monkeypatch.setattr(type(model), "__call__", lambda self, **kw: guarded(native_call)(**kw))
        threads = [threading.Thread(target=_sample, args=(backend, 3)) for _ in range(2)]
        threads += [threading.Thread(target=_sample, args=(backend, 1, 0.0))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not state["overlap"]
        assert len(calls["prefill"]) == 2


class TinyText(torch.nn.Module):
    def __init__(self, norm_class: type = Qwen3VLTextRMSNorm) -> None:
        super().__init__()
        self.norms = torch.nn.ModuleList(norm_class(8, eps=1e-6) for _ in range(2))
        self.to(torch.bfloat16)
        for norm in self.norms:
            torch.nn.init.uniform_(norm.weight, 0.5, 1.5)
        self.entered = threading.Event()
        self.release = threading.Event()

    def forward(self, input_ids: torch.Tensor, hold: bool = False) -> torch.Tensor:
        hidden = torch.randn(input_ids.shape[0], input_ids.shape[1], 8, dtype=torch.bfloat16)
        if hold:
            self.entered.set()
            self.release.wait(5)
        for norm in self.norms:
            hidden = norm(hidden)
        return hidden


class TestFusedDecodeRMSNorm:
    def test_given_single_token_forward_when_normalizing_then_only_decode_uses_fused_kernel(self, mocker: Any) -> None:
        model = TinyText()
        FusedDecodeRMSNorm(model)
        fused = mocker.spy(torch.nn.functional, "rms_norm")

        model(input_ids=torch.ones(1, 5, dtype=torch.long))
        assert fused.call_count == 0
        model(input_ids=torch.ones(3, 1, dtype=torch.long))
        assert fused.call_count == 2

    @pytest.mark.parametrize("use_embeddings", [False, True], ids=["positional-token-ids", "input-embeddings"])
    def test_given_alternate_model_inputs_when_forwarding_then_dispatches_by_sequence_length(
        self, mocker: MockerFixture, use_embeddings: bool
    ) -> None:
        class EmbeddingText(torch.nn.Sequential):
            def forward(
                self, input_ids: torch.Tensor | None = None, *, inputs_embeds: torch.Tensor | None = None
            ) -> torch.Tensor:
                if inputs_embeds is None:
                    assert input_ids is not None
                    inputs_embeds = torch.ones(*input_ids.shape, 8, dtype=torch.bfloat16)
                return super().forward(inputs_embeds)

        model = EmbeddingText(Qwen3VLTextRMSNorm(8, eps=1e-6)).to(torch.bfloat16)
        FusedDecodeRMSNorm(model)
        fused = mocker.spy(torch.nn.functional, "rms_norm")

        def run(length: int) -> None:
            if use_embeddings:
                model(inputs_embeds=torch.ones(1, length, 8, dtype=torch.bfloat16))
            else:
                model(torch.ones(1, length, dtype=torch.long))

        run(3)
        fused.assert_not_called()
        run(1)
        fused.assert_called_once()

    def test_given_moe_text_norms_when_decoding_then_fused_dispatch_installs_and_removes(self, mocker: Any) -> None:
        model = TinyText(Qwen3VLMoeTextRMSNorm)
        assert not isinstance(model.norms[0], Qwen3VLTextRMSNorm)
        adapter = FusedDecodeRMSNorm(model)
        fused = mocker.spy(torch.nn.functional, "rms_norm")

        model(input_ids=torch.ones(1, 5, dtype=torch.long))
        assert fused.call_count == 0
        model(input_ids=torch.ones(3, 1, dtype=torch.long))
        assert fused.call_count == 2

        adapter.remove()
        model(input_ids=torch.ones(1, 1, dtype=torch.long))
        assert fused.call_count == 2
        assert "forward" not in model.norms[0].__dict__

    def test_given_bf16_inputs_when_fused_then_matches_native_within_tolerance(self, mocker: Any) -> None:
        model = TinyText()
        hidden = torch.randn(4, 1, 8, dtype=torch.bfloat16)
        native = model.norms[0](hidden).float()
        adapter = FusedDecodeRMSNorm(model)
        fused_kernel = mocker.spy(torch.nn.functional, "rms_norm")
        adapter._state.single_token = True
        fused = model.norms[0](hidden).float()

        assert fused_kernel.call_count == 1
        assert torch.linalg.vector_norm(fused - native) / torch.linalg.vector_norm(native) <= 0.005

    def test_given_concurrent_prefill_when_other_thread_decodes_then_prefill_stays_native(self, mocker: Any) -> None:
        model = TinyText()
        FusedDecodeRMSNorm(model)
        fused = mocker.spy(torch.nn.functional, "rms_norm")
        prefill = threading.Thread(target=model, kwargs={"input_ids": torch.ones(1, 5, dtype=torch.long), "hold": True})
        prefill.start()
        assert model.entered.wait(5)
        model(input_ids=torch.ones(1, 1, dtype=torch.long))
        model.release.set()
        prefill.join()

        assert fused.call_count == 2

    def test_given_non_bf16_weights_when_installing_then_names_opt_in_switches(self) -> None:
        with pytest.raises(RuntimeError, match="VLM_JUDGE_FUSED_DECODE_RMSNORM unset"):
            FusedDecodeRMSNorm(TinyText().float())

    def test_given_model_without_text_norms_when_installing_then_rejects(self) -> None:
        with pytest.raises(RuntimeError, match="no Qwen3-VL text RMSNorm"):
            FusedDecodeRMSNorm(torch.nn.Linear(2, 2))

    def test_given_installed_adapter_when_removed_then_native_forward_returns(self, mocker: Any) -> None:
        model = TinyText()
        adapter = FusedDecodeRMSNorm(model)
        adapter.remove()
        fused = mocker.spy(torch.nn.functional, "rms_norm")

        model(input_ids=torch.ones(1, 1, dtype=torch.long))
        assert "forward" not in model.norms[0].__dict__
        assert fused.call_count == 0

    def test_given_forward_replaced_after_install_when_removing_adapter_then_preserves_replacement(self) -> None:
        model = TinyText()
        norm = model.norms[0]
        adapter = FusedDecodeRMSNorm(model)

        def replacement(hidden: torch.Tensor) -> torch.Tensor:
            return hidden

        norm.forward = replacement
        adapter.remove()

        hidden = torch.zeros(1, 1, 8, dtype=torch.bfloat16)
        assert norm(hidden) is hidden
        assert "forward" not in model.norms[1].__dict__

    @pytest.mark.parametrize(
        ("dtype", "device_map", "cuda", "installed"),
        [
            ("bfloat16", "auto", True, True),
            ("float32", "auto", True, False),
            ("bfloat16", "cpu", True, False),
            ("bfloat16", "auto", False, False),
        ],
        ids=["cuda-bf16", "float32", "cpu-device-map", "no-cuda"],
    )
    def test_given_opt_in_when_loading_then_installs_on_cuda_bf16_and_otherwise_warns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mocker: Any,
        caplog: pytest.LogCaptureFixture,
        dtype: str,
        device_map: str,
        cuda: bool,
        installed: bool,
    ) -> None:
        _fake_qwen(monkeypatch, {})
        monkeypatch.setattr(torch.cuda, "is_available", lambda: cuda)
        adapter = mocker.patch("evaluation.vlm_judge.fused_rmsnorm.FusedDecodeRMSNorm")

        backend = Qwen3VLBackend(
            model_id="synthetic", revision="a" * 40, device_map=device_map, dtype=dtype, fused_decode_rmsnorm=True
        )

        assert adapter.called is installed
        assert (backend.fused_rmsnorm is not None) is installed
        assert ("native RMSNorm is used" in caplog.text) is not installed

    def test_given_accelerate_offloaded_norms_when_decoding_then_hook_materializes_weights_around_fused_call(
        self, mocker: Any
    ) -> None:
        from accelerate.hooks import AlignDevicesHook, add_hook_to_module

        model = TinyText()
        hooks = []
        for norm in model.norms:
            hook = AlignDevicesHook(
                execution_device="cpu", offload=True, weights_map={"weight": norm.weight.detach().clone()}
            )
            add_hook_to_module(norm, hook)
            hooks.append((mocker.spy(hook, "pre_forward"), mocker.spy(hook, "post_forward")))
        public = [norm.forward for norm in model.norms]
        inner = [norm._old_forward for norm in model.norms]
        assert all(norm.weight.device.type == "meta" for norm in model.norms)
        adapter = FusedDecodeRMSNorm(model)
        fused = mocker.spy(torch.nn.functional, "rms_norm")

        prefill = model(input_ids=torch.ones(1, 5, dtype=torch.long))
        assert fused.call_count == 0
        decode = model(input_ids=torch.ones(1, 1, dtype=torch.long))

        assert fused.call_count == 2
        assert all(call.args[2].device.type == "cpu" for call in fused.call_args_list)
        assert prefill.isfinite().all() and decode.isfinite().all()
        assert all(pre.call_count == post.call_count == 2 for pre, post in hooks)
        assert all(norm.weight.device.type == "meta" for norm in model.norms)
        assert [norm.forward for norm in model.norms] == public

        adapter.remove()
        model(input_ids=torch.ones(1, 1, dtype=torch.long))
        assert fused.call_count == 2
        assert [norm._old_forward for norm in model.norms] == inner
        assert [norm.forward for norm in model.norms] == public

    def test_given_accelerate_hook_removed_first_when_adapter_removed_then_dispatcher_is_gone(
        self, mocker: Any
    ) -> None:
        from accelerate.hooks import AlignDevicesHook, add_hook_to_module, remove_hook_from_module

        model = TinyText()
        for norm in model.norms:
            add_hook_to_module(norm, AlignDevicesHook(execution_device="cpu"))
        adapter = FusedDecodeRMSNorm(model)
        dispatchers = [norm._old_forward for norm in model.norms]
        for norm in model.norms:
            remove_hook_from_module(norm)
        assert [norm.forward for norm in model.norms] == dispatchers

        adapter.remove()
        fused = mocker.spy(torch.nn.functional, "rms_norm")
        model(input_ids=torch.ones(1, 1, dtype=torch.long))

        assert fused.call_count == 0
        assert all("_old_forward" not in norm.__dict__ for norm in model.norms)
        assert all(norm.forward not in dispatchers for norm in model.norms)

    def test_given_cpu_resident_norm_when_decoding_then_uses_fused_kernel(self, mocker: Any) -> None:
        model = TinyText()
        FusedDecodeRMSNorm(model)
        fused = mocker.spy(torch.nn.functional, "rms_norm")

        model(input_ids=torch.ones(1, 1, dtype=torch.long))

        assert fused.call_count == 2
        assert all(call.args[0].device.type == "cpu" for call in fused.call_args_list)


class TestServiceConfiguration:
    @pytest.mark.parametrize(
        ("kind", "fused", "dtype", "device_map", "cuda", "recorded"),
        [
            ("qwen3-vl", True, "bfloat16", "auto", True, True),
            ("qwen3-vl", False, "bfloat16", "auto", True, False),
            ("qwen3-vl", True, "float32", "auto", True, False),
            ("qwen3-vl", True, "bfloat16", "cpu", True, False),
            ("qwen3-vl", True, "bfloat16", "auto", False, False),
            ("openai-compat", True, "bfloat16", "auto", True, False),
        ],
    )
    def test_given_fused_option_when_identifying_then_records_only_active_setting(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kind: str,
        fused: bool,
        dtype: str,
        device_map: str,
        cuda: bool,
        recorded: bool,
    ) -> None:
        monkeypatch.setattr(torch.cuda, "is_available", lambda: cuda)
        backend = BackendConfig(kind=kind, fused_decode_rmsnorm=fused, dtype=dtype, device_map=device_map)

        identity = JudgeService(ServiceConfig(backend=backend)).execution_config

        assert ("fused_decode_rmsnorm" in identity) is recorded
        assert "vote_batching" not in identity

    def test_given_defaults_when_configuring_then_vote_batching_on_and_fused_off(self) -> None:
        backend = BackendConfig()

        assert (backend.vote_batching, backend.fused_decode_rmsnorm) == (True, False)
        assert "fused_decode_rmsnorm" not in JudgeService(ServiceConfig(backend=backend)).execution_config

    def test_given_options_when_building_qwen_backend_then_forwards_them(self, mocker: Any) -> None:
        backend = mocker.patch("evaluation.vlm_judge.service.Qwen3VLBackend")

        JudgeService._build_backend(BackendConfig(revision="a" * 40, vote_batching=False, fused_decode_rmsnorm=False))

        assert backend.call_args.kwargs["vote_batching"] is False
        assert backend.call_args.kwargs["fused_decode_rmsnorm"] is False
