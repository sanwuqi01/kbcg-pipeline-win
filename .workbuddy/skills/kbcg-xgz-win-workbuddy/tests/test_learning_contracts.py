#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from fractions import Fraction
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "脚本"
sys.path.insert(0, str(SCRIPTS))

from expression_review_contract import (  # noqa: E402
    ExpressionReviewError,
    build_review,
    discover_pause_candidates,
    validate_review,
)
import decision_contract  # noqa: E402
from caption_boundary_contract import (  # noqa: E402
    CaptionBoundaryError,
    clen,
    max_chars_for_aspect,
    load_workspace_terms,
    resolve_bridge_exemptions,
    validate_atomic_boundaries,
    validate_card_sequence,
)
from jianying_contract import (  # noqa: E402
    caption_profile as jianying_caption_profile,
    project_card_timerange,
)
from fcpxml_packaging_contract import load_final_cut_packaging  # noqa: E402
from media_contract import (  # noqa: E402
    build_final_cut_color_contract,
    caption_profile,
    fcpxml_color_space,
    fcpxml_shadow_attributes,
)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LEARNER = load_module("fcpxml_feedback", SCRIPTS / "l1_学习用户精调XML.py")
SCORER = load_module("training_regression", SCRIPTS / "l2_训练回归评分.py")
CUT_REVIEW = load_module("cut_review", SCRIPTS / "p2b_生成切口清单.py")
DRAFT_ROOT_LOCATOR = load_module(
    "jianying_draft_root", SCRIPTS / "p4j_定位剪映草稿根.py"
)
MEDIA_DELIVERY = load_module(
    "jianying_media_delivery", SCRIPTS / "p4j_准备交付素材.py"
)


