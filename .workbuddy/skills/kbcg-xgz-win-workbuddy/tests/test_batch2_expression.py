from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "脚本"
sys.path.insert(0, str(SCRIPTS))

from expression_review_contract import (  # noqa: E402
    ExpressionReviewError,
    build_review,
    validate_review,
)


class ExpressionDropTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.track = {
            "words": [
                {"t": "呢", "ws": 0.0, "we": 0.1},
                {"t": "方法", "ws": 0.11, "we": 0.3},
                {"t": "啊", "ws": 0.31, "we": 0.4},
            ]
        }
        self.track_path = self.work / "word_track.json"
        self.track_path.write_text(json.dumps(self.track, ensure_ascii=False), encoding="utf-8")
        self.keep_path = self.work / "keep.json"
        self.write_keep(0)

    def write_keep(self, dropped_index, *, retain_other=True):
        self.keep = {
            "drop": [[dropped_index, dropped_index, "无语义填充"]],
            "retain": (
                [[2 - dropped_index, 2 - dropped_index, "语气", "保留语气"]]
                if retain_other else []
            ),
        }
        self.keep_path.write_text(json.dumps(self.keep, ensure_ascii=False), encoding="utf-8")

    def build(self):
        return build_review(self.track_path, self.track, self.keep_path, self.keep)

    def complete(self, data):
        for row in data["micro_candidates"]:
            row.update({
                "decision": "drop" if row["in_drop"] else "retain",
                "function": "pure_filler" if row["in_drop"] else "question_rhythm",
                "caption_action": "not_applicable" if row["in_drop"] else "show",
                "reason": "听审后确认语用功能",
                "acoustic_review": "heard",
            })
        return data

    def validate(self, data):
        return validate_review(data, track_path=self.track_path, track=self.track, keep=self.keep)

    def test_new_skeleton_marks_drop_without_signing_review(self):
        data = self.build()
        dropped, retained = data["micro_candidates"]
        self.assertEqual((dropped["in_drop"], dropped["decision"], dropped["caption_action"]),
                         (True, "drop", "not_applicable"))
        self.assertEqual((retained["in_drop"], retained["decision"]), (False, "pending"))
        self.assertEqual((dropped["function"], dropped["reason"], dropped["acoustic_review"]),
                         ("pending", "", "pending"))
        with self.assertRaises(ExpressionReviewError):
            self.validate(data)

    def test_validator_checks_both_directions_and_optional_legacy_field(self):
        data = self.complete(self.build())
        self.assertEqual(self.validate(data)["micro"], 2)
        for row in data["micro_candidates"]:
            del row["in_drop"]
        self.assertEqual(self.validate(data)["micro"], 2)  # 旧 @2 文件仍可冻结
        data["micro_candidates"][0]["decision"] = "retain"
        with self.assertRaisesRegex(ExpressionReviewError, "keep.drop"):
            self.validate(data)
        data["micro_candidates"][0]["decision"] = "drop"
        data["micro_candidates"][1]["decision"] = "drop"
        with self.assertRaisesRegex(ExpressionReviewError, "keep.drop"):
            self.validate(data)
        data["micro_candidates"][1]["decision"] = "retain"
        data["micro_candidates"][1]["in_drop"] = True
        with self.assertRaisesRegex(ExpressionReviewError, "in_drop"):
            self.validate(data)

    def test_force_inherits_only_compatible_candidate_decisions(self):
        old = self.complete(self.build())
        old["micro_candidates"][0]["caption_action"] = "pending"
        output = self.work / "expression_review.json"
        output.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        script = SCRIPTS / "p1c_生成表达审查.py"
        self.assertEqual(subprocess.run([sys.executable, str(script), str(self.work), "--force"],
                                        capture_output=True, text=True).returncode, 0)
        same = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual([row["acoustic_review"] for row in same["micro_candidates"]],
                         ["heard", "heard"])
        self.assertEqual(same["micro_candidates"][0]["caption_action"], "not_applicable")
        del same["micro_candidates"][0]["caption_action"]
        output.write_text(json.dumps(same, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(subprocess.run([sys.executable, str(script), str(self.work), "--force"],
                                        capture_output=True, text=True).returncode, 0)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))
                         ["micro_candidates"][0]["caption_action"], "not_applicable")
        example = json.loads((self.work / "expression_review.填写示例.json").read_text(encoding="utf-8"))
        self.assertEqual((example["micro_candidate_example"]["in_drop"],
                          example["micro_candidate_example"]["decision"],
                          example["micro_candidate_example"]["caption_action"]),
                         (True, "drop", "not_applicable"))

        self.write_keep(0, retain_other=False)
        self.assertEqual(subprocess.run([sys.executable, str(script), str(self.work), "--force"],
                                        capture_output=True, text=True).returncode, 0)
        removed_retain = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual((removed_retain["micro_candidates"][1]["decision"],
                          removed_retain["micro_candidates"][1]["acoustic_review"]),
                         ("pending", "pending"))

        self.write_keep(2)
        self.assertEqual(subprocess.run([sys.executable, str(script), str(self.work), "--force"],
                                        capture_output=True, text=True).returncode, 0)
        changed = json.loads(output.read_text(encoding="utf-8"))
        first, last = changed["micro_candidates"]
        self.assertEqual((first["in_drop"], first["decision"], first["acoustic_review"]),
                         (False, "pending", "pending"))
        self.assertEqual((last["in_drop"], last["decision"], last["caption_action"],
                          last["acoustic_review"]),
                         (True, "drop", "not_applicable", "pending"))

    def test_force_residual_requires_unchanged_full_context(self):
        residual = {
            "residual_id": "R0000",
            "block_index": 0,
            "start": 0.0,
            "end": 0.2,
            "duration": 0.2,
            "next_word_index": 0,
            "next_word_text": "呢",
        }
        self.track["residual_candidates"] = [residual.copy()]
        self.track_path.write_text(json.dumps(self.track, ensure_ascii=False), encoding="utf-8")
        old = self.build()
        old["residual_candidates"][0].update({
            "decision": "breath_noise",
            "recognized_text": "呼",
            "reason": "已听审",
            "acoustic_review": "heard",
        })
        output = self.work / "expression_review.json"
        script = SCRIPTS / "p1c_生成表达审查.py"

        def force(track_residual, prior=old):
            self.track["residual_candidates"] = [track_residual]
            self.track_path.write_text(json.dumps(self.track, ensure_ascii=False), encoding="utf-8")
            output.write_text(json.dumps(prior, ensure_ascii=False), encoding="utf-8")
            result = subprocess.run([sys.executable, str(script), str(self.work), "--force"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(output.read_text(encoding="utf-8"))["residual_candidates"][0]

        same = force(residual.copy())
        self.assertEqual((same["decision"], same["reason"], same["acoustic_review"]),
                         ("breath_noise", "已听审", "heard"))

        changed_values = {
            "block_index": 1,
            "start": 0.01,
            "end": 0.21,
            "duration": 0.21,
            "next_word_index": 1,
            "next_word_text": "方法",
        }
        for field, value in changed_values.items():
            with self.subTest(field=field):
                changed = {**residual, field: value}
                row = force(changed)
                self.assertEqual((row["decision"], row["recognized_text"],
                                  row["reason"], row["acoustic_review"]),
                                 ("pending", "", "", "pending"))

        old_missing_field = json.loads(json.dumps(old, ensure_ascii=False))
        del old_missing_field["residual_candidates"][0]["next_word_text"]
        row = force(residual.copy(), old_missing_field)
        self.assertEqual((row["decision"], row["acoustic_review"]), ("pending", "pending"))


if __name__ == "__main__":
    unittest.main()
