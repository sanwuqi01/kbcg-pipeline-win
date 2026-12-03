"""结构候选分属内容块和源段两种 ID 空间，预检不得写入任何工作产物。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from importlib.util import find_spec

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "脚本"
TEMPLATES = ROOT.parents[2] / "剪辑工作台" / "说明书" / "待填模板"
sys.path.insert(0, str(SCRIPTS))
import decision_contract as contract
from expression_review_contract import build_review


def sample(name):
    return json.loads((TEMPLATES / f"{name}.样例.json").read_text(encoding="utf-8"))


class StructurePreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.plan = sample("content_plan")
        self.structure = sample("structure")
        self.keep = sample("keep")
        words = [{"t": "词", "ws": i, "we": i + 0.5} for i in range(101)]
        (self.work / "word_track.json").write_text(json.dumps({"words": words}), encoding="utf-8")

    def preflight(self, *, project=False, scripts=SCRIPTS):
        for name, data in (("content_plan", self.plan), ("structure", self.structure), ("keep", self.keep)):
            (self.work / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")

        def snapshot():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.work.iterdir()}

        before = snapshot()
        args = ([scripts / "p2_结构编排.py", self.work, "--check-plan"] if project
                else [scripts / "decision_contract.py", "preflight", self.work])
        result = subprocess.run([sys.executable, "-E", "-X", "utf8", *args], capture_output=True,
                                encoding="utf-8", check=False)
        self.assertEqual(snapshot(), before)
        return result

    def test_existing_templates_pass_read_only(self):
        with tempfile.TemporaryDirectory() as copied:
            for script in SCRIPTS.glob("*.py"):
                shutil.copy(script, copied)
            result = self.preflight(scripts=Path(copied))
            self.assertFalse((Path(copied) / "__pycache__").exists())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_last_track_word_missing_from_map(self):
        self.plan["topic_blocks"][-1]["end_word"] = 99
        for project in (False, True):
            with self.subTest(project=project):
                result = self.preflight(project=project)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("未覆盖词下标 [100, 100]", result.stderr)

    def test_overlap_reports_each_block_and_inclusive_endpoints(self):
        self.keep["drop"] += [[18, 21, "跨两个主题块"]]
        for project in (False, True):
            with self.subTest(project=project):
                result = self.preflight(project=project)
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr, r"B1.*keep\.drop\[2\].*\[18, 20\]")
                self.assertRegex(result.stderr, r"B2.*keep\.drop\[2\].*\[21, 21\]")

    def test_unselected_word_must_be_dropped(self):
        self.keep["drop"][0][1] -= 1
        result = self.preflight()
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, r"B0.*\[8, 8\]")

    def test_all_four_fields_report_both_literal_values(self):
        for field in ("goal", "audience", "main_claim", "selected_hook"):
            self.structure[field] += " "
        result = self.preflight()
        self.assertNotEqual(result.returncode, 0)
        for field in ("goal", "audience", "main_claim", "selected_hook"):
            self.assertIn(f'{field} 必须', result.stderr)
            self.assertIn(f'content_plan.json="{self.plan[field]}"', result.stderr)
            self.assertIn(f'structure.json="{self.structure[field]}"', result.stderr)

    def test_legacy_whitespace_rule_only_applies_when_checking_a_frozen_lock(self):
        self.plan["goal"] += " "
        self.assertEqual(len(contract._structure_field_differences(self.plan, self.structure)), 1)
        self.assertEqual(contract._structure_field_differences(self.plan, self.structure, legacy_lock=True), [])
        self.structure["goal"] = self.plan["goal"]
        self.assertEqual(contract._structure_field_differences(self.plan, self.structure), [])

    def test_selected_hook_must_exist_in_both_candidate_lists(self):
        for missing in (("content_plan",), ("structure",), ("content_plan", "structure")):
            with self.subTest(missing=missing):
                self.plan = sample("content_plan")
                self.structure = sample("structure")
                selected = self.plan["selected_hook"]
                for name, data in (("content_plan", self.plan), ("structure", self.structure)):
                    if name in missing:
                        data["hook_candidates"] = [c for c in data["hook_candidates"]
                                                   if c["candidate_id"] != selected]
                for project in (False, True):
                    result = self.preflight(project=project)
                    self.assertNotEqual(result.returncode, 0)
                    for name in missing:
                        self.assertIn(f"{name}.json.selected_hook={selected!r}", result.stderr)

    def test_candidate_reference_fields_and_legacy_single_segment(self):
        p2 = contract._p2_module()
        segments = {("int", i): i for i in range(6)}
        planned_ids = {"H0", "H1"}
        self.assertEqual(p2._validate_structure(self.structure, segments, planned_ids)[2], [0])
        candidate = self.structure["hook_candidates"][0]
        candidate["segment_id"] = candidate.pop("segment_ids")[0]
        self.assertEqual(p2._validate_structure(self.structure, segments, planned_ids)[2], [0])
        del candidate["candidate_id"]
        self.structure["selected_hook"] = candidate["segment_id"]
        self.assertEqual(p2._validate_structure(self.structure, segments, planned_ids)[1], 0)
        del candidate["segment_id"]
        candidate["block_ids"] = ["B1"]
        with self.assertRaisesRegex(p2.StructureError, "block_ids.*segment_ids"):
            p2._validate_structure(self.structure, segments, planned_ids)

        candidate = self.plan["hook_candidates"][0]
        del candidate["block_ids"]
        candidate["segment_ids"] = [0]
        with self.assertRaisesRegex(contract.ContractError, "block_ids.*segment_ids"):
            contract.validate_content_plan(self.plan, 101)

    def test_unselected_candidate_checked_in_preflight_and_plain_p2(self):
        segments = [{"part": i, "in": i, "out": i + 1, "text": "词"} for i in range(6)]
        (self.work / "segments.json").write_text(json.dumps(segments), encoding="utf-8")
        target = self.work / "rough_segments.json"
        target.write_bytes(b"existing rough cut")
        for changes, message in [
            ({"candidate_id": 7}, "非空字符串"),
            ({"candidate_id": "  "}, "非空字符串"),
            ({"candidate_id": "unknown"}, "未登记"),
            ({"block_ids": ["missing"]}, "block_ids"),
        ]:
            with self.subTest(changes=changes):
                self.structure = sample("structure")
                self.structure["hook_candidates"][1].update(changes)
                result = self.preflight()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                p2 = contract._p2_module()
                with self.assertRaisesRegex(p2.StructureError, message):
                    p2.run(self.work)
                self.assertEqual(target.read_bytes(), b"existing rough cut")

    def test_content_plan_candidate_cannot_mix_reference_fields(self):
        self.plan["hook_candidates"][1]["segment_ids"] = [1]
        with self.assertRaisesRegex(contract.ContractError, "block_ids.*segment_ids"):
            contract.validate_content_plan(self.plan, 101)


class FrozenRoughGateTests(unittest.TestCase):
    """已有精确投影的粗剪，分别走真实 p1q、freeze 和旧锁 verify。"""

    def write(self, name, data):
        (self.work / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.write("config.json", {
            "material_type": "single_speaker", "original_path": "source.mp4",
            "proxy": "proxy.mp4", "core_expression": "验证",
        })
        review = {"reviewer_type": "agent", "status": "reviewed", "reviewed_by": "test",
                  "reviewed_at": "2026-12-03T12:00:00+08:00"}
        keep = {"drop": [[0, 0, "去掉场记"]], "review": {
            **review, "scope": ["content_plan", "keep", "structure", "cut_review"],
        }}
        self.write("keep.json", keep)
        timing = [{"c": "词", "s": 0.5, "e": 0.6}]
        track = {"words": [{"t": "场记", "ws": 0.0, "we": 0.4},
                           {"t": "词", "ws": 0.5, "we": 0.6, "align_text": "词", "char_times": timing}]}
        self.write("word_track.json", track)
        self.write("expression_review.json", build_review(
            self.work / "word_track.json", track, self.work / "keep.json", keep,
        ))
        manifest = json.loads((ROOT / "样本库" / "成对样本清单.json").read_text(encoding="utf-8"))
        fields = ("name", "material_type", "ai_sha256", "final_sha256", "evidence")
        samples = [{key: pair[key] for key in fields} for pair in manifest["pairs"][:2]]
        self.plan = sample("content_plan")
        self.plan.update(topic_blocks=self.plan["topic_blocks"][:2],
                         selected_story=self.plan["selected_story"][:1],
                         hook_candidates=self.plan["hook_candidates"][:1],
                         review={**review, "sample_pairs": samples})
        for i, block in enumerate(self.plan["topic_blocks"]):
            block.update(start_word=i, end_word=i)
        self.write("content_plan.json", self.plan)
        structure = sample("structure")
        structure.update(hook_candidates=structure["hook_candidates"][:1], sequence=structure["sequence"][:1])
        self.write("structure.json", structure)
        self.write("segments.json", [{
            "line": "L01", "part": 0, "text": "词", "in": 0.45, "out": 37 / 60,
            "in_f": 27, "out_f": 37, "words": [{"i": 1, "w": "词", "align_text": "词", "char_times": timing}],
        }])
        contract._p2_module().run(self.work)
        self.cut = {"schema": contract.CUT_REVIEW_SCHEMA, "segments": [{
            "key": "L01.0", "head_preroll_frames": 3, "tail_release_frames": 1,
            "head_complete": True, "tail_complete": True, "head_note": "已核词头",
            "tail_note": "已核尾音", "tail_margin_exception": "已确认余量 1 帧",
        }], "cuts": [], "review": review}
        self.write("cut_review.json", self.cut)

    def assert_new_gates_reject(self, message):
        before = {p.name: p.read_bytes() for p in self.work.iterdir()}
        result = subprocess.run([sys.executable, "-X", "utf8", SCRIPTS / "p1q_决策质量闸门.py", self.work],
                                capture_output=True, encoding="utf-8")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        with self.assertRaises(contract.ContractError) as error:
            contract.freeze(self.work, force=True)
        self.assertIn(message, str(error.exception))
        self.assertEqual({p.name: p.read_bytes() for p in self.work.iterdir()}, before)

    def verify_historical_lock(self, lock, changed_file, new_rule):
        # 模拟旧版在这些原始文件上冻结时登记的哈希，其余审阅记录、计数和投影均真实。
        lock["files"][changed_file] = contract.file_entry(self.work / changed_file)
        self.write("decision_lock.json", lock)
        with self.assertRaisesRegex(contract.ContractError, new_rule):
            contract.verify(self.work)
        lock["schema"] = "kbcg-xgz/decision_lock@4"
        self.write("decision_lock.json", lock)
        self.assertEqual(contract.verify(self.work), lock)

    def test_selected_drop_overlap_rejected_despite_existing_rough(self):
        lock = contract.freeze(self.work)
        self.assertEqual(contract.verify(self.work)["schema"], "kbcg-xgz/decision_lock@5")
        (self.work / "decision_lock.json").unlink()
        self.plan["topic_blocks"].pop(0)
        self.plan["topic_blocks"][0]["start_word"] = 0
        self.write("content_plan.json", self.plan)
        self.assert_new_gates_reject("selected 块 B1 与 keep.drop[0] 重叠")
        self.verify_historical_lock(lock, "content_plan.json", "selected 块 B1")
        self.assert_new_gates_reject("selected 块 B1 与 keep.drop[0] 重叠")

    def test_workbench_run_and_deliver_resume_verified_legacy_rough(self):
        lock = contract.freeze(self.work)
        self.plan["topic_blocks"].pop(0)
        self.plan["topic_blocks"][0]["start_word"] = 0
        self.write("content_plan.json", self.plan)
        self.verify_historical_lock(lock, "content_plan.json", "selected 块 B1")
        runtime = self.work
        for directory in ("输入", "输出", "运行记录", "工作区"):
            (runtime / directory).mkdir()
        self.work = runtime / "工作区" / "已冻结样片"
        self.work.mkdir()
        for path in runtime.glob("*.json"):
            path.rename(self.work / path.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("KBCG_")}
        env.update(KBCG_RUNTIME_ROOT=str(runtime), XGZ_SKILL_ROOT=str(ROOT),
                   XGZ_PIPELINE_PY=sys.executable, PYTHONUTF8="1")
        def workbench(command):
            return subprocess.run(
                [sys.executable, TEMPLATES.parents[1] / "工具" / "剪辑.py", command, "--dry"],
                env=env, capture_output=True, encoding="utf-8",
            )

        result = workbench("run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("【等你】字幕分卡", result.stdout)
        self.write("cards.json", [])
        result = workbench("deliver")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("字幕时间线投影", result.stdout)
        with (self.work / "keep.json").open("a", encoding="utf-8") as stream:
            stream.write("\n")
        for command in ("run", "deliver"):
            with self.subTest(command=command):
                result = workbench(command)
                self.assertIn("keep.json sha256", result.stdout)
                self.assertNotIn("字幕时间线投影", result.stdout)
                if command == "deliver":
                    self.assertNotEqual(result.returncode, 0)

    def freeze_micro_candidate_with_historical_in_drop(self):
        track_path = self.work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8"))
        track["words"][0]["t"] = "呢"
        self.write(track_path.name, track)
        keep_path = self.work / "keep.json"
        review = build_review(track_path, track, keep_path, json.loads(keep_path.read_text(encoding="utf-8")))
        candidate = review["micro_candidates"][0]
        candidate.update(function="pure_filler", acoustic_review="heard", reason="听审确认填充词")
        self.write("expression_review.json", review)
        lock = contract.freeze(self.work)
        candidate["in_drop"] = False
        self.write("expression_review.json", review)
        return lock

    def test_legacy_verify_ignores_extra_in_drop_but_new_review_and_lock_check_it(self):
        lock = self.freeze_micro_candidate_with_historical_in_drop()
        self.verify_historical_lock(lock, "expression_review.json", "in_drop")
        self.assert_new_gates_reject("in_drop")

    @unittest.skipUnless(find_spec("numpy"), "p1b 解码 WAV 需要 numpy")
    def test_p1b_captions_uses_only_verified_legacy_lock_for_in_drop(self):
        wav = (self.work / "_vad16k.wav").resolve()
        with wave.open(str(wav), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(32000))
        digest = contract.sha256_file(wav)
        stat = wav.stat()
        cache = {"wav_sha256": digest, "source": {
            "path": str(wav), "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "sha256_head64m": digest,
        }}
        self.write("_vad16k.meta.json", cache)
        config = json.loads((self.work / "config.json").read_text(encoding="utf-8"))
        self.write("config.json", {**config, "proxy": str(wav)})
        track = json.loads((self.work / "word_track.json").read_text(encoding="utf-8"))
        for word in track["words"]:
            word.update(vs=word["ws"], ve=word["we"])
        self.write("word_track.json", {**track, "audio_cache": cache})
        self.write("captions_plan.json", {
            "segments_source": "rough_segments.json",
            "segments_tl": [{"in_f": 27, "out_f": 37, "tl_in_f": 0, "tl_out_f": 10}],
            "normal": [{"text": "词", "sf": 3, "ef": 10}], "highlight": [],
        })
        # 用固定的语音区间隔离声学模型，锁、表达审查和字幕均走实际脚本。
        (self.work / "torch.py").write_text("def from_numpy(data): return data\n", encoding="utf-8")
        (self.work / "silero_vad.py").write_text(
            "def load_silero_vad(): return None\n"
            "def get_speech_timestamps(*args, **kwargs): return [{'start': 8000, 'end': 9600}]\n",
            encoding="utf-8",
        )
        def run_p1b(*args):
            return subprocess.run(
                [sys.executable, "-X", "utf8", SCRIPTS / "p1b_帧级验收.py", self.work, *args],
                env=dict(os.environ, PYTHONPATH=str(self.work)), capture_output=True, encoding="utf-8",
            )

        lock = self.freeze_micro_candidate_with_historical_in_drop()
        lock["files"]["expression_review.json"] = contract.file_entry(self.work / "expression_review.json")
        lock_path = self.work / "decision_lock.json"
        lock_path.unlink()
        for schema in (None, contract.LOCK_SCHEMA):
            with self.subTest(schema=schema):
                if schema:
                    self.write(lock_path.name, lock)
                result = run_p1b("--captions")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertRegex(result.stdout, r"A0E.*in_drop")

        lock["schema"] = contract.LEGACY_LOCK_SCHEMA
        self.write(lock_path.name, lock)
        self.assertEqual(contract.verify(self.work), lock)
        result = run_p1b("--captions")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("（含字幕）", result.stdout)
        self.assertNotIn("A0E", result.stdout)

        result = run_p1b()  # 冻结前的新审仍须严格校验
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertRegex(result.stdout, r"A0E.*in_drop")

        lock["counts"]["words"] += 1
        self.write(lock_path.name, lock)
        result = run_p1b("--captions")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertRegex(result.stdout, r"A0E.*counts")

    def test_reviewed_prose_and_draft_prefix_across_lock_versions(self):
        row = self.cut["segments"][0]
        row["tail_margin_exception"] = f"听审确认可留 1 帧。原备注引用 {contract.CUT_MARGIN_DRAFT_PREFIX}"
        self.write("cut_review.json", self.cut)
        lock = contract.freeze(self.work)
        self.assertEqual(contract.verify(self.work), lock)
        row["tail_margin_exception"] = "  " + contract.CUT_MARGIN_DRAFT_PREFIX + "尾余 1 帧"
        self.write("cut_review.json", self.cut)
        with self.assertRaisesRegex(contract.ContractError, "sha256"):
            contract.verify(self.work)
        self.verify_historical_lock(lock, "cut_review.json", "仍为待复核草案")
        self.assert_new_gates_reject("tail_margin_exception 仍为待复核草案")
        row["tail_margin_exception"] = "锁后修改"
        self.write("cut_review.json", self.cut)
        with self.assertRaisesRegex(contract.ContractError, "sha256"):
            contract.verify(self.work)

    def test_extra_unselected_candidate_cannot_bypass_f1_using_cached_rough(self):
        lock = contract.freeze(self.work)
        structure = json.loads((self.work / "structure.json").read_text(encoding="utf-8"))
        other = {**structure["hook_candidates"][0], "candidate_id": "unregistered"}
        structure["hook_candidates"].append(other)
        self.write("structure.json", structure)
        self.assert_new_gates_reject("未登记在 content_plan.hook_candidates")
        self.verify_historical_lock(lock, "structure.json", "未登记")


if __name__ == "__main__":
    unittest.main()
