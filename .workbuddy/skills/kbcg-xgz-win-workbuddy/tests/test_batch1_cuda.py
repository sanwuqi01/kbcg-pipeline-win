"""CUDA 设备预检不依赖真实 GPU 或模型权重。"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock


path = Path(__file__).resolve().parents[1] / "脚本_win" / "aligner_win.py"
spec = importlib.util.spec_from_file_location("aligner_win_cuda_test", path)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name] = module
with mock.patch.dict(sys.modules, {"numpy": ModuleType("numpy")}):
    spec.loader.exec_module(module)


def fake_torch(archs, *, fail_probe=False, capability=(12, 0), index=0):
    calls = []

    def ones(*args, **kwargs):
        calls.append("probe")
        if fail_probe:
            raise RuntimeError("no kernel image is available")
        return 1

    cuda = SimpleNamespace(
        is_available=lambda: True,
        current_device=lambda: index,
        get_device_name=lambda index: "RTX test",
        get_device_capability=lambda index: capability,
        get_arch_list=lambda: archs,
        synchronize=lambda index: calls.append("sync"),
    )
    return SimpleNamespace(cuda=cuda, ones=ones), calls


def fake_aligner_backend(*, fail_load=None, fail_construct=None,
                         fail_forward=None, fail_decode=None):
    torch, calls = fake_torch(["sm_120"])
    torch.float32, torch.float16, torch.bfloat16 = "fp32", "fp16", "bf16"
    torch.inference_mode = contextlib.nullcontext
    created = []

    class Inputs(dict):
        def to(self, device, dtype):
            calls.append(("inputs", device, dtype))
            return self

    class Model:
        config = SimpleNamespace(timestamp_token_id=7)

        def __init__(self):
            self.device = None

        def to(self, device):
            calls.append(("model", device))
            if device.startswith("cuda") and fail_load:
                raise fail_load
            self.device = device
            return self

        def eval(self):
            return self

        def __call__(self, **inputs):
            calls.append(("forward", self.device))
            if self.device.startswith("cuda") and fail_forward:
                raise fail_forward
            return SimpleNamespace(logits="logits")

    def from_pretrained(source, dtype):
        calls.append(("load", source, dtype))
        if dtype != "fp32" and fail_construct:
            raise fail_construct
        model = Model()
        created.append(model)
        return model

    def decode(**kwargs):
        calls.append(("decode", created[-1].device))
        if created[-1].device.startswith("cuda") and fail_decode:
            raise fail_decode
        return [[dict(text="字", start_time=0.1, end_time=0.2)]]

    processor = SimpleNamespace(
        feature_extractor=None,
        prepare_forced_aligner_inputs=lambda **kwargs: (
            calls.append("prepare") or Inputs(input_ids="ids"), ["字"]
        ),
        decode_forced_alignment=decode,
    )
    transformers = ModuleType("transformers")
    transformers.AutoProcessor = SimpleNamespace(from_pretrained=lambda source: processor)
    transformers.AutoModelForTokenClassification = SimpleNamespace(from_pretrained=from_pretrained)
    return torch, transformers, calls, created


class CudaSelectionTests(unittest.TestCase):
    def test_unsupported_sm_falls_back_before_kernel(self):
        torch, calls = fake_torch(["sm_80", "sm_90"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(module._select_device(torch, None), ("cpu", True, "device=RTX test · capability=sm_120"))
        self.assertEqual(calls, [])
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertIn("RTX test · capability=sm_120 · reason=PyTorch 构建最高支持 sm_90，无可用 PTX", output.getvalue())

    def test_kernel_failure_falls_back(self):
        torch, calls = fake_torch(["sm_120"], fail_probe=True)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(module._select_device(torch, "cuda"), ("cpu", True, "device=RTX test · capability=sm_120"))
        self.assertEqual(calls, ["probe"])
        self.assertIn("CUDA kernel 冒烟失败：RuntimeError", output.getvalue())

    def test_compatible_gpu_runs_kernel(self):
        torch, calls = fake_torch(["sm_120"])
        self.assertEqual(module._select_device(torch, None), ("cuda:0", False, "device=RTX test · capability=sm_120"))
        self.assertEqual(calls, ["probe", "sync"])

    def test_same_generation_minor_is_probed(self):
        torch, calls = fake_torch(["sm_90"], capability=(9, 1))
        self.assertEqual(module._select_device(torch, None), ("cuda:0", False, "device=RTX test · capability=sm_91"))
        self.assertEqual(calls, ["probe", "sync"])

    def test_ptx_forward_compatibility_is_probed(self):
        torch, calls = fake_torch(["sm_90", "compute_90"])
        self.assertEqual(module._select_device(torch, None), ("cuda:0", False, "device=RTX test · capability=sm_120"))
        self.assertEqual(calls, ["probe", "sync"])

    def test_unavailable_explicit_cuda_logs_once(self):
        torch, _ = fake_torch([])
        torch.cuda.is_available = lambda: False
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(module._select_device(torch, "cuda"), ("cpu", True, "device=unknown · capability=unknown"))
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertIn("device=unknown · capability=unknown · reason=CUDA 不可用", output.getvalue())

    def test_availability_error_falls_back(self):
        torch, _ = fake_torch([])
        def broken():
            raise RuntimeError("driver failed\nretry")
        torch.cuda.is_available = broken
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(module._select_device(torch, None), ("cpu", True, "device=unknown · capability=unknown"))
        self.assertEqual(len(output.getvalue().splitlines()), 1)

    def test_programming_error_is_not_swallowed(self):
        torch, _ = fake_torch(["sm_120"])
        torch.ones = lambda *args, **kwargs: 1 / 0
        with self.assertRaises(ZeroDivisionError):
            module._select_device(torch, None)
        with self.assertRaises(ValueError):
            module._select_device(torch, "cuda:bad")

    def test_dtype_preserved_on_explicit_cpu_but_reset_on_cuda_fallback(self):
        torch, _ = fake_torch(["sm_90"])
        torch.float32, torch.float16, torch.bfloat16 = "fp32", "fp16", "bf16"
        loaded = []
        model = SimpleNamespace(to=lambda device: model, eval=lambda: None)
        transformer = ModuleType("transformers")
        transformer.AutoProcessor = SimpleNamespace(
            from_pretrained=lambda source: SimpleNamespace(feature_extractor=None)
        )
        transformer.AutoModelForTokenClassification = SimpleNamespace(
            from_pretrained=lambda source, dtype: (loaded.append(dtype), model)[1]
        )
        with mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformer}), \
             mock.patch.object(module, "local_snapshot", return_value="cached"):
            cpu = module.Qwen3ForcedAligner(device="cpu", dtype="custom")
            cpu._ensure_loaded()
            self.assertEqual((cpu.device, cpu._dtype), ("cpu", "custom"))
            cuda = module.Qwen3ForcedAligner(device="cuda", dtype="fp16")
            cuda._ensure_loaded()
            self.assertEqual((cuda.device, cuda._dtype), ("cpu", "fp32"))
        self.assertEqual(loaded, ["custom", "fp32"])

    def test_auto_cuda_uses_current_device_for_dtype(self):
        torch, calls = fake_torch(["sm_75"], capability=(7, 5), index=1)
        self.assertEqual(module._select_device(torch, None), ("cuda:1", False, "device=RTX test · capability=sm_75"))
        self.assertEqual(calls, ["probe", "sync"])

    def test_model_transfer_kernel_error_reloads_cpu_weights(self):
        torch, transformers, calls, created = fake_aligner_backend(
            fail_load=RuntimeError("CUDA error: no kernel image is available\nfor execution")
        )
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(module, "local_snapshot", return_value="cached"), \
             contextlib.redirect_stdout(output):
            aligner = module.Qwen3ForcedAligner(device="cuda", dtype="fp16")
            aligner._ensure_loaded()
        self.assertEqual((aligner.device, aligner._dtype), ("cpu", "fp32"))
        self.assertEqual([call for call in calls if call[0] == "load"],
                         [("load", "cached", "fp16"), ("load", "cached", "fp32")])
        self.assertIs(aligner._model, created[1])
        self.assertIn("stage=模型加载 · device=RTX test · capability=sm_120 · reason=",
                      output.getvalue().splitlines()[-1])
        self.assertEqual(len(output.getvalue().splitlines()), 2)

    def test_model_construction_kernel_error_reloads_cpu_weights(self):
        torch, transformers, calls, created = fake_aligner_backend(
            fail_construct=RuntimeError("CUDA error: no kernel image is available\nfor execution")
        )
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(module, "local_snapshot", return_value="cached"), \
             contextlib.redirect_stdout(output):
            aligner = module.Qwen3ForcedAligner(device="cuda", dtype="fp16")
            aligner._ensure_loaded()
        self.assertEqual((aligner.device, aligner._dtype), ("cpu", "fp32"))
        self.assertEqual([call for call in calls if call[0] == "load"],
                         [("load", "cached", "fp16"), ("load", "cached", "fp32")])
        self.assertIs(aligner._model, created[0])
        self.assertEqual(len(output.getvalue().splitlines()), 2)
        self.assertIn("stage=模型加载 · device=RTX test · capability=sm_120 · reason=",
                      output.getvalue().splitlines()[-1])

    def test_forward_kernel_error_rebuilds_model_and_inputs_on_cpu(self):
        torch, transformers, calls, created = fake_aligner_backend(
            fail_forward=RuntimeError("CUDA error: no kernel image is available\nfor execution")
        )
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(module, "local_snapshot", return_value="cached"), \
             mock.patch.object(module.np, "ndarray", type("Array", (), {}), create=True), \
             contextlib.redirect_stdout(output):
            aligner = module.Qwen3ForcedAligner(device="cuda")
            result = aligner.align("audio", "字")
        self.assertEqual((result[0].text, result[0].start_time, result[0].end_time), ("字", 0.1, 0.2))
        self.assertEqual((aligner.device, aligner._dtype), ("cpu", "fp32"))
        self.assertIs(aligner._model, created[1])
        self.assertEqual([call for call in calls if call == "prepare"], ["prepare", "prepare"])
        self.assertEqual([call for call in calls if isinstance(call, tuple) and call[0] == "forward"],
                         [("forward", "cuda:0"), ("forward", "cpu")])
        self.assertEqual(len(output.getvalue().splitlines()), 2)
        self.assertIn("stage=对齐 · device=RTX test · capability=sm_120 · reason=",
                      output.getvalue().splitlines()[-1])
        self.assertIn("no kernel image is available for execution", output.getvalue())
        self.assertEqual(calls.count("sync"), 1)

    def test_decode_kernel_error_retries_entire_alignment_on_cpu(self):
        torch, transformers, calls, created = fake_aligner_backend(
            fail_decode=RuntimeError("CUDA error: no kernel image is available")
        )
        with mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(module, "local_snapshot", return_value="cached"), \
             mock.patch.object(module.np, "ndarray", type("Array", (), {}), create=True):
            aligner = module.Qwen3ForcedAligner(device="cuda")
            result = aligner.align("audio", "字")
        self.assertEqual(result[0].text, "字")
        self.assertEqual([call for call in calls if isinstance(call, tuple) and call[0] == "decode"],
                         [("decode", "cuda:0"), ("decode", "cpu")])
        self.assertEqual([call for call in calls if call == "prepare"], ["prepare", "prepare"])

    def test_non_kernel_forward_error_is_not_retried(self):
        torch, transformers, calls, created = fake_aligner_backend(
            fail_forward=RuntimeError("CUDA out of memory")
        )
        with mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(module, "local_snapshot", return_value="cached"), \
             mock.patch.object(module.np, "ndarray", type("Array", (), {}), create=True):
            aligner = module.Qwen3ForcedAligner(device="cuda")
            with self.assertRaisesRegex(RuntimeError, "out of memory"):
                aligner.align("audio", "字")
        self.assertEqual(len(created), 1)

    def test_non_kernel_load_error_is_not_retried(self):
        torch, transformers, calls, created = fake_aligner_backend(
            fail_load=ValueError("broken model")
        )
        with mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(module, "local_snapshot", return_value="cached"):
            with self.assertRaisesRegex(ValueError, "broken model"):
                module.Qwen3ForcedAligner(device="cuda")._ensure_loaded()
        self.assertEqual(len(created), 1)


if __name__ == "__main__":
    unittest.main()
