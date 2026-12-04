"""KBCG-FIX-01/02/03 回归：权重落地目录、对齐器 CPU 开关、HF 符号链接默认。

不联网、不加载真模型、不依赖 cwd —— 全部用临时目录与假的 torch / transformers /
huggingface_hub，只验证分辨率与参数传递。
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock


SCRIPTS_WIN = Path(__file__).resolve().parents[1] / "脚本_win"


def load_by_path(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def clean_env(**extra) -> dict[str, str]:
    """去掉 KBCG_* 与 HF 相关变量，避免宿主机环境污染断言。"""
    drop = ("KBCG_", "HF_HUB_DISABLE_SYMLINKS", "HF_HUB_OFFLINE", "HF_HOME")
    values = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
    values.update(extra)
    return values


class ModelRootResolutionTests(unittest.TestCase):
    """FIX-01：模块目录（commit sha）变了，models_root 命中不变；旧位置只读回退。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name).resolve() / "工作区 带空格"
        (self.ws / "管线设置").mkdir(parents=True)
        self.models = self.ws / "模型"
        self.models.mkdir()
        self.write_config(self.models)

    def write_config(self, models_root) -> None:
        (self.ws / "管线设置" / "config.local.json").write_text(
            json.dumps({"workspace_root": str(self.ws), "models_root": str(models_root)},
                       ensure_ascii=False),
            encoding="utf-8",
        )

    def fake_skill(self, sha: str):
        """在 <ws>/.workbench/modules/kbcg/<sha>/... 下复制一份 model_paths.py。"""
        skill = (self.ws / ".workbench" / "modules" / "kbcg" / sha
                 / ".workbuddy" / "skills" / "kbcg-xgz-win-workbuddy")
        (skill / "脚本_win").mkdir(parents=True)
        target = skill / "脚本_win" / "model_paths.py"
        shutil.copy2(SCRIPTS_WIN / "model_paths.py", target)
        return target

    def load(self, sha: str):
        return load_by_path(self.fake_skill(sha), f"model_paths_{sha}")

    def test_models_root_survives_module_sha_change(self):
        roots, sources = [], []
        for sha in ("2d8754cfd720ddcd4b048d330a59ed4290b49d0e",
                    "c9be008e61f7f08fc64167029e8ca0f8a7126ebd"):
            module = self.load(sha)
            with mock.patch.dict(os.environ, clean_env(), clear=True):
                root, source = module.asr_model_root()
            roots.append(root)
            sources.append(source)
        self.assertEqual(roots[0], self.models / "asr")
        self.assertEqual(roots[0], roots[1])          # 换 sha 目录不影响命中
        for source in sources:
            self.assertIn("models_root", source)

    def test_legacy_skill_path_is_readonly_fallback(self):
        (self.ws / "管线设置" / "config.local.json").unlink()
        module = self.load("aaaa")
        with mock.patch.dict(os.environ, clean_env(), clear=True):
            root, source = module.asr_model_root()
        self.assertEqual(root, module.legacy_asr_root())
        self.assertEqual(root.parts[-2:], ("模型", "asr"))
        self.assertIn("只读回退", source)

    def test_explicit_argument_beats_env_and_config(self):
        module = self.load("bbbb")
        explicit = Path(self.tmp.name).resolve() / "显式 目录"
        env_root = Path(self.tmp.name).resolve() / "环境 目录"
        with mock.patch.dict(os.environ, clean_env(**{module.ENV_MODELS_ROOT: str(env_root)}),
                             clear=True):
            # 显式参数是「权重目录本身」（老 --model-root 语义），不再套一层 asr
            self.assertEqual(module.asr_model_root(explicit)[0], explicit)
            self.assertEqual(module.asr_model_root()[0], env_root / "asr")

    def test_broken_config_falls_back_and_says_so(self):
        (self.ws / "管线设置" / "config.local.json").write_text("{", encoding="utf-8")
        module = self.load("cccc")
        err = io.StringIO()
        with mock.patch.dict(os.environ, clean_env(), clear=True), \
             contextlib.redirect_stderr(err):
            root, _source = module.asr_model_root()
        self.assertEqual(root, module.legacy_asr_root())
        self.assertIn("按未配置处理", err.getvalue())

    def test_env_config_local_missing_file_fails_loudly(self):
        module = self.load("dddd")
        missing = Path(self.tmp.name).resolve() / "不存在.json"
        with mock.patch.dict(os.environ, clean_env(**{module.ENV_CONFIG_LOCAL: str(missing)}),
                             clear=True):
            with self.assertRaises(SystemExit):
                module.find_config_local()

    def test_local_dir_naming_matches_fetch_model(self):
        module = self.load("eeee")
        base = Path(self.tmp.name).resolve() / "模型" / "asr"
        self.assertEqual(module.local_dir_for("a/b", base), base / "a__b")


