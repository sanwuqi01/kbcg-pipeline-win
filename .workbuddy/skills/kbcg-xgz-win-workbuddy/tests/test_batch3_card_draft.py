"""KBCG-09：断卡草案只提供可复核候选，不越过正式分卡闸口。"""
from __future__ import annotations

import hashlib
import json
import os
import wave
from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "脚本"
sys.path.insert(0, str(SCRIPTS))
from caption_boundary_contract import (  # noqa: E402
    CaptionBoundaryError,
    caption_width,
    validate_atomic_boundaries,
    validate_card_sequence,
)
from expression_review_contract import build_review  # noqa: E402
from p3a_断卡草案 import DraftError, OUTPUT_NAME, build_draft  # noqa: E402


class CardDraftTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def write(self, name, data):
        (self.work / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def fixture(self, texts, *, aspect="portrait", word_lists=None):
        rows = []
        for index, text in enumerate(texts):
            words = (word_lists[index] if word_lists else list(text))
            rows.append({
                "line": "L01", "part": index,
                "text": text, "words": [{"w": word} for word in words],
                "_rough_structure": {"playback_key": f"L01.{index}"},
            })
        self.write("rough_segments.json", rows)
        self.write("word_track.json", {"aspect": aspect, "words": [{"t": ch} for t in texts for ch in t]})
        width, height = (1080, 1920) if aspect == "portrait" else (1920, 1080)
        self.write("config.json", {"media": {"video": {"width": width, "height": height}}})
        return rows

    def run_draft(self, *options, env=None):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "p3a_断卡草案.py"), str(self.work), *options],
            capture_output=True, text=True, encoding="utf-8", check=False, env=env,
        )

    def output(self):
        return json.loads((self.work / OUTPUT_NAME).read_text(encoding="utf-8"))

    def test_portrait_protects_terms_ascii_quantity_and_conserves_every_character(self):
        texts = [
            "我们现在去确定是否存在综合征。",
            "AMH达到300ml，接下来复查。",
            "这种综合症需要认真讨论。",
        ]
        rows = self.fixture(texts)
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = self.output()
        self.assertEqual(payload["status"], "pending_semantic_review")
        self.assertEqual(payload["max_chars"], 10.0)
        self.assertEqual(set(payload["cards"]), {"L01.0", "L01.1", "L01.2"})
        for i, row in enumerate(rows):
            cards = payload["cards"][f"L01.{i}"]
            card_texts = [item[0] for item in cards]
            self.assertEqual("".join(card_texts), row["text"])
            self.assertTrue(all(keyword == "" for _, keyword in cards))
            self.assertTrue(all(caption_width(card) <= 10 for card in card_texts))
            validate_atomic_boundaries(row["text"], [w["w"] for w in row["words"]],
                                       card_texts, extra_terms=("确定", "综合症"))
            validate_card_sequence(card_texts)
        self.assertTrue(any("确定" in card for card, _ in payload["cards"]["L01.0"]))
        self.assertTrue(any("综合征" in card for card, _ in payload["cards"]["L01.0"]))
        self.assertTrue(any("AMH" in card for card, _ in payload["cards"]["L01.1"]))
        self.assertTrue(any("300ml" in card for card, _ in payload["cards"]["L01.1"]))
        self.assertFalse((self.work / "cards.json").exists())
        self.assertFalse((self.work / "captions_plan.json").exists())

    def test_prefers_punctuation_then_word_edges_in_long_sentence(self):
        text = "我们先确认检查结果，然后再讨论下一步治疗方案。"
        self.fixture([text])
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        cards = [item[0] for item in self.output()["cards"]["L01.0"]]
        self.assertEqual("".join(cards), text)
        self.assertTrue(any(card.endswith("，") for card in cards[:-1]), cards)
        self.assertTrue(all(caption_width(card) <= 10 for card in cards))

    def test_multi_character_asr_word_is_not_split(self):
        words = ["我们", "需要", "确认", "这个", "检查", "结果", "。"]
        self.fixture(["".join(words)], word_lists=[words])
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        cards = [item[0] for item in self.output()["cards"]["L01.0"]]
        validate_atomic_boundaries("".join(words), words, cards)

    def test_unequal_length_keep_fix_preserves_empty_word_slots(self):
        self.fixture(["我们复查"], word_lists=[["我们", "", "复查"]])
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output()["cards"]["L01.0"], [["我们复查", ""]])

    def test_split_asr_symbols_stay_with_technical_token(self):
        for token in ("C++", "C#"):
            with self.subTest(token=token):
                text = f"我们现在开始学习新{token}语言"
                self.fixture([text], word_lists=[list(text)])
                result = self.run_draft("--force")
                self.assertEqual(result.returncode, 0, result.stderr)
                cards = [card for card, _ in self.output()["cards"]["L01.0"]]
                self.assertEqual("".join(cards), text)
                self.assertTrue(any(token in card for card in cards), cards)
                for offset in range(1, len(token)):
                    cut = text.index(token) + offset
                    with self.assertRaisesRegex(CaptionBoundaryError, "不可拆单元"):
                        validate_atomic_boundaries(text, list(text), [text[:cut], text[cut:]])

    def test_punctuation_tail_cannot_be_a_card_without_a_pronounced_character(self):
        self.fixture(["先复查", "Electroencephalogram？！"])
        result = self.run_draft()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("L01.1", result.stderr)
        self.assertIn("Electroencephalogram？！", result.stderr)
        self.assertIn("可对齐的发音字", result.stderr)
        self.assertFalse((self.work / OUTPUT_NAME).exists())

    def test_self_check_rejects_unprojectable_candidate(self):
        self.fixture(["先复查？！"])
        with patch("p3a_断卡草案.draft_segment", return_value=["先复查", "？！"]):
            with self.assertRaisesRegex(DraftError, "L01.0.*可对齐的发音字"):
                build_draft(self.work)

    def test_oversized_atomic_unit_fails_without_output(self):
        text = "超长不可拆分复合词超过十个汉字"
        self.fixture([text], word_lists=[[text]])
        result = self.run_draft()
        self.assertEqual(result.returncode, 2)
        self.assertIn("无法在 10 字宽内安全切分", result.stderr)
        self.assertFalse((self.work / OUTPUT_NAME).exists())

    def test_unbridged_single_character_segment_remains_reviewable(self):
        self.fixture(["的"])
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output()["cards"]["L01.0"], [["的", ""]])

    def test_legacy_aspect_uses_config_then_landscape_default(self):
        self.fixture(["检查结果需要讨论。"], aspect="portrait")
        track = json.loads((self.work / "word_track.json").read_text(encoding="utf-8"))
        del track["aspect"]
        self.write("word_track.json", track)
        self.assertEqual(self.run_draft().returncode, 0)
        self.assertEqual((self.output()["aspect"], self.output()["aspect_source"]),
                         ("portrait", "config.json.media.video"))
        self.write("config.json", {})
        self.assertEqual(self.run_draft("--force").returncode, 0)
        self.assertEqual((self.output()["aspect"], self.output()["aspect_source"]),
                         ("landscape", "legacy_default_landscape"))

    def test_square_config_uses_existing_landscape_classification(self):
        self.fixture(["检查结果需要讨论。"], aspect="landscape")
        self.write("config.json", {"media": {"video": {"width": 1080, "height": 1080}}})
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output()["max_chars"], 13.0)

    def test_long_segment_is_iterative(self):
        text = "检查结果需要讨论。" * 130
        self.fixture([text])
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        cards = [card[0] for card in self.output()["cards"]["L01.0"]]
        self.assertEqual("".join(cards), text)

    def rotated_fixture(self, text, encoded_width, encoded_height):
        aspect = "portrait" if encoded_height > encoded_width else "landscape"
        rows = self.fixture([text], aspect=aspect)
        video = {"encoded_width": encoded_width, "encoded_height": encoded_height, "rotation": 90,
                 "width": encoded_height, "height": encoded_width}
        config = {"media": {"video": video}}
        self.write("config.json", config)
        track_words = []
        for i, word in enumerate(rows[0]["words"]):
            char = word["w"]
            start, end = i / 4, (i + 1) / 4
            timing = {"align_text": char, "char_times": [{"c": char, "s": start, "e": end}]}
            word.update(i=i, **timing)
            track_words.append({"t": char, "ws": start, "we": end, "vs": start, "ve": end, **timing})
        rows[0].update({"in": 0, "out": len(text) / 4, "in_f": 0, "out_f": len(text) * 15})
        self.write("rough_segments.json", rows)
        track = {"aspect": aspect, "words": track_words}
        self.write("word_track.json", track)
        return config, track

    def draft_and_project(self):
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        draft = self.output()
        self.write("cards.json", draft["cards"])
        result = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "p3_分卡.py"), str(self.work)],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads((self.work / "captions_plan.json").read_text(encoding="utf-8"))
        return draft, plan

    def test_rotated_phone_draft_and_projection_use_display_dimensions(self):
        self.rotated_fixture("我们今天需要认真讨论检查结果", 1920, 1080)
        draft, plan = self.draft_and_project()
        self.assertEqual((draft["aspect"], draft["aspect_source"], draft["max_chars"]),
                         ("portrait", "config.json.media.video", 10))
        self.assertGreater(len(draft["cards"]["L01.0"]), 1)
        self.assertEqual(plan["aspect"], "portrait")
        self.assertEqual([card["text"] for card in plan["normal"]], [c[0] for c in draft["cards"]["L01.0"]])

    @unittest.skipUnless(find_spec("numpy"), "p1b 解码 WAV 需要 numpy")
    def test_rotated_landscape_twelve_character_card_passes_b6(self):
        text = "我们今天一起讨论检查结果"
        self.assertEqual(caption_width(text), 12)
        config, track = self.rotated_fixture(text, 1080, 1920)
        wav = (self.work / "_vad16k.wav").resolve()
        with wave.open(str(wav), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(3 * 16000 * 2))
        digest = hashlib.sha256(wav.read_bytes()).hexdigest()
        stat = wav.stat()
        cache = {"wav_sha256": digest, "source": {"path": str(wav), "bytes": stat.st_size,
                 "mtime_ns": stat.st_mtime_ns, "sha256_head64m": digest}}
        self.write("_vad16k.meta.json", cache)
        self.write("config.json", {**config, "proxy": str(wav)})
        track["audio_cache"] = cache
        self.write("word_track.json", track)
        keep = {"drop": []}
        self.write("keep.json", keep)
        self.write("expression_review.json", build_review(
            self.work / "word_track.json", track, self.work / "keep.json", keep))

        draft, plan = self.draft_and_project()
        self.assertEqual((draft["aspect"], draft["aspect_source"], draft["max_chars"]),
                         ("landscape", "config.json.media.video", 13))
        self.assertEqual(draft["cards"]["L01.0"], [[text, ""]])
        self.assertEqual(plan["aspect"], "landscape")
        self.assertEqual([card["text"] for card in plan["normal"]], [text])

        # 固定声学模型的输出，B6 读取 p3 实际写出的字幕计划。
        (self.work / "torch.py").write_text("def from_numpy(data): return data\n", encoding="utf-8")
        (self.work / "silero_vad.py").write_text(
            "def load_silero_vad(): return None\n"
            "def get_speech_timestamps(audio, *args, **kwargs): return [{'start': 0, 'end': len(audio)}]\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, "-X", "utf8", SCRIPTS / "p1b_帧级验收.py", self.work, "--captions"],
            env=dict(os.environ, PYTHONPATH=str(self.work)), capture_output=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("字幕单行可读(B6)", result.stdout)

    def test_invalid_word_axis_fails_closed(self):
        self.fixture(["今天讨论检查结果。"], word_lists=[["今天", None, "讨论"]])
        result = self.run_draft()
        self.assertEqual(result.returncode, 2)
        self.assertIn("非字符串词", result.stderr)
        self.fixture(["今天讨论检查结果。"], word_lists=[["今天", "讨论"]])
        result = self.run_draft()
        self.assertEqual(result.returncode, 2)
        self.assertIn("不守恒", result.stderr)
        self.assertFalse((self.work / OUTPUT_NAME).exists())

    def test_cp936_redirected_streams_emit_utf8_on_success_and_error(self):
        self.fixture(["我们复查"])
        env = {**os.environ, "PYTHONIOENCODING": "cp936:strict"}
        result = self.run_draft(env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("✅ 待复核断卡草案", result.stdout)
        self.assertEqual(self.output()["cards"]["L01.0"], [["我们复查", ""]])
        result = self.run_draft(env=env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("⛔ p3a:", result.stderr)

    def test_landscape_width_and_formal_files_are_untouched(self):
        text = "我们今天需要认真地讨论一下这个检查结果。"
        self.fixture([text], aspect="landscape")
        formal = self.work / "cards.json"
        formal.write_bytes(b"existing formal decision")
        result = self.run_draft()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(formal.read_bytes(), b"existing formal decision")
        payload = self.output()
        self.assertEqual(payload["max_chars"], 13.0)
        self.assertTrue(all(caption_width(item[0]) <= 13 for item in payload["cards"]["L01.0"]))
        before = (self.work / OUTPUT_NAME).read_bytes()
        result = self.run_draft()
        self.assertEqual(result.returncode, 2)
        self.assertEqual((self.work / OUTPUT_NAME).read_bytes(), before)
        self.assertEqual(self.run_draft("--force").returncode, 0)
        self.assertEqual(formal.read_bytes(), b"existing formal decision")


if __name__ == "__main__":
    unittest.main()
