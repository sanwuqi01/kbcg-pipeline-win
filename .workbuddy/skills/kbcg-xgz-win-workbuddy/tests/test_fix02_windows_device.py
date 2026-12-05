"""Windows ASR 入口及导入顺序回归；临时包代替 GPU 和第三方依赖。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "脚本_win" / "转写_faster_whisper.py"


class WindowsDeviceEntryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.site = self.root / "site"
        self.site.mkdir()
        self.media = self.root / "clip.wav"
        self.media.write_bytes(b"RIFF")
        self.model_root = self.root / "models"
        self.model = self.model_root / "test__model"
        self.model.mkdir(parents=True)
        for name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.json",
                     "preprocessor_config.json"):
            (self.model / name).write_bytes(b"complete")
        self.output = self.root / "output"
        self.log = self.root / "imports.log"
        self._make_dependencies()
        self.runner = self.root / "run_windows_entry.py"
        self.runner.write_text(
            """import importlib.util
import os
import sys
from types import SimpleNamespace

script = sys.argv[1]
spec = importlib.util.spec_from_file_location("transcriber_windows_entry", script)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

def add_dll_directory(path):
    with open(os.environ["KBCG_TEST_IMPORT_LOG"], "a", encoding="utf-8") as log:
        log.write("dll:" + path + "\\n")
    return object()

# Only simulate the Windows API boundary; all ASR entry logic stays real.
module.os = SimpleNamespace(name="nt", environ=os.environ, pathsep=os.pathsep,
                            add_dll_directory=add_dll_directory)
sys.argv = [script, *sys.argv[2:]]
raise SystemExit(module.main())
""",
            encoding="utf-8",
        )

    def _package(self, name: str, source: str) -> Path:
        directory = self.site / name
        directory.mkdir()
        (directory / "__init__.py").write_text(source, encoding="utf-8")
        return directory

    def _make_dependencies(self):
        self._package("huggingface_hub", """import os
with open(os.environ["KBCG_TEST_IMPORT_LOG"], "a", encoding="utf-8") as log:
    log.write("hub\\n")
def snapshot_download(**kwargs):
    raise AssertionError("complete local model must not download")
""")
        self._package("ctranslate2", """import os
expected = os.environ.get("KBCG_TEST_EXPECT_DLL")
if expected and os.environ.get("PATH", "").split(os.pathsep)[0] != expected:
    raise RuntimeError("ctranslate2 imported before CUDA DLL path preparation")
with open(os.environ["KBCG_TEST_IMPORT_LOG"], "a", encoding="utf-8") as log:
    log.write("ctranslate2\\n")
""")
        faster = self._package("faster_whisper", """import os
from types import SimpleNamespace
import ctranslate2

class WhisperModel:
    def __init__(self, path, *, device, compute_type):
        with open(os.environ["KBCG_TEST_IMPORT_LOG"], "a", encoding="utf-8") as log:
            log.write("model:" + device + ":" + compute_type + "\\n")

    def transcribe(self, media, **kwargs):
        return [], SimpleNamespace(language="zh", duration=1.0)
""")
        (faster / "utils.py").write_text(
            '_MODELS = {"large-v3-turbo": "test/model"}\n', encoding="utf-8"
        )

    def add_torch(self, *, cublas: bool, cuda: bool) -> Path:
        package = self._package("torch", f"""import os
from types import SimpleNamespace
with open(os.environ["KBCG_TEST_IMPORT_LOG"], "a", encoding="utf-8") as log:
    log.write("torch\\n")