class WindowsSymlinkDefaultTests(unittest.TestCase):
    """FIX-03：Windows 默认禁用 HF 符号链接，显式值不覆盖。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.module = load_by_path(SCRIPTS_WIN / "model_paths.py", "model_paths_fix03")

    def test_windows_default_injects_once(self):
        with mock.patch.dict(os.environ, clean_env(), clear=True), \
             mock.patch.object(self.module.os, "name", "nt"):
            self.assertTrue(self.module.ensure_windows_no_symlinks())
            self.assertEqual(os.environ["HF_HUB_DISABLE_SYMLINKS"], "1")
            self.assertFalse(self.module.ensure_windows_no_symlinks())   # 幂等

    def test_explicit_value_is_not_overwritten(self):
        with mock.patch.dict(os.environ, clean_env(HF_HUB_DISABLE_SYMLINKS="0"), clear=True), \
             mock.patch.object(self.module.os, "name", "nt"):
            self.assertFalse(self.module.ensure_windows_no_symlinks())
            self.assertEqual(os.environ["HF_HUB_DISABLE_SYMLINKS"], "0")

    def test_non_windows_is_untouched(self):
        with mock.patch.dict(os.environ, clean_env(), clear=True), \
             mock.patch.object(self.module.os, "name", "posix"):
            self.assertFalse(self.module.ensure_windows_no_symlinks())
            self.assertNotIn("HF_HUB_DISABLE_SYMLINKS", os.environ)


def fake_torch(*, cuda_probe=None):
    """最小 torch 替身；cuda_probe 用于证明「有没有探测 CUDA」。"""
    calls: list[str] = []

    def default_available():
        calls.append("probe")
        return False

    torch = SimpleNamespace(
        cuda=SimpleNamespace(is_available=cuda_probe or default_available),
        float32="fp32", float16="fp16", bfloat16="bf16",
    )
    return torch, calls


def fake_transformers(dtype_seen: list | None = None):
    model = SimpleNamespace(to=lambda device: model, eval=lambda: None)

    def from_pretrained(source, dtype=None):
        if dtype_seen is not None:
            dtype_seen.append((source, dtype))
        return model

    transformers = ModuleType("transformers")
    transformers.AutoProcessor = SimpleNamespace(
        from_pretrained=lambda source: SimpleNamespace(feature_extractor=None)
    )
    transformers.AutoModelForTokenClassification = SimpleNamespace(from_pretrained=from_pretrained)
    return transformers, model


class AlignerDeviceSwitchTests(unittest.TestCase):
    """FIX-02：KBCG_ALIGNER_DEVICE=cpu 直接跳过 CUDA 探测；显式参数永远优先。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.module = load_by_path(SCRIPTS_WIN / "aligner_win.py", "aligner_win_fix02")

    def test_env_cpu_skips_cuda_probe_entirely(self):
        def boom():
            raise AssertionError("KBCG_ALIGNER_DEVICE=cpu 时不应探测 CUDA")

        torch, _calls = fake_torch(cuda_probe=boom)
        transformers, _model = fake_transformers()
        out = io.StringIO()
        with mock.patch.dict(os.environ, clean_env(**{self.module.ENV_DEVICE: "cpu"}), clear=True), \
             mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(self.module, "local_snapshot", return_value="cached"), \
             contextlib.redirect_stdout(out):
            aligner = self.module.Qwen3ForcedAligner()
            aligner._ensure_loaded()
        self.assertEqual(aligner.device, "cpu")
        self.assertEqual(aligner._dtype, "fp32")
        self.assertIn(f"{self.module.ENV_DEVICE}=cpu，已跳过 CUDA 探测", out.getvalue())
        self.assertEqual(len(out.getvalue().splitlines()), 2)   # 钉死提示 + 本地快照提示

    def test_explicit_device_argument_wins_over_env(self):
        with mock.patch.dict(os.environ, clean_env(**{self.module.ENV_DEVICE: "cpu"}), clear=True):
            aligner = self.module.Qwen3ForcedAligner(device="cuda")
        self.assertEqual(aligner._device, "cuda")
        self.assertFalse(aligner._device_pinned_by_env)

    def test_unknown_env_value_warns_and_keeps_auto(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, clean_env(**{self.module.ENV_DEVICE: "cuda:1"}), clear=True), \
             contextlib.redirect_stderr(err):
            aligner = self.module.Qwen3ForcedAligner()
        self.assertIsNone(aligner._device)
        self.assertFalse(aligner._device_pinned_by_env)
        self.assertIn("不受支持", err.getvalue())

    def test_env_unset_keeps_kbcg01_auto_probe(self):
        torch, calls = fake_torch()
        with mock.patch.dict(os.environ, clean_env(), clear=True):
            aligner = self.module.Qwen3ForcedAligner()
        self.assertIsNone(aligner._device)
        self.assertEqual(self.module._select_device(torch, aligner._device)[0], "cpu")
        self.assertEqual(calls, ["probe"])                       # 仍然探测，只是这台假机不可用