class JianyingDraftRootTests(unittest.TestCase):
    def make_root(self, base: Path, label: str, mtime: float) -> Path:
        root = base / label / "JianyingPro/User Data/Projects/com.lveditor.draft"
        root.mkdir(parents=True)
        meta = root / "root_meta_info.json"
        meta.write_text(json.dumps({
            "root_path": str(root.resolve()),
            "all_draft_store": [],
            "draft_ids": 0,
        }), encoding="utf-8")
        os.utime(meta, (mtime, mtime))
        return root.resolve()

    def test_explicit_root_wins(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            old = self.make_root(base, "old", 100)
            new = self.make_root(base, "new", 200)
            selected = DRAFT_ROOT_LOCATOR.choose_root(
                {old, new}, explicit=old, now=300
            )
            self.assertEqual(selected, old)

    def test_running_root_wins_over_saved_root(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            saved = self.make_root(base, "saved", 200)
            running = self.make_root(base, "running", 100)
            selected = DRAFT_ROOT_LOCATOR.choose_root(
                {saved, running}, running={running}, saved=saved, now=300
            )
            self.assertEqual(selected, running)

    def test_recent_custom_root_wins_over_stale_saved_root(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            saved = self.make_root(base, "saved", 100)
            custom = self.make_root(base, "custom", 995)
            selected = DRAFT_ROOT_LOCATOR.choose_root(
                {saved, custom}, saved=saved, now=1000
            )
            self.assertEqual(selected, custom)

    def test_saved_root_is_fallback_when_no_root_is_recent(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            saved = self.make_root(base, "saved", 100)
            other = self.make_root(base, "other", 200)
            selected = DRAFT_ROOT_LOCATOR.choose_root(
                {saved, other}, saved=saved, now=10000
            )
            self.assertEqual(selected, saved)

    def test_bounded_scan_finds_nonstandard_install_location(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            custom = self.make_root(base, "external/custom/location", 100)
            self.assertIn(custom, DRAFT_ROOT_LOCATOR.bounded_scan(base))

    def test_initialized_but_unwritable_is_not_reported_as_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.make_root(Path(temp), "denied", 100)
            with mock.patch.object(DRAFT_ROOT_LOCATOR.os, "access", return_value=False):
                result = DRAFT_ROOT_LOCATOR.inspect_root(root)
            self.assertTrue(result["structure_valid"])
            self.assertEqual(result["status"], "current_process_write_denied")

    def test_choose_root_reports_permission_instead_of_reinitialize(self):
        denied = Path("/tmp/denied/com.lveditor.draft")
        inspections = {
            denied: {
                "path": str(denied),
                "status": "current_process_write_denied",
                "structure_valid": True,
            }
        }
        with self.assertRaises(SystemExit) as caught:
            DRAFT_ROOT_LOCATOR.choose_root(set(), inspections=inspections)
        self.assertIn("不要重复创建空白草稿", str(caught.exception))


class JianyingMediaDeliveryTests(unittest.TestCase):
    def test_downloads_is_a_managed_copy_risk(self):
        source = Path.home() / "Downloads" / "sample.mov"
        self.assertEqual(MEDIA_DELIVERY.protected_reason(source), "downloads")

    def test_safe_source_keeps_original_in_auto_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "source.mov"
            source.write_bytes(b"same-media")
            draft_root = base / "Projects/com.lveditor.draft"
            draft_root.mkdir(parents=True)
            with mock.patch.object(MEDIA_DELIVERY, "protected_reason", return_value=None):
                result = MEDIA_DELIVERY.prepare_source(
                    {"id": "source", "path": str(source)}, draft_root, "auto"
                )
            self.assertEqual(result["mode"], "reference_original")
            self.assertEqual(result["delivery_path"], str(source.resolve()))
            self.assertFalse(result["runtime_access_risk"])

    def test_managed_copy_preserves_hash_and_original(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "source.mov"
            source.write_bytes(b"managed-media")
            draft_root = base / "Projects/com.lveditor.draft"
            draft_root.mkdir(parents=True)
            result = MEDIA_DELIVERY.prepare_source(
                {"id": "source", "path": str(source)}, draft_root, "managed_copy"
            )
            target = Path(result["delivery_path"])
            self.assertTrue(source.is_file())
            self.assertTrue(target.is_file())
            self.assertEqual(MEDIA_DELIVERY.sha256(source), MEDIA_DELIVERY.sha256(target))
            self.assertNotEqual(source.resolve(), target.resolve())


class JianyingRuntimeStateTests(unittest.TestCase):
    def test_runtime_report_is_the_only_way_to_mark_complete(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "jianying_structural_verification.json").write_text(
                json.dumps({
                    "schema": "kbcg-xgz/jianying_structural_verification@1",
                    "structural_verified": True,
                    "draft_path": str(work / "draft"),
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (work / "run_manifest_jianying.json").write_text(
                json.dumps({
                    "schema": "kbcg-xgz/run_manifest@2",
                    "status": "action_required",
                    "complete": False,
                    "delivery_state": "complete_structural",
                    "steps": [],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS / "p4j_记录剪映实机验收.py"),
                    str(work),
                    "--material-bin-visible", "yes",
                    "--timeline-media-accessible", "yes",
                    "--preview-frame-visible", "yes",
                    "--evidence-note", "测试中已打开剪映草稿并逐项检查",
                ],
                check=False,
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads((work / "run_manifest_jianying.json").read_text())
            self.assertTrue(manifest["complete"])
            self.assertEqual(manifest["delivery_state"], "complete_runtime_verified")

    def test_runtime_failure_stays_in_action_required(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "jianying_structural_verification.json").write_text(
                json.dumps({"structural_verified": True, "draft_path": str(work / "draft")}),
                encoding="utf-8",
            )
            (work / "run_manifest_jianying.json").write_text(
                json.dumps({
                    "schema": "kbcg-xgz/run_manifest@2",
                    "status": "action_required",
                    "complete": False,
                    "steps": [],
                }),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS / "p4j_记录剪映实机验收.py"),
                    str(work),
                    "--material-bin-visible", "no",
                    "--timeline-media-accessible", "no",
                    "--preview-frame-visible", "no",
                    "--evidence-note", "测试中确认剪映无权读取素材",
                ],
                check=False,
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads((work / "run_manifest_jianying.json").read_text())
            self.assertFalse(manifest["complete"])
            self.assertEqual(manifest["status"], "action_required")
            self.assertEqual(manifest["delivery_state"], "relink_required")


class CaptionProfileTests(unittest.TestCase):
    def test_portrait_4k_profile_matches_user_calibration(self):
        profile = caption_profile(2160, 3840)
        self.assertEqual(profile["font_size"], 52)
        self.assertEqual(profile["xml_y"], -190)
        self.assertEqual(
            fcpxml_shadow_attributes(profile),
            {
                "shadowColor": "0 0 0 0.75",
                "shadowOffset": "2 315",
                "shadowBlurRadius": "0.63",
            },
        )

    def test_other_profiles_do_not_inherit_portrait_4k_shadow(self):
        self.assertEqual(fcpxml_shadow_attributes(caption_profile(1080, 1920)), {})

    def test_jianying_portrait_4k_is_user_confirmed(self):
        profile = jianying_caption_profile(2160, 3840)
        self.assertEqual(profile["font_size"], 14.0)
        self.assertEqual(profile["transform_y"], -0.3791667)
        self.assertEqual(profile["evidence_status"], "user_confirmed")

    def test_confirmed_jianying_profiles_are_explicit(self):
        self.assertEqual(
            jianying_caption_profile(1080, 1920)["evidence_status"],
            "user_confirmed",
        )
        self.assertEqual(
            jianying_caption_profile(3840, 2160)["evidence_status"],
            "user_confirmed",
        )


class PackagingAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.cards = [
            {
                "si": index,
                "card_index": 0,
                "text": f"第{index}张字幕包含重点词" if index == 0 else f"第{index}张普通字幕",
                # P2 候选必须被忽略，除非 P5 显式登记。
                "keyword": "重点词",
            }
            for index in range(20)
        ]

    def test_final_cut_has_no_implicit_packaging(self):
        plan = load_final_cut_packaging(self.work, self.cards)
        self.assertEqual(plan["selected"], {})
        self.assertIsNone(plan["top_title"])

    def test_final_cut_uses_only_explicit_sparse_packaging(self):
        payload = {
            "schema": "final-cut-packaging@1",
            "delivery_branch": "final-cut",
            "highlight_cards": [
                {
                    "si": 0,
                    "card_index": 0,
                    "text": "第0张字幕包含重点词",
                    "keyword": "重点词",
                    "reason": "核心命题",
                }
            ],
            "top_title": {"text": "明确标题", "reason": "用户授权"},
        }
        (self.work / "final_cut_packaging.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        plan = load_final_cut_packaging(self.work, self.cards)
        self.assertEqual(plan["selected"][(0, 0)]["keyword"], "重点词")
        self.assertEqual(plan["top_title"]["text"], "明确标题")
        self.assertEqual(plan["ratio"], 0.05)

    def test_final_cut_rejects_dense_highlights(self):
        payload = {
            "schema": "final-cut-packaging@1",
            "delivery_branch": "final-cut",
            "highlight_cards": [
                {
                    "si": index,
                    "card_index": 0,
                    "text": self.cards[index]["text"],
                    "keyword": "重点词" if index == 0 else "普通字幕",
                    "reason": "错误地铺满重点",
                }
                for index in range(2)
            ],
        }
        (self.work / "final_cut_packaging.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            load_final_cut_packaging(self.work, self.cards)

    def test_final_cut_generator_does_not_promote_p2_candidates(self):
        source = (SCRIPTS / "p4f_出FCPXML.py").read_text(encoding="utf-8")
        self.assertIn("load_final_cut_packaging", source)
        self.assertNotIn("TITLE_TOP = plan.get('title')", source)
        self.assertNotIn("kw = c.get('keyword')", source)


class CapabilityBoundaryTests(unittest.TestCase):
    def test_multi_source_raw_ai_boundary_is_explicit(self):
        routing = (ROOT / "references" / "material-routing.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("single_speaker_multi_source", routing)
        self.assertIn("原始多文件 AI 粗剪", routing)
        self.assertIn("新建 Final Cut", routing)

    def test_portrait_4k_jianying_needs_no_second_confirmation(self):
        stages = (ROOT / "references" / "stage-boundaries.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("2160×3840", stages)
        self.assertIn("不再设置二次用户确认闸门", stages)

    def test_default_flow_does_not_pause_for_rough_cut_review(self):
        skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("不导出粗剪审核版", skill)
        self.assertIn("直接生成并登记剪映原生草稿箱最终版", skill)

    def test_jianying_finalizer_uses_dynamic_draft_root(self):
        finalizer = (SCRIPTS / "finalize_jianying.sh").read_text(encoding="utf-8")
        self.assertIn("p4j_定位剪映草稿根.py", finalizer)
        self.assertNotIn(
            'DRAFT_ROOT="$HOME/Movies/JianyingPro/User Data/Projects/com.lveditor.draft"',
            finalizer,
        )

    def test_jianying_finalizer_stops_at_structural_completion(self):
        finalizer = (SCRIPTS / "finalize_jianying.sh").read_text(encoding="utf-8")
        self.assertIn("p4j_准备交付素材.py", finalizer)
        self.assertIn("--delivery-state complete_structural", finalizer)
        self.assertIn("complete=false", finalizer)

    def test_jianying_runtime_completion_requires_three_checks(self):
        runtime = (SCRIPTS / "p4j_记录剪映实机验收.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("material_bin_visible", runtime)
        self.assertIn("timeline_media_accessible", runtime)
        self.assertIn("preview_frame_visible", runtime)
        self.assertIn("complete_runtime_verified", runtime)


class CaptionBoundaryTests(unittest.TestCase):
    def test_asr_word_and_english_token_cannot_be_split(self):
        with self.assertRaises(CaptionBoundaryError):
            validate_atomic_boundaries(
                "你也可以让", ["你", "也可以", "让"], ["你也", "可以让"]
            )
        with self.assertRaises(CaptionBoundaryError):
            validate_atomic_boundaries(
                "教你做IP的账号", ["教", "你", "做", "IP", "的", "账", "号"],
                ["教你做I", "P的账号"],
            )

    def test_semantic_cut_at_atomic_edge_passes(self):
        validate_atomic_boundaries(
            "推荐一些教你做IP的账号",
            ["推", "荐", "一些", "教", "你", "做", "IP", "的", "账", "号"],
            ["推荐一些", "教你做IP的账号"],
        )

    def test_p3_and_final_cut_verifier_require_zero_first_card_gap(self):
        p3 = (SCRIPTS / "p3_分卡.py").read_text(encoding="utf-8")
        verifier = (SCRIPTS / "p4f_验收.py").read_text(encoding="utf-8")
        self.assertIn("first_f = tl['tl_in_f']", p3)
        self.assertIn("max_first_gap = 0", verifier)

    def test_char_level_medical_and_compound_terms_cannot_be_split(self):
        with self.assertRaises(CaptionBoundaryError):
            validate_atomic_boundaries(
                "那是好白带呢",
                list("那是好白带呢"),
                ["那是好白", "带呢"],
            )
        with self.assertRaises(CaptionBoundaryError):
            validate_atomic_boundaries(
                "生育力保护加码",
                list("生育力保护加码"),
                ["生育力保", "护加码"],
            )
        validate_atomic_boundaries(
            "生育力保护加码",
            list("生育力保护加码"),
            ["生育力", "保护加码"],
        )
        # 交集型歧义保护：跨词偶合的「医生」「保护」不得误判合法句法切点
        validate_atomic_boundaries(
            "看中医生殖调理",
            list("看中医生殖调理"),
            ["看中医", "生殖调理"],
        )
        validate_atomic_boundaries(
            "走医保护理通道",
            list("走医保护理通道"),
            ["走医保", "护理通道"],
        )

    def test_quantity_and_unit_spans_cannot_be_split(self):
        for text, bad_cards in (
            ("大概10个厘米长", ["大概10个厘", "米长"]),
            ("大概10个厘米长", ["大概10", "个厘米长"]),
            ("备孕3个月了", ["备孕3个", "月了"]),
            ("禁欲2-4天最准", ["禁欲2-4", "天最准"]),
            ("今天讲第一步", ["今天讲第", "一步"]),
        ):
            with self.assertRaises(CaptionBoundaryError, msg=f"{text}: {bad_cards}"):
                validate_atomic_boundaries(text, list(text), bad_cards)

    def test_card_sequence_blocks_orphans_and_dangling_particles(self):
        for bad_cards in (
            ["很多人用上AI", "了"],
            ["它是好白", "带"],
            ["但是唯一能让我记住", "的话可能符合几点"],
            ["不见得每一个小区", "的保安都会记住"],
            ["今天全部做完", "了之后再看"],
            ["你觉得这样可以", "吗或者换一种"],
        ):
            with self.assertRaises(CaptionBoundaryError, msg=str(bad_cards)):
                validate_card_sequence(bad_cards)

        # 独立语气/拍点单字、多音实词起首允许通过；桥接只豁免孤字。
        validate_card_sequence(["怎么把它拆开来", "好", "你拆开完之后"])
        validate_card_sequence(["上周干了啥", "啪", "一堆"])
        validate_card_sequence(["这件事", "的确需要重视"])
        validate_card_sequence(["大家先", "了解清楚流程"])
        validate_card_sequence(["胚胎", "着床非常顺利"])
        with self.assertRaises(CaptionBoundaryError):
            validate_card_sequence(["教你做IP", "的"], bridged_indices={1})
        validate_card_sequence(["的", "账号怎么起"], bridged_indices={0})
        with self.assertRaises(CaptionBoundaryError):
            validate_card_sequence(["教你做IP", "的账号怎么起"], bridged_indices={1})
        with self.assertRaises(CaptionBoundaryError):
            validate_card_sequence(["这就是", "是"])
        for head in ("着凉了", "着火了"):
            validate_card_sequence(["当心", head])
        with self.assertRaisesRegex(CaptionBoundaryError, "助词「了」"):
            validate_card_sequence(["今天做完", "了之后"], bridged_indices={1})

    def test_bridge_contract_checks_all_endpoints(self):
        keys = ["a", "b", "c"]
        texts = {"a": ["前", "末"], "b": ["首"], "c": ["后"]}
        bridge = {"left_text": "末", "right_text": "首", "reason": "跨段续句"}
        bridged, specs = resolve_bridge_exemptions(keys, texts, {"a": {"bridge_to_next": bridge}})
        self.assertEqual(bridged, {"a": {1}, "b": {0}, "c": set()})
        self.assertEqual(specs[0]["right_key"], "b")
        for bad in (
            {"a": None},
            {"a": {"left_text": "末"}},
            {"a": {**bridge, "reason": ""}},
            {"a": {**bridge, "left_text": " 末"}},
            {"a": {**bridge, "right_text": "别"}},
            {"c": bridge},
            {"a": bridge, "b": {"left_text": "首", "right_text": "后", "reason": "续句"}},
        ):
            with self.assertRaises(CaptionBoundaryError, msg=str(bad)):
                resolve_bridge_exemptions(keys, texts, {k: {"bridge_to_next": v} for k, v in bad.items()})
        with self.assertRaises(CaptionBoundaryError):
            resolve_bridge_exemptions(keys, texts, {"a": {"bridge_to_next": bridge}}, max_chars=1)

    def test_caption_width_by_aspect(self):
        self.assertEqual(max_chars_for_aspect("portrait"), 10.0)
        self.assertEqual(max_chars_for_aspect("landscape"), 13.0)
        self.assertEqual(clen("中文AB"), 3.0)

    def test_jianying_rejects_unmerged_single_char_bridge(self):
        module = load_module("jianying_draft_bridge", SCRIPTS / "p4j_出剪映草稿.py")
        bridge = {"left_text": "的", "right_text": "今天"}
        with self.assertRaisesRegex(SystemExit, "剪映当前不合并 bridge_to_next"):
            module.reject_unmerged_single_char_bridges({"bridges": [{"left_text": "今天", "right_text": "的"}]})
        module.reject_unmerged_single_char_bridges({"bridges": [{**bridge, "left_text": "好"}]})
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "config.json").write_text("{}", encoding="utf-8")
            (work / "rough_segments.json").write_text("[{}]", encoding="utf-8")
            (work / "captions_plan.json").write_text(json.dumps({"bridges": [bridge]}), encoding="utf-8")
            with mock.patch.object(sys, "argv", ["p4j", temp, "--draft-root", temp]), \
                 self.assertRaisesRegex(SystemExit, "剪映当前不合并 bridge_to_next"):
                module.main()

    def test_bridge_width_matches_portrait_and_landscape_at_three_entries(self):
        left, right = "我们先来看看", "你应该知道吗"
        texts = {"L01.1": left, "L02.1": right}
        cards = {
            "L01.1": {"cards": [[left, ""]],
                      "bridge_to_next": {"left_text": left, "right_text": right, "reason": "续句"}},
            "L02.1": [[right, ""]],
        }
        contract = {"segments": [
            {"key": key, "text": value, "word_texts": list(value)} for key, value in texts.items()
        ]}
        rotated_video = {"width": 1080, "height": 1920, "rotation": 90,
                         "encoded_width": 1920, "encoded_height": 1080}
        for aspect, video, rejected in (("portrait", {}, True), ("landscape", {}, False),
                                        ("landscape", rotated_video, True)):
            with self.subTest(aspect=aspect, video=video), tempfile.TemporaryDirectory() as temp:
                work = Path(temp)
                words = []
                rough = []
                for si, (key, value) in enumerate(texts.items()):
                    segment_words = []
                    for ci, char in enumerate(value):
                        pos = si * 6 + ci
                        start = pos * 0.2
                        ct = [{"c": char, "s": start, "e": start + 0.18}]
                        segment_words.append({"i": pos, "w": char, "align_text": char, "char_times": ct})
                        words.append({"t": char, "ws": start, "we": start + 0.18,
                                      "align_text": char, "char_times": ct})
                    rough.append({"line": key.split(".")[0], "part": 1,
                                  "in": si * 1.2, "out": (si + 1) * 1.2,
                                  "in_f": si * 72, "out_f": (si + 1) * 72,
                                  "text": value, "words": segment_words,
                                  "_rough_structure": {"playback_key": key}})
                config = {"top_title": "", "media": {"video": video}}
                (work / "config.json").write_text(json.dumps(config), encoding="utf-8")
                (work / "word_track.json").write_text(json.dumps({"aspect": aspect, "words": words}), encoding="utf-8")
                (work / "rough_segments.json").write_text(json.dumps(rough), encoding="utf-8")
                (work / "cards.json").write_text(json.dumps(cards), encoding="utf-8")
                with mock.patch.object(decision_contract, "validate_rough_workspace",
                                       return_value={"_rough_contract": contract}):
                    if rejected:
                        with self.assertRaisesRegex(decision_contract.ContractError, "超过单行上限 10"):
                            decision_contract.validate_workspace(work)
                    else:
                        self.assertEqual(decision_contract.validate_workspace(work)["card_count"], 2)
                for script in ("核断点.py", "p3_分卡.py"):
                    args = [sys.executable, "-B", str(SCRIPTS / script), temp]
                    if script == "核断点.py":
                        args.append("--json")
                    result = subprocess.run(args, capture_output=True, text=True)
                    self.assertEqual(result.returncode != 0, rejected, (script, result.stdout, result.stderr))
                    if rejected:
                        self.assertIn("超过单行上限 10", result.stdout + result.stderr)

    def test_breakpoint_flags_sole_unbridged_single_char_segment(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "word_track.json").write_text('{"aspect":"portrait"}', encoding="utf-8")
            texts = ("的", "好", "带", "过来")
            rough = [
                {"line": i, "part": 1, "text": text, "words": [{"w": text}]}
                for i, text in enumerate(texts)
            ]
            cards = {f"{i}.1": [[text, ""]] for i, text in enumerate(texts)}
            cards["2.1"] = {"cards": cards["2.1"], "bridge_to_next": {
                "left_text": "带", "right_text": "过来", "reason": "跨段续句",
            }}
            (work / "rough_segments.json").write_text(json.dumps(rough), encoding="utf-8")
            (work / "cards.json").write_text(json.dumps(cards), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "核断点.py"), temp, "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0)
            orphan = json.loads(result.stdout)["problems"]["orphan_card"]
            self.assertEqual([item["card"] for item in orphan], ["的"])
            self.assertIn("退回粗剪或检查桥接", orphan[0]["hint"])

    def test_three_entry_points_apply_same_bridge_checks(self):
        texts = {"L1.1": "今天做完了之后", "L2.1": "休息一下"}
        contract = {"segments": [
            {"key": key, "text": text, "word_texts": list(text)} for key, text in texts.items()
        ]}
        rough = [
            {"_rough_structure": {"playback_key": key}, "text": text,
             "words": [{"w": ch} for ch in text]} for key, text in texts.items()
        ]
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "word_track.json").write_text("{}", encoding="utf-8")
            (work / "rough_segments.json").write_text(json.dumps(rough), encoding="utf-8")
            (work / "config.json").write_text("{}", encoding="utf-8")
            for left, expected_error in ((" 了之后", "精确"), ("了之后", "助词「了」")):
                cards = {
                    "L1.1": {"cards": [["今天做完", ""], ["了之后", ""]],
                             "bridge_to_next": {"left_text": left, "right_text": "休息一下",
                                                "reason": "跨段续句"}},
                    "L2.1": [["休息一下", ""]],
                }
                with self.subTest(left=left):
                    with self.assertRaisesRegex(decision_contract.ContractError, expected_error):
                        decision_contract.validate_cards(cards, contract)
                    (work / "cards.json").write_text(json.dumps(cards), encoding="utf-8")
                    for script in ("核断点.py", "p3_分卡.py"):
                        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / script), temp],
                                                capture_output=True, text=True)
                        self.assertNotEqual(result.returncode, 0, script)
                        self.assertIn(expected_error, result.stdout + result.stderr, script)

    def test_ascii_quantity_and_explicit_term_guards(self):
        for words in (["HLA", "B27"], ["20", "26"]):
            with self.subTest(words=words), self.assertRaises(CaptionBoundaryError):
                validate_atomic_boundaries("".join(words), words, words)
        validate_atomic_boundaries("这类腰痛经常复发", list("这类腰痛经常复发"), ["这类腰痛", "经常复发"])
        validate_atomic_boundaries("AIOK", ["AI", "OK"], ["AI", "OK"])
        for left, right in (("最少3", "年才够"), ("备孕三", "天了"), ("等待三", "年")):
            text = left + right
            with self.subTest(text=text), self.assertRaises(CaptionBoundaryError):
                validate_atomic_boundaries(text, list(text), [left, right])
        validate_atomic_boundaries("想要美白带妆", list("想要美白带妆"), ["想要美白", "带妆"])
        with self.assertRaises(CaptionBoundaryError):
            validate_atomic_boundaries("女孩子宫偏小", list("女孩子宫偏小"),
                                       ["女孩子", "宫偏小"])
        with self.assertRaises(CaptionBoundaryError):
            validate_atomic_boundaries("想要美白带妆", list("想要美白带妆"),
                                       ["想要美白", "带妆"], extra_terms=["白带"])

    def test_breakpoint_cli_soft_head_and_explicit_terms(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)

            def check(rows, *args):
                (work / "cards.json").write_text(
                    json.dumps({"a": [[row, ""] for row in rows]}), encoding="utf-8"
                )
                result = subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS / "核断点.py"), temp, "--json", *args],
                    capture_output=True, text=True,
                )
                return result.returncode, json.loads(result.stdout)["problems"]

            status, issues = check(["小心", "着凉了"])
            self.assertEqual(status, 0)
            self.assertEqual(issues["particle_head"][0]["card"], "着凉了")
            self.assertEqual(check(["想要美白", "带妆"], "--strict")[0], 0)
            for source in ("--terms", "custom_terms.json"):
                args = ["--terms", "白带"] if source == "--terms" else []
                if not args:
                    (work / source).write_text('["白带"]', encoding="utf-8")
                with self.subTest(source=source):
                    status, issues = check(["想要美白", "带妆"], *args)
                    self.assertEqual(status, 2)
                    self.assertIn("白带", issues["hard_contract"][0]["error"])

    def test_p3_end_to_end_enforces_boundary_and_custom_terms(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            text = "那是精索静脉曲张呢"
            words = []
            track_words = []
            for idx, ch in enumerate(text):
                s = round(idx * 0.25, 3)
                e = round(s + 0.22, 3)
                ct = [{"c": ch, "s": s, "e": e}]
                words.append({"i": idx, "w": ch, "align_text": ch, "char_times": ct})
                track_words.append({"t": ch, "ws": s, "we": e, "align_text": ch, "char_times": ct})
            (work / "config.json").write_text(json.dumps({"top_title": ""}), encoding="utf-8")
            (work / "word_track.json").write_text(
                json.dumps({"aspect": "portrait", "words": track_words, "voiced_spans": [[0.0, 2.5]]}, ensure_ascii=False),
                encoding="utf-8",
            )
            (work / "rough_segments.json").write_text(
                json.dumps([{
                    "line": "L01",
                    "part": 1,
                    "in": 0.0,
                    "out": 2.5,
                    "in_f": 0,
                    "out_f": 150,
                    "text": text,
                    "words": words,
                    "_rough_structure": {"playback_key": "L01.1"},
                }], ensure_ascii=False),
                encoding="utf-8",
            )
            (work / "custom_terms.json").write_text(
                json.dumps(["精索静脉曲张"], ensure_ascii=False), encoding="utf-8"
            )
            self.assertEqual(load_workspace_terms(work), ("精索静脉曲张",))

            def run_p3(card_rows):
                (work / "cards.json").write_text(
                    json.dumps({"L01.1": [[c, ""] for c in card_rows]}, ensure_ascii=False),
                    encoding="utf-8",
                )
                return subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS / "p3_分卡.py"), str(work)],
                    check=False,
                    capture_output=True,
                    text=True,
                )

            bad_term = run_p3(["那是精索静", "脉曲张呢"])
            self.assertNotEqual(bad_term.returncode, 0)
            self.assertIn("精索静脉曲张", bad_term.stdout + bad_term.stderr)

            bad_orphan = run_p3(["那是精索静脉曲张", "呢"])
            self.assertNotEqual(bad_orphan.returncode, 0)
            self.assertIn("单字孤卡", bad_orphan.stdout + bad_orphan.stderr)

            good = run_p3(["那是", "精索静脉曲张呢"])
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertTrue((work / "captions_plan.json").is_file())

    def test_user_approved_fcpxml_corpus_has_zero_false_positives(self):
        import xml.etree.ElementTree as ET

        sample_root = ROOT / "样本库"
        checked_files = 0
        checked_clips = 0
        known_true_positives = 0
        for xml_path in sorted(sample_root.rglob("*.fcpxml")):
            if xml_path.name.startswith(("AI", "P1_", "P2-P4", "G1_")) or any(
                tag in xml_path.name for tag in ("AI版", "AI初稿", "AI第", "共同长初稿")
            ):
                continue
            tree = ET.parse(xml_path)
            lane_counts: dict[str, int] = {}
            for title in tree.iter("title"):
                lane = title.attrib.get("lane")
                if lane and any(ts.text for ts in title.iter("text-style")):
                    lane_counts[lane] = lane_counts.get(lane, 0) + 1
            if not lane_counts:
                continue
            main_lane = max(lane_counts, key=lane_counts.get)
            has_base_captions = False
            for clip in tree.iter():
                if clip.tag not in ("asset-clip", "clip", "mc-clip", "sync-clip", "ref-clip", "gap"):
                    continue
                titles = [
                    "".join(ts.text or "" for ts in node.iter("text-style")).strip()
                    for node in clip.findall("title")
                    if node.attrib.get("lane") == main_lane
                ]
                titles = [t for t in titles if t and "\n" not in t]
                if not titles:
                    continue
                has_base_captions = True
                checked_clips += 1
                joined = "".join(titles)
                validate_atomic_boundaries(
                    joined, list(joined), titles, label=f"{xml_path.name}:{clip.attrib.get('offset', '')}"
                )
                if xml_path.name == "从怀疑到认可课程和团队.fcpxml" and (
                    "有价值的这种工具的|的一个地基吧" in "|".join(titles)
                ):
                    with self.assertRaisesRegex(CaptionBoundaryError, "以结构助词「的」起首"):
                        validate_card_sequence(titles, label=xml_path.name)
                    known_true_positives += 1
                else:
                    validate_card_sequence(titles, label=xml_path.name)
            if has_base_captions:
                checked_files += 1
        self.assertGreaterEqual(checked_files, 15)
        self.assertGreaterEqual(checked_clips, 50)
        self.assertEqual(known_true_positives, 1)


class ExpressionReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.track_path = self.work / "word_track.json"
        self.track = {
            "words": [
                {"t": "呢", "ws": 0.20, "we": 0.35},
                {"t": "方法", "ws": 0.36, "we": 0.80},
            ],
            "residual_candidates": [
                {
                    "residual_id": "R0000",
                    "block_index": 0,
                    "start": 0.0,
                    "end": 0.2,
                    "duration": 0.2,
                    "next_word_index": 0,
                    "next_word_text": "呢",
                }
            ],
        }
        self.track_path.write_text(
            json.dumps(self.track, ensure_ascii=False), encoding="utf-8"
        )
        self.keep = {"drop": [], "fix": [], "retain": [[0, 0, "设问", "保留语气"]]}
        (self.work / "keep.json").write_text(
            json.dumps(self.keep, ensure_ascii=False), encoding="utf-8"
        )

    def reviewed(self):
        data = build_review(
            self.track_path, self.track, self.work / "keep.json", self.keep
        )
        micro = data["micro_candidates"][0]
        micro.update(
            {
                "decision": "retain",
                "function": "question_rhythm",
                "caption_action": "show",
                "reason": "承担设问语气，删除会改变句子功能",
                "acoustic_review": "heard",
            }
        )
        residual = data["residual_candidates"][0]
        residual.update(
            {
                "decision": "breath_noise",
                "recognized_text": "",
                "reason": "听审为非语言呼吸",
                "acoustic_review": "heard",
            }
        )
        return data

    def test_completed_review_passes(self):
        summary = validate_review(
            self.reviewed(),
            track_path=self.track_path,
            track=self.track,
            keep=self.keep,
        )
        self.assertEqual(
            summary,
            {"micro": 1, "residual": 1, "pause": 0, "pause_compress": 0},
        )

    def test_pending_micro_is_blocked(self):
        data = self.reviewed()
        data["micro_candidates"][0]["decision"] = "pending"
        with self.assertRaises(ExpressionReviewError):
            validate_review(
                data, track_path=self.track_path, track=self.track, keep=self.keep
            )

    def test_meaningful_residual_must_return_to_transcript(self):
        data = self.reviewed()
        data["residual_candidates"][0].update(
            {"decision": "restore_text", "recognized_text": "所以"}
        )
        with self.assertRaises(ExpressionReviewError):
            validate_review(
                data, track_path=self.track_path, track=self.track, keep=self.keep
            )

    def test_retained_voice_cannot_hide_caption(self):
        data = self.reviewed()
        data["micro_candidates"][0]["caption_action"] = "hide"
        with self.assertRaises(ExpressionReviewError):
            validate_review(
                data, track_path=self.track_path, track=self.track, keep=self.keep
            )

    def test_pause_candidate_requires_explicit_functional_decision(self):
        self.track["words"][1]["ws"] = 1.00
        self.track_path.write_text(
            json.dumps(self.track, ensure_ascii=False), encoding="utf-8"
        )
        rows = discover_pause_candidates(self.track["words"], self.keep)
        self.assertEqual(len(rows), 1)
        self.assertGreaterEqual(rows[0]["source_gap_s"], 0.6)
        data = build_review(
            self.track_path, self.track, self.work / "keep.json", self.keep
        )
        data["micro_candidates"][0].update(
            {
                "decision": "retain",
                "function": "question_rhythm",
                "caption_action": "show",
                "reason": "承担设问语气",
                "acoustic_review": "heard",
            }
        )
        data["residual_candidates"][0].update(
            {
                "decision": "breath_noise",
                "recognized_text": "",
                "reason": "听审为呼吸",
                "acoustic_review": "heard",
            }
        )
        pause = data["pause_candidates"][0]
        pause.update(
            {
                "decision": "compress",
                "function": "thinking",
                "reason": "这是思考停顿",
                "acoustic_review": "heard",
            }
        )
        with self.assertRaises(ExpressionReviewError):
            validate_review(
                data, track_path=self.track_path, track=self.track, keep=self.keep
            )

    def test_keep_hash_change_invalidates_review(self):
        data = self.reviewed()
        changed = {**self.keep, "split_after": [0]}
        (self.work / "keep.json").write_text(
            json.dumps(changed, ensure_ascii=False), encoding="utf-8"
        )
        with self.assertRaises(ExpressionReviewError):
            validate_review(
                data, track_path=self.track_path, track=self.track, keep=changed
            )


class SampleAndLearningTests(unittest.TestCase):
    def test_all_runtime_samples_have_scopes(self):
        registry = decision_contract._sample_pair_registry()
        self.assertEqual(len(registry), 12)
        for sample in registry.values():
            self.assertTrue(sample["evidence_scopes"])
            self.assertIsInstance(sample["known_defects"], list)

    def test_real_xml_feedback_diffs_match_known_counts(self):
        cases = [
            (
                ROOT / "样本库/口播/C2897_尾音与切口密度/AI第2版.fcpxml",
                ROOT / "样本库/口播/C2897_尾音与切口密度/用户精调第2版.fcpxml",
                (65, 66),
            ),
            (
                ROOT / "样本库/口播/DSCF2925_普通人用好AI的三个思维/AI第4版_粗剪字幕.fcpxml",
                ROOT / "样本库/口播/DSCF2925_普通人用好AI的三个思维/用户精调版.fcpxml",
                (28, 40),
            ),
        ]
        for ai_path, user_path, counts in cases:
            report = LEARNER.build_report(ai_path, user_path)
            self.assertEqual(
                (
                    report["P1_rough_cut"]["ai_clip_count"],
                    report["P1_rough_cut"]["user_clip_count"],
                ),
                counts,
            )
            self.assertTrue(report["P1_rough_cut"]["changed"])
        c2897 = LEARNER.build_report(cases[0][0], cases[0][1])
        self.assertFalse(c2897["P0_media_project"]["changed"])

    def test_f1_orders_hard_gates_before_freeze(self):
        text = (SCRIPTS / "f1_粗剪验收冻结.sh").read_text(encoding="utf-8")
        order = [
            text.index("p1c_生成表达审查.py"),
            text.index("p1b_帧级验收.py"),
            text.index("p1q_决策质量闸门.py"),
            text.index('decision_contract.py\" freeze'),
            text.index('decision_contract.py\" verify'),
        ]
        self.assertEqual(order, sorted(order))


class DeliveryAndAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_unknown_color_requires_and_revalidates_final_cut_evidence(self):
        source = self.root / "unknown.mov"
        source.write_bytes(b"source-fingerprint")
        stat = source.stat()
        actual = {
            "path": str(source.resolve()),
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "duration": Fraction(10, 1),
            "width": 1920,
            "height": 1080,
            "rotation": 0,
            "frame_rate_raw": "60000/1001",
            "audio_sample_rate": 48000,
            "audio_channels": 2,
            "color_primaries": None,
            "color_transfer": None,
            "color_space": None,
        }
        with self.assertRaises(ValueError):
            fcpxml_color_space(actual)
        reference = self.root / "observed.fcpxml"
        reference.write_text(
            "<fcpxml><resources>"
            '<format id="r1" frameDuration="1001/60000s" width="1920" '
            'height="1080" colorSpace="1-1-1 (Rec. 709)"/>'
            '<asset id="r2" format="r1" duration="10s" audioRate="48000" '
            f'audioChannels="2"><media-rep src="{source.resolve().as_uri()}"/>'
            "</asset></resources></fcpxml>",
            encoding="utf-8",
        )
        contract = build_final_cut_color_contract(reference, actual)
        self.assertEqual(fcpxml_color_space(actual, contract), "1-1-1 (Rec. 709)")
        changed = {**actual, "mtime_ns": actual["mtime_ns"] + 1}
        with self.assertRaises(ValueError):
            fcpxml_color_space(changed, contract)
        reference.write_text(reference.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            fcpxml_color_space(actual, contract)

    def test_caption_projection_uses_segment_local_and_source_anchors(self):
        card = {
            "si": 0,
            "card_index": 0,
            "text": "测试",
            "sf": 0,
            "ef": 30,
            "local_sf": 0,
            "local_ef": 30,
            "source_sf": 600,
            "source_ef": 630,
        }
        result = project_card_timerange(
            card,
            {"tl_in_f": 0, "tl_out_f": 60},
            {"in_f": 600, "out_f": 660},
            2_000_000,
            1_000_000,
            "30/1",
        )
        self.assertEqual(result, {"start": 2_000_000, "duration": 500_000})
        with self.assertRaises(ValueError):
            project_card_timerange(
                {**card, "source_sf": 601},
                {"tl_in_f": 0, "tl_out_f": 60},
                {"in_f": 600, "out_f": 660},
                2_000_000,
                1_000_000,
                "30/1",
            )

    def test_p3_source_timing_is_not_penalized_by_p1_timeline_delta(self):
        base = {
            "norm": "同一字幕",
            "source": "same.mov",
            "source_anchors": [100.0],
            "styles": [],
            "effect": "Basic Title",
            "position": "0 -470",
        }
        generated = {"titles": [{**base, "timeline_start": 30.0, "timeline_end": 31.0}]}
        reference = {
            "titles": [
                {**base, "source_anchors": [103.0, 100.0], "timeline_start": 5.0, "timeline_end": 6.0}
            ]
        }
        _, _, timing, detail = SCORER.sequence_metrics(generated, reference)
        self.assertEqual(timing, 1.0)
        self.assertEqual(detail["timing_matches"], 1)

    def test_pause_cut_must_have_explicit_review_decision(self):
        left = {"words": [{"i": 3}]}
        right = {"words": [{"i": 4}]}
        with self.assertRaises(ValueError):
            CUT_REVIEW.edit_purpose(left, right, set(), set())
        self.assertEqual(
            CUT_REVIEW.edit_purpose(left, right, set(), {3}),
            "pause_compression",
        )


if __name__ == "__main__":
    unittest.main()
