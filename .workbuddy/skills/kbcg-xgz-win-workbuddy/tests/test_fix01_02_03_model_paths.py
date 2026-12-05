"""KBCG-FIX-01/02/03 回归：权重落地目录、对齐器 CPU 开关、HF 符号链接默认。

在临时目录验证路径、预拉子进程、设备选择与模块导入顺序，不联网或加载模型权重。
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock


SCRIPTS_WIN = Path(__file__).resolve().parents[1] / "脚本_win"
DEPLOY_DIR = Path(__file__).resolve().parents[1] / "部署"
ASR_FILES = json.loads((DEPLOY_DIR / "环境契约.json").read_text(encoding="utf-8"))["models"]["asr"]["required_files"]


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

    def test_explicit_empty_string_is_not_overwritten(self):
        """r2：真值判断会把显式空串 `""` 误改写成 `1`——必须原样保留。"""
        with mock.patch.dict(os.environ, clean_env(HF_HUB_DISABLE_SYMLINKS=""), clear=True), \
             mock.patch.object(self.module.os, "name", "nt"):
            self.assertFalse(self.module.ensure_windows_no_symlinks())
            self.assertEqual(os.environ["HF_HUB_DISABLE_SYMLINKS"], "")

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

    def test_complete_mirror_beats_existing_hf_snapshot(self):
        self.complete_mirror()
        calls: list = []
        torch, _calls = fake_torch()
        transformers, _model = fake_transformers()
        out = io.StringIO()
        with mock.patch.dict(os.environ, clean_env(**{self.module.ENV_MODEL_DIR: str(self.mirror)}),
                             clear=True), \
             mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers,
                                           "huggingface_hub": self.fake_hub(calls)}), \
             mock.patch.object(self.module, "local_snapshot", return_value="/old/hf/snapshot"), \
             contextlib.redirect_stdout(out):
            aligner = self.module.Qwen3ForcedAligner(device="cpu")
            aligner._ensure_loaded()
        self.assertEqual(calls, [])
        self.assertEqual(aligner._source, str(self.mirror))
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
        torch, _ = fake_torch()
        transformers, _ = fake_transformers()
        with mock.patch.dict(os.environ, clean_env(KBCG_ALIGNER_MODEL_DIR="相对/路径"), clear=True), \
             mock.patch.dict(sys.modules, {"torch": torch, "transformers": transformers}), \
             mock.patch.object(self.module, "local_snapshot", return_value=None), \
             mock.patch.object(self.module, "fetch_snapshot", return_value="hf-cache") as fetch, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            self.module.Qwen3ForcedAligner(device="cpu")._ensure_loaded()
        fetch.assert_called_once_with(self.MODEL, None)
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
            for name in ASR_FILES:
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
        for name in ASR_FILES:
            (dest / name).write_bytes(b"x")
        calls: list = []
        with mock.patch.dict(sys.modules, {"huggingface_hub": self._hub(calls)}), \
             contextlib.redirect_stderr(io.StringIO()):
            got = self.module.fetch_model(self.MODEL, model_root, False)
        self.assertEqual(got, dest)
        self.assertEqual(calls, [])

    def test_zero_byte_required_file_is_rejected_even_after_download(self):
        model_root = self.root / "模型" / "asr"
        dest = model_root / self.MODEL.replace("/", "__")
        dest.mkdir(parents=True)
        for name in ASR_FILES:
            (dest / name).write_bytes(b"x")
        for name in ASR_FILES:
            with self.subTest(name=name):
                (dest / name).write_bytes(b"")
                calls = []
                with mock.patch.dict(sys.modules, {"huggingface_hub": self._hub(calls)}), \
                     contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    self.module.fetch_model(self.MODEL, model_root, False)
                self.assertEqual(len(calls), 1)
                self.assertIn(name, str(error.exception))
                (dest / name).write_bytes(b"x")

    @staticmethod
    def _hub(calls: list):
        def snapshot_download(**kwargs):
            calls.append(kwargs)

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = snapshot_download
        return hub


class R2ModelDirsTests(unittest.TestCase):
    """FIX-01 r2：asr_model_dirs 把「可写下载目录」与「读取候选」分开。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.ws = self.root / "工作区"
        (self.ws / "管线设置").mkdir(parents=True)
        self.models = self.root / "权重根 O'Brien"      # 含撇号：路径健壮性一并覆盖
        self.models.mkdir()
        (self.ws / "管线设置" / "config.local.json").write_text(
            json.dumps({"models_root": str(self.models)}, ensure_ascii=False),
            encoding="utf-8",
        )
        # 在 skill 旧位置复制 model_paths.py（fake_skill 布局）
        self.skill = (self.ws / ".workbuddy" / "skills" / "kbcg-xgz-win-workbuddy")
        (self.skill / "脚本_win").mkdir(parents=True)
        shutil.copy2(SCRIPTS_WIN / "model_paths.py",
                     self.skill / "脚本_win" / "model_paths.py")
        self.module = load_by_path(self.skill / "脚本_win" / "model_paths.py",
                                   "model_paths_r2")

    def test_models_root_gives_download_dir_and_legacy_candidate(self):
        with mock.patch.dict(os.environ, clean_env(), clear=True):
            download_dir, candidates, source = self.module.asr_model_dirs()
        self.assertEqual(download_dir, self.models / "asr")
        self.assertEqual(candidates, [self.models / "asr", self.module.legacy_asr_root()])
        self.assertIn("models_root", source)

    def test_no_models_root_writes_and_reads_legacy(self):
        (self.ws / "管线设置" / "config.local.json").unlink()
        with mock.patch.dict(os.environ, clean_env(), clear=True):
            download_dir, candidates, source = self.module.asr_model_dirs()
        legacy = self.module.legacy_asr_root()
        self.assertEqual(download_dir, legacy)
        self.assertEqual(candidates, [legacy, legacy])
        self.assertIn("既读也写", source)

    def test_explicit_argument_is_both_download_and_only_candidate(self):
        explicit = self.root / "显式 asr 目录"
        with mock.patch.dict(os.environ, clean_env(), clear=True):
            download_dir, candidates, _source = self.module.asr_model_dirs(explicit)
        self.assertEqual(download_dir, explicit)
        self.assertEqual(candidates, [explicit])