class AlignerSnapshotDownloadTests(unittest.TestCase):
    """FIX-03：给了实体目录就走 local_dir 复制；没给仍落 HF 缓存；离线语义不变。"""

    MODEL = "Qwen/Qwen3-ForcedAligner-0.6B-hf"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.mirror = self.root / "对齐器 实体目录"
        self.module = load_by_path(SCRIPTS_WIN / "aligner_win.py", "aligner_win_snapshot")

    def complete_mirror(self) -> None:
        self.mirror.mkdir(parents=True, exist_ok=True)
        for name in self.module._REQUIRED_SNAPSHOT_FILES:
            (self.mirror / name).write_bytes(b"x")

    def fake_hub(self, calls: list):
        def snapshot_download(**kwargs):
            calls.append(kwargs)

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = snapshot_download
        return hub

    def test_local_dir_mirror_is_used_for_first_download(self):
        calls: list = []

        def snapshot_download(**kwargs):
            calls.append(kwargs)
            self.complete_mirror()

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = snapshot_download
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=True) as symlinks:
            got = self.module.fetch_snapshot(self.MODEL, self.mirror)
        symlinks.assert_called_once()
        self.assertEqual(got, str(self.mirror))
        self.assertEqual(calls[0]["local_dir"], str(self.mirror))
        self.assertEqual(calls[0]["repo_id"], self.MODEL)

    def test_without_mirror_download_stays_in_hf_cache(self):
        calls: list = []
        with mock.patch.dict(sys.modules, {"huggingface_hub": self.fake_hub(calls)}), \
             mock.patch.object(self.module, "local_snapshot", return_value="cached-snapshot"):
            got = self.module.fetch_snapshot(self.MODEL)
        self.assertEqual(got, "cached-snapshot")
        self.assertNotIn("local_dir", calls[0])

    def test_complete_mirror_is_preferred_without_download(self):
        self.complete_mirror()
        calls: list = []
        torch, _calls = fake_torch()
        transformers, _model = fake_transformers()
        out = io.StringIO()
        with mock.patch.dict(os.environ, clean_env(**{self.module.ENV_MODEL_DIR: str(self.mirror)}),
                             clear=True), \
             mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers,
                                           "huggingface_hub": self.fake_hub(calls)}), \
             mock.patch.object(self.module, "local_snapshot", return_value=None), \
             contextlib.redirect_stdout(out):
            aligner = self.module.Qwen3ForcedAligner(device="cpu")
            aligner._ensure_loaded()
        self.assertEqual(calls, [])                             # 零下载
        self.assertIn(str(self.mirror), out.getvalue())

    def test_offline_without_any_snapshot_still_raises(self):
        torch, _calls = fake_torch()
        transformers, _model = fake_transformers()
        with mock.patch.dict(os.environ, clean_env(HF_HUB_OFFLINE="1"), clear=True), \
             mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(self.module, "local_snapshot", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "HF_HUB_OFFLINE=1"):
                self.module.Qwen3ForcedAligner(device="cpu")._ensure_loaded()

    def test_relative_mirror_is_ignored_with_warning(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, clean_env(**{self.module.ENV_MODEL_DIR: "相对/路径"}),
                             clear=True), contextlib.redirect_stderr(err):
            self.assertIsNone(self.module._mirror_dir())
        self.assertIn("必须是绝对路径", err.getvalue())