cuda = SimpleNamespace(is_available=lambda: {cuda})
""")
        lib = package / "lib"
        lib.mkdir()
        if cublas:
            (lib / "cublas64_12.dll").write_bytes(b"MZ")
        return lib

    def run_entry(self, device: str, *, expected_dll: Path | None = None,
                  extra_path: Path | None = None, cwd: Path | None = None):
        env = os.environ.copy()
        env.update({
            "PYTHONPATH": os.pathsep.join((str(self.site), str(SCRIPT.parent))),
            "PYTHONIOENCODING": "utf-8",
            "KBCG_TEST_IMPORT_LOG": str(self.log),
        })
        if extra_path is not None:
            env["PATH"] = str(extra_path) + os.pathsep + env.get("PATH", "")
        if expected_dll is not None:
            env["KBCG_TEST_EXPECT_DLL"] = str(expected_dll)
        else:
            env.pop("KBCG_TEST_EXPECT_DLL", None)
        return subprocess.run(
            [sys.executable, "-S", str(self.runner), str(SCRIPT), str(self.media),
             "--outdir", str(self.output), "--model-root", str(self.model_root),
             "--offline", "--device", device],
            env=env, cwd=str(cwd) if cwd is not None else None,
            capture_output=True, text=True, encoding="utf-8", check=False,
        )

    def events(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def output_device(self):
        payload = json.loads((self.output / "clip_words.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["windows_port"]["model_path"], str(self.model))
        return payload["windows_port"]["device"], payload["windows_port"]["compute_type"]

    def test_explicit_cuda_without_torch_stops_before_fetch(self):
        result = self.run_entry("cuda")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("没有 torch", result.stderr)
        self.assertEqual(self.events(), [])

    def test_explicit_cuda_without_cublas_stops_before_fetch(self):
        self.add_torch(cublas=False, cuda=False)
        result = self.run_entry("cuda")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("cublas64_12.dll", result.stderr)
        self.assertEqual(self.events(), [])

    def test_auto_on_cpu_only_windows_warns_and_uses_cpu(self):
        self.add_torch(cublas=False, cuda=False)
        result = self.run_entry("auto")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cublas64_12.dll", result.stderr)
        self.assertIn("auto 改用 CPU", result.stderr)
        self.assertEqual(self.output_device(), ("cpu", "int8"))
        self.assertEqual(self.events(), ["hub", "ctranslate2", "model:cpu:int8"])

    def test_auto_without_torch_warns_and_uses_cpu(self):
        result = self.run_entry("auto")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("没有 torch", result.stderr)
        self.assertEqual(self.output_device(), ("cpu", "int8"))
        self.assertEqual(self.events(), ["hub", "ctranslate2", "model:cpu:int8"])

    def test_auto_prepares_dll_before_backend_import_and_uses_cuda(self):
        lib = self.add_torch(cublas=True, cuda=True)
        result = self.run_entry("auto", expected_dll=lib)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output_device(), ("cuda", "int8_float16"))
        self.assertEqual(self.events(),
                         [f"dll:{lib}", "hub", "ctranslate2", "torch",
                          "model:cuda:int8_float16"])

    def test_explicit_cuda_with_cpu_torch_uses_cublas_from_path(self):
        self.add_torch(cublas=False, cuda=False)
        cuda_bin = self.root / "cuda_toolkit_bin"
        cuda_bin.mkdir()
        (cuda_bin / "cublas64_12.dll").write_bytes(b"MZ")
        result = self.run_entry("cuda", expected_dll=cuda_bin, extra_path=cuda_bin)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("已由 PATH 提供", result.stderr)
        self.assertEqual(self.output_device(), ("cuda", "int8_float16"))
        self.assertEqual(self.events(),
                         [f"dll:{cuda_bin}", "hub", "ctranslate2",
                          "model:cuda:int8_float16"])

    def test_explicit_cuda_with_relative_path_entry_resolves_for_add_dll_directory(self):
        self.add_torch(cublas=False, cuda=False)
        cuda_bin = self.root / "rel_cuda_bin"
        cuda_bin.mkdir()
        (cuda_bin / "cublas64_12.dll").write_bytes(b"MZ")
        rel_entry = Path("rel_cuda_bin")
        self.assertFalse(rel_entry.is_absolute())
        result = self.run_entry("cuda", expected_dll=cuda_bin.resolve(),
                                extra_path=rel_entry, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output_device(), ("cuda", "int8_float16"))
        self.assertEqual(self.events(),
                         [f"dll:{cuda_bin.resolve()}", "hub", "ctranslate2",
                          "model:cuda:int8_float16"])

    def test_explicit_cpu_skips_torch_and_dll_prep(self):
        result = self.run_entry("cpu")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output_device(), ("cpu", "int8"))
        self.assertEqual(self.events(), ["hub", "ctranslate2", "model:cpu:int8"])


if __name__ == "__main__":
    unittest.main()