class OfflineLegacyWeightsTests(unittest.TestCase):
    """FIX-01 r2 核心场景：新 models_root 为空 + 旧目录有完整权重 + HF_HUB_OFFLINE=1
    —— 必须直接命中旧权重启动，不联网、不把只读旧目录当 local_dir 写。"""

    MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.new_dir = self.root / "新 asr"          # 空：models_root 解析结果
        self.new_dir.mkdir(parents=True)
        self.legacy = self.root / "旧 asr O'Brien"   # 完整权重的只读旧目录
        dest = self.legacy / self.MODEL.replace("/", "__")
        dest.mkdir(parents=True)
        for name in ASR_FILES:
            (dest / name).write_bytes(b"x")
        self.dest = dest
        self.module = load_by_path(SCRIPTS_WIN / "转写_faster_whisper.py",
                                   "transcriber_r2_offline")

    def test_offline_hits_legacy_weights_without_download(self):
        calls: list = []
        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = lambda **kw: calls.append(kw)   # 一旦被调即失败
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=True), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            got = self.module.fetch_model(self.MODEL, self.new_dir, offline=True,
                                          read_candidates=[str(self.new_dir), str(self.legacy)])
        self.assertEqual(got, self.dest)                 # 命中旧目录的权重
        self.assertEqual(calls, [])                      # 零联网/零下载
        self.assertIn("模型已就位", err.getvalue())

    def test_incomplete_new_preprocessor_falls_back_offline(self):
        paths = self.module.model_paths
        new = shutil.copytree(self.dest, self.new_dir / self.dest.name)
        config = new / "preprocessor_config.json"
        hub = SimpleNamespace(snapshot_download=mock.Mock(side_effect=AssertionError("触发了下载")))
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}):
            for state in ("empty", "missing"):
                with self.subTest(state=state):
                    if state == "empty":
                        config.write_bytes(b"")
                    else:
                        config.unlink()
                    self.assertEqual(paths.incomplete_asr_files(new), [config.name])
                    self.assertFalse(paths.is_complete_asr_dir(new))
                    got = self.module.fetch_model(self.MODEL, self.new_dir, offline=True,
                                                  read_candidates=[self.new_dir, self.legacy])
                    self.assertEqual(got, self.dest)
        hub.snapshot_download.assert_not_called()

    def test_vocabulary_pattern_requires_a_nonempty_file(self):
        paths = self.module.model_paths
        vocab = self.dest / "vocabulary.json"
        vocab.unlink()
        # vocabulary.bak 不是 CTranslate2 合法词表，必须被拒绝
        (self.dest / "vocabulary.bak").write_bytes(b"backup")
        self.assertEqual(paths.incomplete_asr_files(self.dest), ["vocabulary.json|vocabulary.txt"])
        self.assertFalse(paths.is_complete_asr_dir(self.dest))
        (self.dest / "vocabulary.txt").write_bytes(b"x")
        self.assertTrue(paths.is_complete_asr_dir(self.dest))
        # 空的 vocabulary.json 与非空 vocabulary.txt 共存时必须拒绝（CT2 优先读 JSON）
        vocab.write_bytes(b"")
        self.assertEqual(paths.incomplete_asr_files(self.dest), ["vocabulary.json"])
        self.assertFalse(paths.is_complete_asr_dir(self.dest))
        vocab.unlink()

    def test_small_model_does_not_require_preprocessor_config(self):
        paths = self.module.model_paths
        small_repo = "Systran/faster-whisper-small"
        dest_small = self.new_dir / small_repo.replace("/", "__")
        dest_small.mkdir(parents=True)
        for name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
            (dest_small / name).write_bytes(b"x")
        self.assertEqual(paths.incomplete_asr_files(dest_small, model_id=small_repo), [])
        self.assertTrue(paths.is_complete_asr_dir(dest_small, model_id=small_repo))
        # large-v3-turbo 仍必须含 preprocessor_config.json
        self.assertEqual(
            paths.incomplete_asr_files(dest_small, model_id=self.MODEL),
            ["preprocessor_config.json"],
        )
        hub = SimpleNamespace(snapshot_download=mock.Mock())
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=False), \
             contextlib.redirect_stderr(io.StringIO()):
            got = self.module.fetch_model(small_repo, self.new_dir, offline=True)
        self.assertEqual(got, dest_small)
        hub.snapshot_download.assert_not_called()

    def test_read_candidates_none_keeps_r1_behavior(self):
        """read_candidates=None → 视为 [model_root]（r1 兼容：新目录有权重即用）。"""
        dest_new = self.new_dir / self.MODEL.replace("/", "__")
        dest_new.mkdir(parents=True)
        for name in ASR_FILES:
            (dest_new / name).write_bytes(b"x")
        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = lambda **kw: None
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=False), \
             contextlib.redirect_stderr(io.StringIO()):
            got = self.module.fetch_model(self.MODEL, self.new_dir, offline=True)
        self.assertEqual(got, dest_new)


