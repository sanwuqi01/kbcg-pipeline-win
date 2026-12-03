"""从 p1a2 的正常入口复现静音区错锚，只替换声学模型。"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import wave
from importlib.util import find_spec
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "脚本" / "p1a2_对齐词轴.py"


class PostVadEndpointTest(unittest.TestCase):
    def run_case(self, blocks, words, drop, aligned_start, aligned_end, windows_import=False,
                 disable_auto_anchor=False):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            wav = work / "_vad16k.wav"
            with wave.open(str(wav), "wb") as audio:
                audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                audio.writeframes(bytes(2 * 16000 * 2))

            digest = hashlib.sha256(wav.read_bytes()).hexdigest()
            stat = wav.stat()
            cache = {"wav_sha256": digest, "source": {
                "path": str(wav), "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                "sha256_head64m": digest,
            }}
            track = {
                "audio_cache": cache, "voice_blocks": blocks,
                "words": [{"t": t, "ws": ws, "we": we, "vs": ws, "ve": we}
                          for t, ws, we in words],
            }
            for name, data in (("_vad16k.meta", cache), ("word_track", track),
                               ("keep", {"drop": drop}), ("config", {"proxy": str(wav)})):
                (work / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
            fake_aligner = (
                "from types import SimpleNamespace\n"
                "class ForcedAligner:\n"
                "    def align(self, audio, text, language):\n"
                "        chars = text.split()\n"
                f"        step = ({aligned_end} - {aligned_start}) / len(chars)\n"
                f"        return [SimpleNamespace(text=c, start_time={aligned_start} + i * step,\n"
                f"                                end_time={aligned_start} + (i + 1) * step)\n"
                "                for i, c in enumerate(chars)]\n"
                "Qwen3ForcedAligner = ForcedAligner\n"
            )
            (work / "_fake_aligner.py").write_text(fake_aligner, encoding="utf-8")
            (work / "mlx_qwen3_asr.py").write_text(
                "raise ImportError('force Windows branch')\n" if windows_import else
                "from _fake_aligner import ForcedAligner\n", encoding="utf-8",
            )
            if windows_import:
                (work / "sitecustomize.py").write_text(
                    "import sys, _fake_aligner\n"
                    "sys.modules['aligner_win'] = _fake_aligner\n", encoding="utf-8",
                )
            cmd = [sys.executable, str(SCRIPT), str(work)]
            if disable_auto_anchor:
                cmd.append("--no-auto-anchor")
            result = subprocess.run(
                cmd, capture_output=True,
                text=True, encoding="utf-8", env=dict(os.environ, PYTHONPATH=str(work), PYTHONUTF8="1"),
            )
            self.assertNotEqual(result.returncode, 0)
            line = result.stderr.splitlines()[-1]
            self.assertEqual(json.loads((work / "word_track.json").read_text()), track)
            return line

    @unittest.skipUnless(find_spec("numpy"), "p1a2 解码 WAV 需要 numpy")
    def test_head_clamped_out_of_silence(self):
        line = self.run_case([[0, 0.1], [1, 2]], [("好", 0.2, 2)], [], 0, 1.8,
                             disable_auto_anchor=True)
        for field in ("AssertionError", "VAD 钳制后端点偏移过大", "0.65s",
                      "词[0]「好」", "whisper ws 0.200", "0.100–1.000 静音区",
                      "距下一 VAD 块起点 +0.800s", "钳制后 [1.000, 2.000]",
                      "旧/新词长 1.800/1.000s", "任务边界外已删 无紧贴任务边界的 drop"):
            self.assertIn(field, line)

    @unittest.skipUnless(find_spec("numpy"), "p1a2 解码 WAV 需要 numpy")
    def test_head_evidence_on_windows_import_branch(self):
        line = self.run_case([[0, 0.1], [1, 2]],
                             [("好", 0, 0.1), ("好", 0.2, 2)], [[0, 0]], 0, 1.8,
                             windows_import=True, disable_auto_anchor=True)
        for field in ("词[1]「好」", "旧/新词长 1.800/1.000s",
                      "任务边界外已删 前词[0-0]「好」[0.000, 0.100]",
                      "近重复词 词[0]「好」[0.000, 0.100](drop)"):
            self.assertIn(field, line)

    @unittest.skipUnless(find_spec("numpy"), "p1a2 解码 WAV 需要 numpy")
    def test_tail_old_we_in_vad_gap(self):
        line = self.run_case([[0, 0.8], [1.8, 2.2]], [("好", 0.2, 1.6)], [], 0, 1.4)
        for field in ("旧 we 落在 0.800–1.800 静音区内", "旧/新词长 1.400/0.600s",
                      "任务边界外已删 无紧贴任务边界的 drop",
                      "近重复词 邻近 12 词及边界 drop 区间无同词"):
            self.assertIn(field, line)

    @unittest.skipUnless(find_spec("numpy"), "p1a2 解码 WAV 需要 numpy")
    def test_tail_stretched_word_next_to_dropped_hesitation(self):
        line = self.run_case([[0, 3]], [("好", 0.2, 2), ("呃", 2, 2.4)], [[1, 1]], 0, 0.3)
        for field in ("旧 we 落在 VAD 块 [0.000, 3.000] 内", "旧/新词长 1.800/0.300s",
                      "任务边界外已删 后词[1-1]「呃」[2.000, 2.400]"):
            self.assertIn(field, line)

    @unittest.skipUnless(find_spec("numpy"), "p1a2 解码 WAV 需要 numpy")
    def test_tail_near_repeated_take(self):
        dropped = [("好" if j == 16 else "啊啊", 0.1 + j * .02, 0.12 + j * .02)
                   for j in range(30)]
        line = self.run_case([[0, 2]], dropped + [("好", 1, 1.9)], [[0, 29]], 0, 0.1)
        for field in ("任务边界外已删 前词[0-29]", "近重复词 词[16]「好」",
                      "词[30]「好」", "旧/新词长 0.900/0.100s"):
            self.assertIn(field, line)

    @unittest.skipUnless(find_spec("numpy"), "p1a2 解码 WAV 需要 numpy")
    def test_split_drop_words_distinguish_repeated_reading(self):
        for first, expected in (("今", "词[1-2]「今天」[0.200, 0.600](drop)"),
                                ("昨", "邻近 12 词及边界 drop 区间无同词")):
            with self.subTest(first=first):
                words = [("啊", 0, 0.2), (first, 0.2, 0.4), ("天", 0.4, 0.6),
                         ("呃", 0.6, 0.8), ("今天", 1, 1.9)]
                line = self.run_case([[0, 2]], words, [[0, 3]], 0, 0.1)
                self.assertIn("VAD 钳制后端点偏移过大", line)
                self.assertEqual(line.split("近重复词 ")[-1], expected)