class TranscriberModelRootTests(unittest.TestCase):
    """FIX-01/03：转写侧同样走 model_paths，且首次下载用 local_dir + 禁符号链接。"""

    MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.module = load_by_path(SCRIPTS_WIN / "转写_faster_whisper.py",
                                   "transcriber_fix01")

    def test_default_root_follows_models_root_env(self):
        with mock.patch.dict(os.environ,
                             clean_env(**{self.module.model_paths.ENV_MODELS_ROOT: str(self.root)}),
                             clear=True):
            root, source = self.module.model_paths.asr_model_root()
        self.assertEqual(root, self.root / "asr")
        self.assertIn("KBCG_MODELS_ROOT", source)

    def test_fetch_model_writes_实体_copy_under_model_root(self):
        model_root = self.root / "模型" / "asr"
        calls: list = []
        dest = model_root / self.MODEL.replace("/", "__")

        def snapshot_download(**kwargs):
            calls.append(kwargs)
            dest.mkdir(parents=True, exist_ok=True)
            for name in ("config.json", "model.bin", "tokenizer.json"):
                (dest / name).write_bytes(b"x")

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = snapshot_download
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=True) as symlinks, \
             contextlib.redirect_stderr(io.StringIO()):
            got = self.module.fetch_model(self.MODEL, model_root, False)
        symlinks.assert_called_once()
        self.assertEqual(got, dest)
        self.assertEqual(calls[0]["local_dir"], str(dest))

    def test_existing_model_is_reused_without_download(self):
        model_root = self.root / "模型" / "asr"
        dest = model_root / self.MODEL.replace("/", "__")
        dest.mkdir(parents=True)
        for name in ("config.json", "model.bin", "tokenizer.json"):
            (dest / name).write_bytes(b"x")
        calls: list = []
        with mock.patch.dict(sys.modules, {"huggingface_hub": self._hub(calls)}), \
             contextlib.redirect_stderr(io.StringIO()):
            got = self.module.fetch_model(self.MODEL, model_root, False)
        self.assertEqual(got, dest)
        self.assertEqual(calls, [])

    def test_zero_byte_model_is_rejected(self):
        model_root = self.root / "模型" / "asr"
        dest = model_root / self.MODEL.replace("/", "__")
        dest.mkdir(parents=True)
        for name in ("config.json", "model.bin", "tokenizer.json"):
            (dest / name).write_bytes(b"" if name == "model.bin" else b"x")
        calls: list = []
        with mock.patch.dict(sys.modules, {"huggingface_hub": self._hub(calls)}), \
             contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.module.fetch_model(self.MODEL, model_root, False)

    @staticmethod
    def _hub(calls: list):
        def snapshot_download(**kwargs):
            calls.append(kwargs)

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = snapshot_download
        return hub


if __name__ == "__main__":
    unittest.main()