class CudaDllOrderTests(unittest.TestCase):
    """FIX-02 r2：DLL 预置必须发生在任何 faster_whisper / ctranslate2 导入之前；
    CUDA 路径缺 cublas64_12.dll 时非零退出（SystemExit），不再「预置成功」式继续。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.module = load_by_path(SCRIPTS_WIN / "转写_faster_whisper.py",
                                   "transcriber_r2_dll")

    def _fake_torch_pkg(self, tmp_site: Path, with_cublas: bool):
        """建一个假 torch 包（spec 可被 importlib.util.find_spec 找到）。"""
        pkg = tmp_site / "torch"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        lib = pkg / "lib"
        lib.mkdir()
        if with_cublas:
            (lib / "cublas64_12.dll").write_bytes(b"MZ")
        return tmp_site

    def test_main_calls_prepare_before_faster_whisper_import(self):
        """main() 源码顺序契约：prepare_cuda_dll_path 行号必须早于 import faster_whisper。"""
        import inspect
        src = inspect.getsource(self.module.main)
        prep = src.index("prepare_cuda_dll_path(")
        imp = src.index("from faster_whisper import WhisperModel")
        self.assertLess(prep, imp, "DLL 预置必须排在 import faster_whisper 之前")
        fetch = src.index("fetch_model(")
        self.assertLess(prep, fetch, "DLL 预置必须排在权重下载之前")

    def test_cuda_missing_cublas_exits_nonzero(self):
        site = self._fake_torch_pkg(self.root / "site1", with_cublas=False)
        sys.modules.pop("torch", None)
        fake_os = SimpleNamespace(
            name="nt", environ=os.environ, pathsep=os.pathsep,
            add_dll_directory=lambda _p: None,
        )
        try:
            with mock.patch.object(self.module, "os", fake_os), \
                 mock.patch.dict(sys.modules, {}), \
                 mock.patch.object(sys, "path", [str(site), *sys.path]):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        self.module.prepare_cuda_dll_path("cuda")
            self.assertNotEqual(ctx.exception.code, 0)
        finally:
            sys.modules.pop("torch", None)

    def test_cuda_with_cublas_prepends_path(self):
        site = self._fake_torch_pkg(self.root / "site2", with_cublas=True)
        sys.modules.pop("torch", None)
        saved_path = os.environ.get("PATH", "")
        fake_os = SimpleNamespace(
            name="nt", environ=os.environ, pathsep=os.pathsep,
            add_dll_directory=lambda _p: None,
        )
        try:
            with mock.patch.object(self.module, "os", fake_os), \
                 mock.patch.dict(sys.modules, {}), \
                 mock.patch.object(sys, "path", [str(site), *sys.path]), \
                 mock.patch.dict(os.environ, {"PATH": saved_path}):
                out = io.StringIO()
                with contextlib.redirect_stderr(out):
                    self.module.prepare_cuda_dll_path("cuda")   # 不抛即通过
                self.assertIn("CUDA DLL 路径已预置", out.getvalue())
        finally:
            os.environ["PATH"] = saved_path
            sys.modules.pop("torch", None)

    def test_cpu_device_skips_dll_prep_entirely(self):
        """--device cpu：判定函数直接返回 False（不预置、不探测，老机器零变化）。"""
        self.assertFalse(self.module._cuda_needs_dll_prep("cpu"))
        self.assertTrue(self.module._cuda_needs_dll_prep("cuda"))
        self.assertTrue(self.module._cuda_needs_dll_prep("auto"))


class BootstrapPrefetchTests(unittest.TestCase):
    """运行真实预拉子进程与参数解析，只在 Hub 下载边界提供小文件或错误。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "模型 O'Brien"
        self.root.mkdir()
        self.module = load_by_path(DEPLOY_DIR / "bootstrap.py", "bootstrap_prefetch")
        self.module.ASSUME_YES = True
        self.models = self.root / "models"
        self.skill = self.root / "skill"
        self.mirror = self.root / "对齐器快照"
        env = mock.patch.dict(os.environ, clean_env(
            PYTHONPATH=str(self.root),
            HF_HUB_OFFLINE="1",
            KBCG_MODELS_ROOT=str(self.models),
            KBCG_ALIGNER_MODEL_DIR=str(self.mirror),
        ), clear=True)
        env.start()
        self.addCleanup(env.stop)
        skill_root = mock.patch.object(self.module.model_paths, "skill_root", return_value=self.skill)
        skill_root.start()
        self.addCleanup(skill_root.stop)

    def step(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.step_models(False, Path(sys.executable), None)
        return out.getvalue()

    def write_asr(self, base):
        dest = self.module.model_paths.local_dir_for(self.module.ASR_REPO_ID, base)
        dest.mkdir(parents=True)
        for name in ASR_FILES:
            (dest / name).write_bytes(b"x")
        return dest

    def test_first_downloads_use_real_cli_and_report_aligner_snapshot(self):
        (self.root / "huggingface_hub.py").write_text(
            "from pathlib import Path\n"
            "def snapshot_download(*, repo_id, local_dir, **kwargs):\n"
            "    dest = Path(local_dir)\n"
            "    dest.mkdir(parents=True)\n"
            "    names = ['config.json', 'tokenizer.json']\n"
            "    if repo_id.startswith('Qwen/'):\n"
            "        names.extend(['model.safetensors', 'processor_config.json'])\n"
            "    else:\n"
            "        names.extend(['model.bin', 'vocabulary.json', 'preprocessor_config.json'])\n"
            "    for name in names:\n"
            "        (dest / name).write_bytes(b'x')\n", encoding="utf-8")
        out = self.step()
        self.assertEqual(self.module.FAILURES, [], out)
        self.assertIn(f"对齐器模型就位：{self.mirror}", out)
        self.assertTrue((self.mirror / "model.safetensors").is_file())
        dest = self.module.model_paths.local_dir_for(self.module.ASR_REPO_ID, self.models / "asr")
        self.assertTrue((dest / "model.bin").is_file())

    def test_download_error_is_blocking_only_for_explicit_aligner_directory(self):
        self.write_asr(self.models / "asr")
        (self.root / "huggingface_hub.py").write_text(
            "def snapshot_download(**kwargs):\n"
            "    raise OSError('injected Hub download failure')\n", encoding="utf-8")
        out = self.step()
        self.assertEqual(len(self.module.FAILURES), 1, out)
        self.assertIn("injected Hub download failure", out)
        self.assertIn(str(self.mirror), self.module.FAILURES[0])
        self.assertNotIn("对齐器模型就位", out)

        self.module.FAILURES.clear()
        del os.environ["KBCG_ALIGNER_MODEL_DIR"]
        out = self.step()
        self.assertEqual(self.module.FAILURES, [], out)
        self.assertIn("不阻塞", out)

    def test_relative_aligner_dir_is_ignored_when_launching_prefetch(self):
        self.write_asr(self.models / "asr")
        os.environ["KBCG_ALIGNER_MODEL_DIR"] = "相对/路径"
        with mock.patch.object(self.module, "run_capture", return_value=(0, "SNAPSHOT=hf-cache")) as run, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            out = self.step()
        run.assert_called_once()
        self.assertNotIn("--download-dir", run.call_args.args[0])
        self.assertIn("必须是绝对路径", err.getvalue())
        self.assertIn("对齐器模型就位：hf-cache", out)

    def test_dry_run_cache_miss_starts_no_children(self):
        self.module.DRY_RUN = True
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("启动了子进程")):
            out = self.step()
        self.assertIn("将下载 ASR", out)
        self.assertIn("--kind aligner", out)
        self.assertFalse(self.models.exists())
        self.assertFalse(self.mirror.exists())

    def test_partial_new_asr_cache_is_skipped_in_favor_of_legacy(self):
        new = self.write_asr(self.models / "asr")
        (new / "config.json").unlink()
        legacy = self.write_asr(self.skill / "模型" / "asr")
        self.module.DRY_RUN = True
        out = self.step()
        self.assertIn(f"ASR 模型已就位：{legacy}", out)
        self.assertNotIn(f"ASR 模型已就位：{new}", out)
        self.assertNotIn("将下载 ASR", out)


