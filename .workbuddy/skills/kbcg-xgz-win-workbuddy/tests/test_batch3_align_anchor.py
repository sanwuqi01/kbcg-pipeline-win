"""p1a2 的首保留词 VAD 锚点：真实入口、假对齐器、无模型下载。"""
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


@unittest.skipUnless(find_spec("numpy"), "p1a2 解码 WAV 需要 numpy")
class FirstWordAnchorTest(unittest.TestCase):
    def run_case(self, *, blocks, words, disable=False, history=None, drop=None,
                 start_delay=0.0, end_limit=1.2, fail_first=False, alignment=None, duration=3):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            wav = work / "_vad16k.wav"
            with wave.open(str(wav), "wb") as audio:
                audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                audio.writeframes(bytes(2 * 16000 * duration))
            digest = hashlib.sha256(wav.read_bytes()).hexdigest()
            stat = wav.stat()
            source = {"path": str(wav), "bytes": stat.st_size,
                      "mtime_ns": stat.st_mtime_ns, "sha256_head64m": digest}
            cache = {"wav_sha256": digest, "source": source}
            track = {"audio_cache": cache, "voice_blocks": blocks, "words": words}
            if history is not None:
                track["anchor_corrections"] = history
            for name, data in (("_vad16k.meta", cache), ("word_track", track),
                               ("keep", {"drop": drop or []}), ("config", {"proxy": str(wav)})):
                (work / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
            # 默认每个任务只含一个字；双保留词用显式字级时间模拟共同后移。
            if alignment is None:
                response = (
                    f"        end = min(len(audio) / 16000, {end_limit})\n"
                    f"        got = '错' if {fail_first} and self.calls == 1 else text.strip()\n"
                    f"        return [SimpleNamespace(text=got, start_time={start_delay}, end_time=end)]\n"
                )
            else:
                if isinstance(alignment, list):
                    alignment = {"".join(t for t, _, _ in alignment): alignment}
                response = (
                    f"        timings = {alignment!r}\n"
                    "        key = text.replace(' ', '')\n"
                    "        rows = timings.get((key, round(len(audio) / 16000, 3)), timings[key])\n"
                    "        return [SimpleNamespace(text=t, start_time=s, end_time=e) "
                    "for t, s, e in rows]\n"
                )
            (work / "mlx_qwen3_asr.py").write_text(
                "from types import SimpleNamespace\n"
                "class ForcedAligner:\n"
                "    def align(self, audio, text, language):\n"
                "        self.calls = getattr(self, 'calls', 0) + 1\n"
                + response,
                encoding="utf-8",
            )
            cmd = [sys.executable, str(SCRIPT), str(work)]
            if disable:
                cmd.append("--no-auto-anchor")
            result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                    env=dict(os.environ, PYTHONPATH=str(work), PYTHONUTF8="1"))
            actual = json.loads((work / "word_track.json").read_text(encoding="utf-8"))
            return result, actual, track

    def test_silence_anchor_and_history(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        older = {"word_index": 99, "text": "旧", "old_ws": 0.0,
                 "new_ws": 0.1, "reason": "earlier", "source": "p1a2_auto_vad"}
        result, track, _ = self.run_case(blocks=[[0, 0.1], [1, 2]], words=[word],
                                         history=[older])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0.200→锚点 1.000s · 实际起音 1.000s", result.stdout)
        self.assertEqual(track["words"][0]["ws"], 1.0)
        self.assertEqual(track["words"][0]["vs"], 1.0)
        self.assertEqual(track["words"][0]["char_times"][0]["s"], 1.0)
        self.assertEqual(track["anchor_corrections"][0], older)
        self.assertEqual(track["anchor_corrections"][1], {
            "word_index": 0, "text": "好", "old_ws": 0.2, "new_ws": 1.0,
            "reason": "silence_vad_start", "source": "p1a2_auto_vad", "final_ws": 1.0,
        })

    def test_no_auto_anchor_preserves_old_failure_and_file(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        result, actual, original = self.run_case(blocks=[[0, 0.1], [1, 2]],
                                                  words=[word], disable=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("VAD 钳制后端点偏移过大", result.stderr)
        self.assertEqual(actual, original)

    def test_normal_non_silent_first_word_has_no_anchor(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        result, track, _ = self.run_case(blocks=[[0, 2]], words=[word])
        disabled_result, disabled_track, _ = self.run_case(
            blocks=[[0, 2]], words=[word], disable=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(disabled_result.returncode, 0, disabled_result.stderr)
        self.assertEqual(track["words"][0]["ws"], 0.2)
        self.assertNotIn("anchor_corrections", track)
        self.assertNotIn("VAD 首词回正", result.stdout)
        # 两个独立临时目录的 audio_cache 路径/mtime 不同；其余整份词轴相等。
        track.pop("audio_cache")
        disabled_track.pop("audio_cache")
        self.assertEqual(track, disabled_track)

    def test_anchor_preserves_later_vad_block_in_same_job(self):
        words = [
            {"t": "好", "ws": 0.2, "we": 0.9, "vs": 0.2, "ve": 0.9},
            {"t": "继续", "ws": 2.1, "we": 2.6, "vs": 2.1, "ve": 2.6},
        ]
        head = [("好", 0.25, 0.48)]
        case = dict(blocks=[[0.4, 1.0], [2.1, 2.8]], words=words, alignment={
            "好": head, "好继续": head + [("继", 1.95, 2.05), ("续", 2.08, 2.25)],
        })
        disabled, baseline, _ = self.run_case(**case, disable=True)
        enabled, corrected, _ = self.run_case(**case)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertIn("VAD 首词回正:", enabled.stdout)
        self.assertEqual(corrected["anchor_corrections"][0]["final_ws"], 0.65)
        self.assertEqual(baseline["words"][1]["ws"], 2.150)
        self.assertEqual(baseline["words"][1]["we"], 2.450)
        for field in ("ws", "we", "char_times"):
            with self.subTest(field=field):
                self.assertEqual(corrected["words"][1][field], baseline["words"][1][field])

    def test_following_whisper_start_before_block_end_preserves_every_char(self):
        words = [
            {"t": "好", "ws": 0.2, "we": 0.9, "vs": 0.2, "ve": 0.9},
            {"t": "继续", "ws": 0.980, "we": 1.7, "vs": 0.980, "ve": 1.7},
        ]
        head = [("好", 0.25, 0.48)]
        case = dict(words=words, blocks=[[0.4, 1.000], [1.2, 1.8]], alignment={
            "好": head, "好继续": head + [("继", 1.0, 1.12), ("续", 1.16, 1.30)],
        })
        disabled, baseline, _ = self.run_case(**case, disable=True)
        enabled, corrected, _ = self.run_case(**case)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(corrected["anchor_corrections"][0]["final_ws"], 0.65)
        later = baseline["words"][1]
        self.assertEqual((later["ws"], later["we"]), (1.200, 1.500))
        self.assertEqual(later["char_times"], [
            {"c": "继", "s": 1.200, "e": 1.320}, {"c": "续", "s": 1.360, "e": 1.500},
        ])
        self.assertEqual(corrected["words"][1], later)

    def test_single_word_anchor_preserves_global_retry_and_later_job(self):
        case = dict(duration=130, blocks=[[89.9, 90.79], [90.81, 92]], drop=[[1, 1]], words=[
            {"t": "好", "ws": 89.7, "we": 90.9, "vs": 89.7, "ve": 90.9},
            {"t": "嗯", "ws": 90.70, "we": 90.74, "vs": 90.70, "ve": 90.74},
            {"t": "咱", "ws": 90.75, "we": 91.2, "vs": 90.75, "ve": 91.2},
            {"t": "走", "ws": 91.4, "we": 91.65, "vs": 91.4, "ve": 91.65},
        ], alignment={
            ("好", 1.2): [("好", 0.55, 0.75)],  # 原始 240s 窗的单词任务触发缩窗
            "好": [("好", 0.15, 0.65)],
            "咱走": [("咱", 0.1, 0.25), ("走", 0.60, 0.80)],
        })
        disabled, baseline, _ = self.run_case(**case, disable=True)
        enabled, corrected, _ = self.run_case(**case)
        for result in (disabled, enabled):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("缩窗 120s 重试", result.stdout)
        self.assertEqual(corrected["anchor_corrections"][0]["final_ws"], 90.05)
        later = baseline["words"][2]
        self.assertEqual((later["ws"], later["we"]), (90.900, 91.050))
        self.assertEqual(corrected["words"][2:], baseline["words"][2:])

    def test_anchor_moves_intervening_comma_to_corrected_tail(self):
        case = dict(blocks=[[0.4, 1.0], [1.2, 1.8]], words=[
            {"t": "好", "ws": 0.2, "we": 0.9, "vs": 0.2, "ve": 0.9},
            {"t": "，", "ws": 0.68, "we": 0.68, "vs": 0.68, "ve": 0.68},
            {"t": "继续", "ws": 1.2, "we": 1.7, "vs": 1.2, "ve": 1.7},
        ], alignment={
            "好继续": [("好", 0.25, 0.48), ("继", 1.0, 1.12), ("续", 1.16, 1.30)],
            "好": [("好", 0.25, 0.48)],
        })
        disabled, baseline, _ = self.run_case(**case, disable=True)
        enabled, corrected, _ = self.run_case(**case)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        head, comma, later = corrected["words"]
        self.assertEqual((head["ws"], head["we"]), (0.650, 0.880))
        self.assertEqual(baseline["words"][1]["ws"], 0.680)
        self.assertEqual([comma[k] for k in ("ws", "we", "vs", "ve")], [0.880] * 4)
        self.assertEqual((comma["t"], comma["char_times"]), ("，", []))
        self.assertEqual(later, baseline["words"][2])

    def test_comma_preserves_following_spoken_and_drop_bounds(self):
        words = [
            {"t": "好", "ws": 0.2, "we": 1.7, "vs": 0.2, "ve": 1.7},
            {"t": "，", "ws": 0.68, "we": 0.68, "vs": 0.68, "ve": 0.68},
            {"t": "嗯", "ws": 1.15, "we": 2.1, "vs": 1.15, "ve": 2.1},
        ]
        for drop, onset, end, error in (
            ([], 0.1, 0.261, "词尾 1.261 与后词重叠"),
            ([[2, 2]], 0.1, 0.151, "词尾 1.151 与后词重叠"),
            ([[2, 2]], 0.15, 0.15, "安全起音范围 [1.000, 1.150)"),
        ):
            with self.subTest(drop=drop, onset=onset):
                result, actual, original = self.run_case(
                    words=words, blocks=[[1.0, 2.5]], drop=drop, alignment={
                        "好嗯": [("好", 0.1, 0.25), ("嗯", 1.06, 1.9)],
                        "好": [("好", onset, end)],
                    })
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertEqual(actual, original)

    def test_single_word_retry_validates_anchored_median(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        for delay in (0.5, 0.5004):
            with self.subTest(delay=delay):
                result, actual, original = self.run_case(
                    words=[word], blocks=[[1.0, 2.0]], alignment={
                        ("好", 1.8): [("好", 0.8, 1.8)],
                        "好": [("好", delay, 1.0)],
                    })
                self.assertIn("缩窗 120s 重试", result.stdout)
                if delay == 0.5:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(actual["words"][0]["ws"], 1.5)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("单词回正后 ws 中位偏移", result.stderr)
                    self.assertEqual(actual, original)

    def test_three_word_job_keeps_full_window_median(self):
        words = [
            {"t": "好", "ws": 0.2, "we": 0.9, "vs": 0.2, "ve": 0.9},
            {"t": "咱", "ws": 1.2, "we": 1.7, "vs": 1.2, "ve": 1.7},
            {"t": "走", "ws": 1.8, "we": 2.6, "vs": 1.8, "ve": 2.6},
        ]
        case = dict(words=words, blocks=[[0.4, 1.0], [1.2, 2.6]], alignment={
            "好咱走": [("好", 0.20, 0.38), ("咱", 1.25, 1.45), ("走", 2.15, 2.35)],
            "好": [("好", 0.18, 0.35)],
        })
        disabled, baseline, _ = self.run_case(**case, disable=True)
        enabled, corrected, _ = self.run_case(**case)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        shifts_ms = [round(1000 * (w["ws"] - old["ws"]))
                     for w, old in zip(baseline["words"], words)]
        self.assertEqual(shifts_ms, [200, 250, 550])
        for result in (disabled, enabled):
            self.assertIn("词[0-2] 3 字 · ws 中位移 250ms", result.stdout)
            self.assertNotIn("缩窗", result.stdout)
        self.assertEqual(corrected["anchor_corrections"][0]["final_ws"], 0.58)
        self.assertEqual(corrected["words"][1:], baseline["words"][1:])

    def test_audited_anchor_does_not_mask_true_later_onset(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        result, track, _ = self.run_case(blocks=[[0, 0.1], [1, 2]],
                                         words=[word], start_delay=0.1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(track["anchor_corrections"][0]["new_ws"], 1.0)
        self.assertEqual(track["anchor_corrections"][0]["final_ws"], 1.1)
        self.assertEqual(track["words"][0]["ws"], 1.1)
        self.assertEqual(track["words"][0]["char_times"][0]["s"], 1.1)

    def test_anchor_cannot_pass_following_drop_original_start(self):
        head = {"t": "好", "ws": 0.2, "we": 1.7, "vs": 0.2, "ve": 1.7}
        following = {"t": "嗯", "ws": 1.15, "we": 2.1, "vs": 1.15, "ve": 2.1}
        result, actual, original = self.run_case(
            blocks=[[0, 0.1], [1, 2]], words=[head, following], drop=[[1, 1]],
            start_delay=0.32, end_limit=0.34)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("VAD 首词回正越界", result.stderr)
        self.assertIn("安全起音范围 [1.000, 1.150)", result.stderr)
        self.assertEqual(actual, original)

    def test_anchor_cannot_equal_following_drop_original_start(self):
        head = {"t": "好", "ws": 0.2, "we": 1.7, "vs": 0.2, "ve": 1.7}
        following = {"t": "嗯", "ws": 1.15, "we": 2.1, "vs": 1.15, "ve": 2.1}
        result, actual, original = self.run_case(
            blocks=[[0, 0.1], [1, 2]], words=[head, following], drop=[[1, 1]],
            start_delay=0.15, end_limit=0.34, history=[{"reason": "prior_correction"}])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("VAD 首词回正越界", result.stderr)
        self.assertIn("最终起音 1.150，安全起音范围 [1.000, 1.150)", result.stderr)
        self.assertEqual(actual, original)

    def test_anchor_can_end_before_following_drop(self):
        head = {"t": "好", "ws": 0.2, "we": 1.7, "vs": 0.2, "ve": 1.7}
        following = {"t": "嗯", "ws": 1.15, "we": 2.1, "vs": 1.15, "ve": 2.1}
        result, track, _ = self.run_case(
            blocks=[[0, 0.1], [1, 2]], words=[head, following], drop=[[1, 1]],
            end_limit=0.1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(track["words"][0]["we"], 1.1)
        self.assertEqual(track["words"][1]["ws"], 1.15)
        self.assertEqual(track["anchor_corrections"][0]["final_ws"], 1.0)
        overlapping, actual, original = self.run_case(
            blocks=[[0, 0.1], [1, 2]], words=[head, following], drop=[[1, 1]],
            end_limit=0.151)
        self.assertNotEqual(overlapping.returncode, 0)
        self.assertIn("词尾 1.151 与后词重叠", overlapping.stderr)
        self.assertEqual(actual, original)

    def test_anchor_tail_may_pass_next_kept_words_original_start(self):
        head = {"t": "好", "ws": 0.2, "we": 1.7, "vs": 0.2, "ve": 1.7}
        following = {"t": "嗯", "ws": 1.15, "we": 2.1, "vs": 1.15, "ve": 2.1}
        result, track, _ = self.run_case(
            blocks=[[0, 0.1], [1, 2.5]], words=[head, following],
            alignment={"好": [("好", 0.1, 0.25)],
                       "好嗯": [("好", 0.1, 0.25), ("嗯", 1.06, 1.9)]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(track["words"][0]["we"], 1.25)
        self.assertEqual(track["words"][1]["ws"], 1.26)
        self.assertEqual(track["anchor_corrections"][0]["final_ws"], 1.1)

    def test_anchor_cannot_land_in_later_vad_block(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        result, actual, original = self.run_case(
            blocks=[[0, 0.1], [1, 1.2], [1.3, 2]], words=[word],
            start_delay=0.32, end_limit=0.5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("VAD 首词回正越界", result.stderr)
        self.assertEqual(actual, original)

    def test_anchor_cannot_start_at_target_block_end(self):
        word = {"t": "好", "ws": 0.2, "we": 1.7, "vs": 0.2, "ve": 1.7}
        result, actual, original = self.run_case(
            blocks=[[0, 0.1], [1, 1.2]], words=[word],
            start_delay=0.2, end_limit=0.2)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("目标块尾 1.200 不含", result.stderr)
        self.assertEqual(actual, original)

    def test_anchor_rounds_into_target_block(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        result, track, _ = self.run_case(
            blocks=[[0, 0.1], [1.0004, 2]], words=[word])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(track["anchor_corrections"][0]["new_ws"], 1.001)
        self.assertEqual(track["words"][0]["ws"], 1.001)

    def test_orphan_weak_uses_p1a_voice_start(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 1.0, "ve": 2.0,
                "orphan": True, "weak": True}
        prior = {"t": "呃", "ws": 0.0, "we": 0.3, "vs": 0.0, "ve": 0.3}
        result, track, _ = self.run_case(blocks=[[0, 0.3], [1, 2]],
                                         words=[prior, word], drop=[[0, 0]])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(track["anchor_corrections"][0]["reason"], "orphan_weak_vad_start")
        self.assertEqual(track["words"][1]["ws"], 1.0)

    def test_nearest_vad_block_cannot_be_skipped(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        result, actual, original = self.run_case(blocks=[[0, 0.1], [0.25, 0.3], [1, 2]],
                                                  words=[word])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(actual, original)

    def test_preceding_drop_rejects_same_overlap_with_or_without_comma(self):
        prior = {"t": "嗯", "ws": 0.0, "we": 1.25, "vs": 0.0, "ve": 1.25}
        comma = {"t": "，", "ws": 0.18, "we": 0.18, "vs": 0.18, "ve": 0.18}
        head = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        for middle in ([], [comma]):
            with self.subTest(middle=middle):
                result, actual, original = self.run_case(
                    blocks=[[0, 0.1], [1, 2]], words=[prior, *middle, head],
                    drop=[[0, 0]], start_delay=0.1)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("VAD 钳制后端点偏移过大", result.stderr)
                self.assertEqual(actual, original)

    def test_anchor_rejected_across_comma_preserves_regular_alignment(self):
        case = dict(blocks=[[1.0, 2.0]], drop=[[0, 0]], words=[
            {"t": "嗯", "ws": 0.0, "we": 1.25, "vs": 0.0, "ve": 1.25},
            {"t": "，", "ws": 0.18, "we": 0.18, "vs": 0.18, "ve": 0.18},
            {"t": "好", "ws": 0.65, "we": 2.0, "vs": 0.65, "ve": 2.0},
        ], alignment=[("好", 0.45, 1.35)])
        enabled, actual, original = self.run_case(**case)
        disabled, baseline, disabled_original = self.run_case(**case, disable=True)
        for result, track, source in ((enabled, actual, original),
                                      (disabled, baseline, disabled_original)):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(track["words"][2]["ws"], 1.10)
            self.assertNotIn("anchor_corrections", track)
            # 两次运行各用独立 WAV，先逐份核对指纹，再比较词轴其余全部字段。
            self.assertEqual(track.pop("audio_cache"), source["audio_cache"])
        self.assertEqual(actual, baseline)

    def test_final_anchor_rejects_preceding_drop_overlap_within_endpoint_limit(self):
        prior = {"t": "嗯", "ws": 0.0, "we": 1.25, "vs": 0.0, "ve": 1.25}
        comma = {"t": "，", "ws": 0.18, "we": 0.18, "vs": 0.18, "ve": 0.18}
        head = {"t": "好", "ws": 0.90, "we": 1.70, "vs": 0.90, "ve": 1.70}
        for middle in ([], [comma]):
            with self.subTest(middle=middle):
                result, actual, original = self.run_case(
                    blocks=[[1.30, 2.0]], words=[prior, *middle, head], drop=[[0, 0]],
                    history=[{"reason": "prior_correction"}], alignment={
                        "好": [("好", 0.20, 0.30)],  # 常规窗 0.90 + 0.20 = 1.10
                        # 模拟模型报出裁窗前的字时；整字在块前，VAD 不会把它钳回块头。
                        ("好", 0.40): [("好", -0.20, -0.10)],
                    })
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    f'VAD 首词回正越界：词[{1 + len(middle)}]「好」'
                    '最终起音 1.100，安全起音范围 [1.300, 1.700]', result.stderr)
                self.assertEqual(actual, original)

    def test_preceding_placeholders_stay_between_drop_and_anchored_onset(self):
        words = [
            {"t": "嗯", "ws": 0.0, "we": 0.3, "vs": 0.0, "ve": 0.3},
            {"t": "，", "ws": 0.18, "we": 0.18, "vs": 0.18, "ve": 0.18},
            {"t": "…", "ws": 1.2, "we": 1.2, "vs": 1.2, "ve": 1.2},
            {"t": "好", "ws": 0.2, "we": 2.0, "vs": 1.0, "ve": 2.0,
             "orphan": True, "weak": True},
        ]
        result, track, _ = self.run_case(
            blocks=[[0, 0.3], [1, 2]], words=words, drop=[[0, 0]], start_delay=0.1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(track["anchor_corrections"][0]["final_ws"], 1.1)
        for word, point in zip(track["words"][1:3], [0.3, 1.1]):
            self.assertEqual([word[k] for k in ("ws", "we", "vs", "ve")], [point] * 4)
            self.assertEqual(word["char_times"], [])

    def test_target_cannot_claim_adjacent_word_audio(self):
        head = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        prior = {"t": "呃", "ws": 0.0, "we": 1.1, "vs": 0.0, "ve": 1.1}
        following = {"t": "嗯", "ws": 1.01, "we": 2.1, "vs": 1.01, "ve": 2.1}
        for words, drop in (([prior, head], [[0, 0]]), ([head, following], [[1, 1]])):
            with self.subTest(drop=drop):
                result, actual, original = self.run_case(
                    blocks=[[0, 0.1], [1, 2]], words=words, drop=drop)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("VAD 钳制后端点偏移过大", result.stderr)
                self.assertEqual(actual, original)

    def test_retry_only_records_successful_anchor_once(self):
        word = {"t": "好", "ws": 0.2, "we": 2.0, "vs": 0.2, "ve": 2.0}
        result, track, _ = self.run_case(blocks=[[0, 0.1], [1, 2]],
                                         words=[word], fail_first=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("缩窗 120s 重试", result.stdout)
        self.assertEqual(result.stdout.count("VAD 首词回正:"), 1)
        self.assertEqual(len(track["anchor_corrections"]), 1)
