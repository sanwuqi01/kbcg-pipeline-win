"""KBCG-07: 短边距草案只给真实源边界，不代签听审。"""
from __future__ import annotations

import importlib.util
import contextlib
import io
import json
import runpy
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "脚本"
sys.path.insert(0, str(SCRIPTS))
from decision_contract import ContractError, validate_cut_review  # noqa: E402

spec = importlib.util.spec_from_file_location("cut_generator_batch2", SCRIPTS / "p2b_生成切口清单.py")
assert spec and spec.loader
generator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generator)
structure_spec = importlib.util.spec_from_file_location("structure_batch2_cut", SCRIPTS / "p2_结构编排.py")
assert structure_spec and structure_spec.loader
structure = importlib.util.module_from_spec(structure_spec)
structure_spec.loader.exec_module(structure)


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


class CutDraftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.row = {
            "line": "L1", "part": 1, "in_f": 29, "out_f": 37,
            "words": [{"i": 1, "w": "甲", "char_times": [{"c": "甲", "s": 0.5, "e": 0.6}]}],
        }
        write_json(self.work / "rough_segments.json", [self.row])
        write_json(self.work / "keep.json", {"drop": [[0, 0, "删去前词"]]})
        write_json(self.work / "word_track.json", {"voice_blocks": [[0.45, 0.65]], "words": [
            {"t": "前", "ws": 0.3, "we": 0.483},
            {"t": "甲", "ws": 0.5, "we": 0.6},
            {"t": "后", "ws": 0.75, "we": 0.9},
        ]})
        write_json(self.work / "config.json", {"full_us": 2_000_000})
        write_json(self.work / "expression_review.json", {})

    def generate(self) -> dict:
        with mock.patch.object(sys, "argv", ["p2b", str(self.work)]):
            self.assertEqual(generator.main(), 0)
        return json.loads((self.work / "cut_review.json").read_text(encoding="utf-8"))

    def test_neighbor_times_drop_and_frame_caps_are_precise_and_pending(self) -> None:
        data = self.generate()
        segment = data["segments"][0]
        self.assertEqual(data["schema"], "kbcg-xgz/cut_review@2")
        self.assertEqual((segment["head_preroll_frames"], segment["tail_release_frames"]), (1, 1))
        self.assertIn("源词[0]「前」 keep.drop=是，we=0.483000s → 词时码参考最早 in_f=29 帧", segment["head_margin_exception"])
        self.assertIn("最大余量 1 帧", segment["head_margin_exception"])
        self.assertIn("源词[2]「后」 keep.drop=否，ws=0.750000s → 词时码参考最晚 out_f=45 帧", segment["tail_margin_exception"])
        self.assertIn("取源词/素材与 VAD 较严上界=45 帧", segment["tail_margin_exception"])
        self.assertIn("最大余量 9 帧", segment["tail_margin_exception"])
        self.assertIn("待 Agent/人工逐段听审复核签字", segment["head_margin_exception"])
        self.assertFalse(segment["head_complete"])
        self.assertFalse(segment["tail_complete"])
        self.assertEqual(data["review"]["status"], "pending")
        self.assertEqual(data["review"]["reviewed_by"], "")
        self.assertEqual(data["cuts"], [])

        rough_contract = {"segments": [{
            "key": "L1.1", "in_f": 29, "out_f": 37,
            "head_preroll_frames": 1, "tail_release_frames": 1,
            "word_indices": [1],
        }]}
        with self.assertRaises(ContractError):
            validate_cut_review(data, rough_contract)
        segment.update({
            "head_complete": True, "tail_complete": True,
            "head_note": "逐段听审词头完整，未带入前词残声",
            "tail_note": "逐段听审韵尾完整，下一发音未误入",
        })
        data["review"].update({
            "status": "reviewed", "reviewed_by": "test-agent",
            "reviewed_at": "2026-12-02T12:00:00+08:00",
        })
        with self.assertRaises(ContractError):
            validate_cut_review(data, rough_contract)
        segment["head_margin_exception"] = "已听审前词尾与词头，无前词残声；源时码限制 1 帧预卷，签字确认"
        segment["tail_margin_exception"] = "已听审韵尾完整，无后词起音；源时码限制 9 帧尾余，签字确认"
        self.assertEqual(validate_cut_review(data, rough_contract)["segment_count"], 1)

    def test_missing_neighbor_time_and_source_duration_are_explicit(self) -> None:
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        track["words"][0].pop("we")
        track["words"].pop()
        write_json(track_path, track)
        write_json(self.work / "config.json", {})
        data = self.generate()
        segment = data["segments"][0]
        self.assertIn("we 时码不可用；无法计算安全上界", segment["head_margin_exception"])
        self.assertIn("素材时长不可用；无法计算素材尾安全上界", segment["tail_margin_exception"])
        self.assertEqual(data["review"]["status"], "pending")

    def test_source_start_and_end_are_reported_without_neighbors(self) -> None:
        self.row["words"][0]["i"] = 0
        write_json(self.work / "rough_segments.json", [self.row])
        write_json(self.work / "word_track.json", {"words": [
            {"t": "甲", "ws": 0.5, "we": 0.6},
        ]})
        data = self.generate()
        segment = data["segments"][0]
        self.assertIn("源素材起点 0s → 词时码参考最早 in_f=0 帧", segment["head_margin_exception"])
        self.assertIn("源素材尾（config.full_us）第 120 帧 → 词时码参考最晚 out_f=120 帧", segment["tail_margin_exception"])
        self.assertIn("按源边界估算可能达到默认目标", segment["tail_margin_exception"])

    def test_legacy_workspace_without_track_or_config_stays_pending(self) -> None:
        (self.work / "word_track.json").unlink()
        (self.work / "config.json").unlink()
        data = self.generate()
        segment = data["segments"][0]
        self.assertIn("word_track.json 不可用；无法核算", segment["head_margin_exception"])
        self.assertIn("word_track.json 不可用；无法核算", segment["tail_margin_exception"])
        self.assertEqual(data["review"]["status"], "pending")

    def test_quantized_overlap_is_flagged_for_review_not_declared_invalid(self) -> None:
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        track["words"][2]["ws"] = 0.6
        write_json(track_path, track)
        write_json(self.work / "keep.json", {"drop": [[2, 2, "下一词删除"]]})
        data = self.generate()
        note = data["segments"][0]["tail_margin_exception"]
        self.assertIn("keep.drop=是", note)
        self.assertIn("当前切点与安全参考边界交叠", note)
        self.assertIn("量化共帧", note)
        self.assertNotIn("必须修正", note)
        self.assertEqual(generator._drop_ranges({"drop": [[2, 1_000_000_000, "大区间"]]}), [(2, 1_000_000_000)])

    def test_next_vad_before_next_word_caps_tail_margin(self) -> None:
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        track["voice_blocks"] = [[0.45, 0.605], [0.609, 0.615], [0.7, 0.9]]
        write_json(track_path, track)
        note = self.generate()["segments"][0]["tail_margin_exception"]
        self.assertIn("ws=0.750000s → 词时码参考最晚 out_f=45 帧", note)
        self.assertIn("下一 VAD 起点=0.700000s → VAD 参考最晚 out_f=42 帧", note)
        self.assertIn("取源词/素材与 VAD 较严上界=42 帧", note)
        self.assertIn("最大余量 6 帧", note)
        self.assertNotIn("最大余量 9 帧", note)

    def test_next_word_before_next_vad_remains_stricter(self) -> None:
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        track["voice_blocks"] = [[0.45, 0.65], [0.85, 1.0]]
        write_json(track_path, track)
        note = self.generate()["segments"][0]["tail_margin_exception"]
        self.assertIn("VAD 参考最晚 out_f=51 帧", note)
        self.assertIn("较严上界=45 帧", note)
        self.assertIn("最大余量 9 帧", note)

    def test_missing_vad_is_disclosed_in_tail_draft(self) -> None:
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        del track["voice_blocks"]
        write_json(track_path, track)
        note = self.generate()["segments"][0]["tail_margin_exception"]
        self.assertIn("word_track.voice_blocks 不可用，VAD 上界待核对", note)

    def test_invalid_vad_blocks_stop_generation(self) -> None:
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        track["voice_blocks"] = [[0.8, 0.7]]
        write_json(track_path, track)
        with mock.patch.object(sys, "argv", ["p2b", str(self.work)]):
            with self.assertRaisesRegex(SystemExit, "voice_blocks\\[0\\] 时码非法"):
                generator.main()
        self.assertFalse((self.work / "cut_review.json").exists())

    def test_p1_anchor_survives_p2_projection_and_caps_tail_before_char_end(self) -> None:
        track = {"voice_blocks": [[0.4, 0.55], [0.6167, 0.7], [0.9, 1.5]],
                 "voiced_spans": [], "words": [
                     {"t": "甲", "ws": 0.4, "we": 0.61, "vs": 0.4, "ve": 0.61,
                      "blk": 0, "char_times": [{"c": "甲", "s": 0.4, "e": 0.615}]},
                     {"t": "乙", "ws": 0.9, "we": 1.4, "vs": 0.9, "ve": 1.4,
                      "blk": 2, "char_times": [{"c": "乙", "s": 0.9, "e": 1.4}]},
                 ]}
        write_json(self.work / "word_track.json", track)
        write_json(self.work / "keep.json", {"drop": [], "split_after": [0]})
        write_json(self.work / "config.json", {"full_us": 2_000_000})
        fake_review = types.ModuleType("expression_review_contract")
        fake_review.ExpressionReviewError = ValueError
        fake_review.validate_review = lambda *args, **kwargs: None
        fake_review.pause_compress_boundaries = lambda *args, **kwargs: set()
        with mock.patch.dict(sys.modules, {"expression_review_contract": fake_review}), \
             mock.patch.object(sys, "argv", ["p1", str(self.work)]), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            runpy.run_path(str(SCRIPTS / "p1_建段.py"), run_name="__main__")
        segments = json.loads((self.work / "segments.json").read_text(encoding="utf-8"))
        self.assertEqual(segments[0]["_p1_tail"], {"last_word_i": 0, "acoustic_end_s": 0.55})
        self.assertEqual(segments[0]["out_f"], 37)
        source, source_index = structure._validate_segments(segments)
        sequence = [{"segment_id": item["part"], "annotations": {},
                     "role": "body", "reason": "测试完整段投影"} for item in segments]
        rough = structure.compile_rough_segments(
            source, source_index, sequence, segments[0]["part"],
            [segments[0]["part"]], [],
        )
        self.assertEqual(rough[0]["_p1_tail"], segments[0]["_p1_tail"])
        write_json(self.work / "rough_segments.json", rough)
        note = self.generate()["segments"][0]["tail_margin_exception"]
        self.assertIn("P1 末词[0] _safe_tail 声学锚点=0.550000s", note)
        self.assertIn("ws=0.900000s → 词时码参考最晚 out_f=54 帧", note)
        self.assertIn("下一 VAD 起点=0.616700s → VAD 参考最晚 out_f=37 帧", note)
        self.assertIn("较严上界=37 帧", note)
        self.assertIn("最大余量 0 帧", note)

    def test_p1_anchor_keeps_36_54_37_boundary_case(self) -> None:
        self.row["_p1_tail"] = {"last_word_i": 1, "acoustic_end_s": 0.55}
        write_json(self.work / "rough_segments.json", [self.row])
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        track["words"][2]["ws"] = 0.9
        track["voice_blocks"] = [[0.45, 0.55], [0.6167, 0.7]]
        write_json(track_path, track)
        note = self.generate()["segments"][0]["tail_margin_exception"]
        self.assertIn("词时码参考最晚 out_f=54 帧", note)
        self.assertIn("VAD 参考最晚 out_f=37 帧", note)
        self.assertIn("较严上界=37 帧", note)
        self.assertIn("最大余量 1 帧", note)  # 末字 ceil 帧=36

    def test_legacy_rough_keeps_vad_at_existing_cut_when_char_end_is_late(self) -> None:
        self.row["words"][0]["char_times"][0]["e"] = 0.615
        write_json(self.work / "rough_segments.json", [self.row])
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        track["voice_blocks"] = [[0.45, 0.55], [0.6167, 0.70]]
        write_json(track_path, track)
        note = self.generate()["segments"][0]["tail_margin_exception"]
        self.assertIn("旧粗剪未带 P1 末端证据", note)
        self.assertIn("VAD 参考最晚 out_f=37 帧", note)
        self.assertIn("最大余量 0 帧", note)

    def test_source_end_also_caps_tail_even_with_next_word(self) -> None:
        write_json(self.work / "config.json", {"full_us": 650_000})
        note = self.generate()["segments"][0]["tail_margin_exception"]
        self.assertIn("词时码参考最晚 out_f=45 帧", note)
        self.assertIn("源素材尾（config.full_us）第 39 帧", note)
        self.assertIn("较严上界=39 帧", note)
        self.assertIn("最大余量 3 帧", note)

    def test_p1_noop_merge_carries_rightmost_tail_evidence(self) -> None:
        write_json(self.work / "word_track.json", {
            "voice_blocks": [[0.4, 0.6], [0.65, 0.95]], "voiced_spans": [],
            "words": [
                {"t": "甲", "ws": 0.4, "we": 0.6, "vs": 0.4, "ve": 0.6, "blk": 0,
                 "char_times": [{"c": "甲", "s": 0.4, "e": 0.6}]},
                {"t": "乙", "ws": 0.65, "we": 0.9, "vs": 0.65, "ve": 0.9, "blk": 1,
                 "char_times": [{"c": "乙", "s": 0.65, "e": 0.9}]},
            ],
        })
        write_json(self.work / "keep.json", {"drop": []})
        write_json(self.work / "config.json", {"full_us": 2_000_000})
        fake_review = types.ModuleType("expression_review_contract")
        fake_review.ExpressionReviewError = ValueError
        fake_review.validate_review = lambda *args, **kwargs: None
        fake_review.pause_compress_boundaries = lambda *args, **kwargs: {0}
        with mock.patch.dict(sys.modules, {"expression_review_contract": fake_review}), \
             mock.patch.object(sys, "argv", ["p1", str(self.work)]), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            runpy.run_path(str(SCRIPTS / "p1_建段.py"), run_name="__main__")
        segments = json.loads((self.work / "segments.json").read_text(encoding="utf-8"))
        self.assertEqual(len(segments), 1)
        self.assertEqual([word["i"] for word in segments[0]["words"]], [0, 1])
        self.assertEqual(segments[0]["_p1_tail"], {"last_word_i": 1, "acoustic_end_s": 0.95})

    def test_existing_review_is_never_overwritten_even_with_lock(self) -> None:
        prior = {"schema": "kbcg-xgz/cut_review@2", "review": {"status": "reviewed"}}
        write_json(self.work / "cut_review.json", prior)
        write_json(self.work / "decision_lock.json", {"files": {"cut_review.json": "locked"}})
        with mock.patch.object(sys, "argv", ["p2b", str(self.work)]):
            with self.assertRaises(SystemExit):
                generator.main()
        self.assertEqual(json.loads((self.work / "cut_review.json").read_text(encoding="utf-8")), prior)


if __name__ == "__main__":
    unittest.main()