class PrefetchWeightsToolTests(unittest.TestCase):
    """FIX-01/03 r2：预取工具本身——argv 传参、两类权重口径。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.module = load_by_path(DEPLOY_DIR / "prefetch_weights.py",
                                   "prefetch_r2")

    def test_asr_requires_download_dir(self):
        with self.assertRaises(SystemExit):
            self.module.main(["--repo", "large-v3-turbo", "--kind", "asr"])

    def test_asr_argv_paths_flow_into_fetch_model(self):
        download_dir = self.root / "下载 asr O'Brien"
        partial = download_dir / "a__b"
        partial.mkdir(parents=True)
        (partial / "model.bin").write_bytes(b"x")
        (partial / "tokenizer.json").write_bytes(b"x")
        legacy = self.root / "旧目录"
        dest = legacy / "a__b"
        dest.mkdir(parents=True)
        for name in ASR_FILES:
            (dest / name).write_bytes(b"x")
        hub = SimpleNamespace(snapshot_download=mock.Mock(side_effect=AssertionError("触发了下载")))
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module, "fetch_asr", wraps=self.module.fetch_asr) as fetch, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            rc = self.module.main(["--repo", "a/b", "--offline", "--download-dir", str(download_dir),
                                   "--read-candidate", str(download_dir), "--read-candidate", str(legacy)])
        self.assertEqual(rc, 0)
        fetch.assert_called_once_with("a/b", download_dir, [download_dir, legacy], True)
        self.assertEqual(out.getvalue().strip(), f"Fetched: {dest}")
        hub.snapshot_download.assert_not_called()

    def test_aligner_none_snapshot_hard_fails(self):
        fake_aligner = SimpleNamespace(fetch_snapshot=lambda repo, dl, offline=False: None)
        with mock.patch.dict(sys.modules, {"aligner_win": fake_aligner}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=False):
            with self.assertRaises(SystemExit):
                self.module.main(["--repo", "Q/x", "--kind", "aligner",
                                  "--download-dir", str(self.root / "实体目录")])

    def test_aligner_offline_flag_forwards_local_files_only(self):
        seen: list = []

        def fake_fetch(repo, dl, offline=False):
            seen.append((repo, dl, offline))
            return None

        fake_aligner = SimpleNamespace(fetch_snapshot=fake_fetch)
        with mock.patch.dict(sys.modules, {"aligner_win": fake_aligner}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=False):
            with self.assertRaises(SystemExit):
                self.module.main(["--repo", "Q/x", "--kind", "aligner", "--offline"])
        self.assertEqual(seen, [("Q/x", None, True)])

        # 端到端验证 aligner_win.fetch_snapshot(offline=True) 传 local_files_only=True
        aligner_mod = load_by_path(SCRIPTS_WIN / "aligner_win.py", "aligner_win_offline_test")
        dl_calls: list = []

        def snapshot_download(**kwargs):
            dl_calls.append(kwargs)
            raise RuntimeError("offline miss")

        hub = SimpleNamespace(snapshot_download=snapshot_download)
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(aligner_mod, "local_snapshot", return_value=None):
            got = aligner_mod.fetch_snapshot("Q/x", None, offline=True)
        self.assertIsNone(got)
        self.assertEqual(dl_calls, [{"repo_id": "Q/x", "local_files_only": True}])


class HubImportOrderTests(unittest.TestCase):
    """FIX-03 r2：三个入口模块的导入时序——ensure_windows_no_symlinks 必须
    出现在任何 transformers / huggingface_hub / faster_whisper 导入之前。"""

    def _assert_order(self, path: Path, marker_call: str):
        """只看**真实代码行**：跳过文档字符串/注释里的提及（以 from/import 开头）。"""
        import re
        src = path.read_text(encoding="utf-8")
        call = src.index(marker_call)
        first_import = len(src)
        for m in re.finditer(r'^[ \t]*(?:from (?:transformers|huggingface_hub|faster_whisper)'
                             r'|import (?:transformers|huggingface_hub|faster_whisper))',
                             src, re.M):
            first_import = min(first_import, m.start())
        self.assertLess(call, first_import,
                        f"{path.name}: {marker_call} 必须早于任何 Hub/Transformers 导入")

    def test_transcriber_sets_env_before_any_hub_import(self):
        self._assert_order(SCRIPTS_WIN / "转写_faster_whisper.py",
                           "model_paths.ensure_windows_no_symlinks()")

    def test_aligner_sets_env_before_any_hub_import(self):
        # 用新进程记录真实包首次导入时的环境，并检查 Hub 固化的值。
        probe = """
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
import model_paths
model_paths.os = SimpleNamespace(name='nt', environ=os.environ)
watched = {'transformers', 'huggingface_hub'}
seen = {}
class ImportProbe:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in watched:
            seen[fullname] = os.environ.get('HF_HUB_DISABLE_SYMLINKS')
        return None

assert watched.isdisjoint(sys.modules)
sys.meta_path.insert(0, ImportProbe())
import aligner_win
assert os.environ.get('HF_HUB_DISABLE_SYMLINKS') == sys.argv[2]
import transformers
from huggingface_hub import constants
assert seen == dict.fromkeys(watched, sys.argv[2]), seen
assert constants.HF_HUB_DISABLE_SYMLINKS is (sys.argv[2] == '1')
"""
        for explicit, expected in ((None, "1"), ("0", "0"), ("", "")):
            with self.subTest(explicit=explicit):
                env = clean_env()
                if explicit is not None:
                    env["HF_HUB_DISABLE_SYMLINKS"] = explicit
                result = subprocess.run(
                    [sys.executable, "-c", probe, str(SCRIPTS_WIN), expected],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_bootstrap_sets_env_before_any_hub_import(self):
        self._assert_order(DEPLOY_DIR / "bootstrap.py",
                           "model_paths.ensure_windows_no_symlinks()")

    def test_prefetch_sets_env_before_any_hub_import(self):
        self._assert_order(DEPLOY_DIR / "prefetch_weights.py",
                           "model_paths.ensure_windows_no_symlinks()")


class FetchSnapshotHardFailTests(unittest.TestCase):
    """FIX-03 r2：显式 local_dir 不完整 → 硬失败；未显式 → 保持 r1 回退语义。"""

    MODEL = "Qwen/Qwen3-ForcedAligner-0.6B-hf"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.mirror = self.root / "对齐器 实体 O'Brien"
        self.module = load_by_path(SCRIPTS_WIN / "aligner_win.py",
                                   "aligner_r2_hardfail")

    def _hub(self, calls, *, complete_after_download: bool):
        def snapshot_download(**kwargs):
            calls.append(kwargs)
            if complete_after_download:
                self.mirror.mkdir(parents=True, exist_ok=True)
                for name in self.module._REQUIRED_SNAPSHOT_FILES:
                    (self.mirror / name).write_bytes(b"x")

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = snapshot_download
        return hub

    def test_incomplete_mirror_after_download_raises(self):
        calls: list = []
        with mock.patch.dict(sys.modules,
                             {"huggingface_hub": self._hub(calls, complete_after_download=False)}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=False):
            with self.assertRaisesRegex(RuntimeError, "不完整"):
                self.module.fetch_snapshot(self.MODEL, self.mirror)

    def test_zero_byte_file_after_download_raises(self):
        calls: list = []
        mirror = self.mirror
        mirror.mkdir(parents=True)
        for name in self.module._REQUIRED_SNAPSHOT_FILES:
            (mirror / name).write_bytes(b"" if name == "model.safetensors" else b"x")

        def snapshot_download(**kwargs):
            calls.append(kwargs)

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = snapshot_download
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=False):
            with self.assertRaisesRegex(RuntimeError, "不完整"):
                self.module.fetch_snapshot(self.MODEL, mirror)

    def test_download_exception_with_local_dir_raises(self):
        def boom(**kwargs):
            raise OSError("disk full")

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = boom
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=False):
            with self.assertRaisesRegex(RuntimeError, "硬失败|不可用"):
                self.module.fetch_snapshot(self.MODEL, self.mirror)

    def test_download_exception_without_local_dir_still_returns_none(self):
        """未显式给 local_dir（老 HF 缓存路径）：保持 r1 回退语义，不硬失败。"""
        def boom(**kwargs):
            raise OSError("network down")

        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = boom
        err = io.StringIO()
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
             mock.patch.object(self.module.model_paths, "ensure_windows_no_symlinks",
                               return_value=False), \
             contextlib.redirect_stderr(err):
            got = self.module.fetch_snapshot(self.MODEL)
        self.assertIsNone(got)
        self.assertIn("回退", err.getvalue())


if __name__ == "__main__":
    unittest.main()
