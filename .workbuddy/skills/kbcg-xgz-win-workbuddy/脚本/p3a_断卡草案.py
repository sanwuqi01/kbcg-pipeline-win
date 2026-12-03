#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从冻结粗剪生成待语义复核的字幕断卡草案，不写正式 cards.json。

用法：p3a_断卡草案.py <工作目录> [--force]
草案只给出守恒、字宽及硬边界合格的候选；意群和关键词仍需 Agent 审阅。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from caption_boundary_contract import (
    ACOUSTIC_CH_RE,
    CaptionBoundaryError,
    atomic_spans,
    caption_aspect,
    caption_width,
    load_workspace_terms,
    max_chars_for_aspect,
    validate_card_sequence,
)
from 核断点 import SOFT_REVIEW_TERMS
from decision_contract import ContractError, validate_cards


OUTPUT_NAME = "cards.待复核草案.json"
# 只约束草案候选，不改变 p3 对人工已审 cards.json 的正式合同。
DRAFT_EXTRA_TERMS = (*SOFT_REVIEW_TERMS, "确定", "综合症")
STOP_PUNCTUATION = frozenset("。！？!?；;")
PAUSE_PUNCTUATION = frozenset("，,、：:")
CLOSING_PUNCTUATION = frozenset("，,、。！？!?；;：:)]}）】」』")
CLAUSE_STARTS = ("但是", "不过", "所以", "因为", "如果", "然后", "而且", "同时", "或者", "其实", "首先", "其次", "最后")
PARTICLE_ENDS = frozenset("呢吗吧啊呀哦")


class DraftError(ValueError):
    pass


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DraftError(f"无法读取 {path.name}: {exc}") from exc


def _segment_key(segment: dict, position: int) -> str:
    meta = segment.get("_rough_structure")
    playback_key = meta.get("playback_key") if isinstance(meta, dict) else None
    if isinstance(playback_key, str) and playback_key:
        return playback_key
    line, part = segment.get("line"), segment.get("part")
    if not isinstance(line, str) or not line or not isinstance(part, int) or isinstance(part, bool):
        raise DraftError(f"rough_segments.json[{position}] 缺合法播放键")
    return f"{line}.{part}"


def _boundary_score(text: str, end: int, width: float, limit: float) -> float:
    previous = text[end - 1]
    score = 0.0
    if text[end] in CLOSING_PUNCTUATION:
        score += 40
    elif previous in STOP_PUNCTUATION:
        score -= 42
    elif previous in PAUSE_PUNCTUATION:
        score -= 24
    elif previous in PARTICLE_ENDS:
        score -= 9
    elif text.startswith(CLAUSE_STARTS, end):
        score -= 16
    # 同样安全的断法中，尽量少留过短的卡。
    if width < limit * 0.48:
        score += 12
    return score


def draft_segment(text: str, word_texts: list[str], max_chars: float,
                  extra_terms: tuple[str, ...]) -> list[str]:
    if not text or "\n" in text or "\r" in text:
        raise DraftError("段文本为空或含换行")
    if any(not isinstance(word, str) for word in word_texts):
        raise DraftError("段词轴含非字符串词")
    if "".join(word_texts) != text:
        raise DraftError("段文本与词轴不守恒")
    try:
        spans = atomic_spans(text, word_texts, extra_terms=extra_terms)
    except CaptionBoundaryError as exc:
        raise DraftError(str(exc)) from exc
    safe = set(range(len(text) + 1))
    for start, end, _ in spans:
        safe.difference_update(range(start + 1, end))
    ordered = sorted(safe)
    candidates: dict[int, list[int]] = {}
    for pos, start in enumerate(ordered[:-1]):
        possible = []
        for end_pos in range(pos + 1, len(ordered)):
            end = ordered[end_pos]
            card = text[start:end]
            if caption_width(card) > max_chars:
                break
            if ACOUSTIC_CH_RE.search(card):
                possible.append(end)
        candidates[start] = possible

    # 从尾部向前求最优下一断点；每个状态仅保存数值与下一位置，长段不递归。
    best: dict[tuple[int, int], tuple[float, int | None]] = {}
    for start in reversed(ordered[:-1]):
        for end in candidates[start]:
            card = text[start:end]
            if end == len(text):
                best[(start, end)] = (0.0, None)
                continue
            cut_cost = 50 + _boundary_score(text, end, caption_width(card), max_chars)
            chosen: tuple[float, int | None] | None = None
            for next_end in candidates.get(end, []):
                tail = best.get((end, next_end))
                if tail is None:
                    continue
                try:
                    validate_card_sequence((card, text[end:next_end]))
                except CaptionBoundaryError:
                    continue
                score = cut_cost + tail[0]
                if chosen is None or score < chosen[0]:
                    chosen = (score, next_end)
            if chosen is not None:
                best[(start, end)] = chosen
    first = min((end for end in candidates[0] if (0, end) in best),
                key=lambda end: best[(0, end)][0], default=None)
    if first is None:
        raise DraftError(f"无法在 {max_chars:g} 字宽内安全切分「{text}」；每卡须保留完整词并含可对齐的发音字")
    cards = []
    start, end = 0, first
    while True:
        cards.append(text[start:end])
        following = best[(start, end)][1]
        if following is None:
            break
        start, end = end, following
    return cards


def build_draft(work: Path) -> dict:
    paths = {name: work / f"{name}.json" for name in ("rough_segments", "word_track", "config")}
    rough = _read_json(paths["rough_segments"])
    track = _read_json(paths["word_track"])
    config = _read_json(paths["config"])
    if not isinstance(rough, list) or not rough or not isinstance(track, dict) or not isinstance(config, dict):
        raise DraftError("rough_segments、word_track 或 config 结构非法")
    if not isinstance(track.get("words"), list) or not track["words"]:
        raise DraftError("word_track.json.words 缺失")
    try:
        aspect, aspect_source = caption_aspect(track, config)
        extra_terms = tuple(dict.fromkeys((*DRAFT_EXTRA_TERMS, *load_workspace_terms(work))))
    except CaptionBoundaryError as exc:
        raise DraftError(str(exc)) from exc
    max_chars = max_chars_for_aspect(aspect)
    cards: dict[str, list[list[str]]] = {}
    contract_rows: list[dict] = []
    for position, segment in enumerate(rough):
        if not isinstance(segment, dict):
            raise DraftError(f"rough_segments.json[{position}] 不是对象")
        key = _segment_key(segment, position)
        if key in cards:
            raise DraftError(f"重复播放键 {key}")
        words = segment.get("words")
        if not isinstance(words, list) or not words or any(not isinstance(w, dict) for w in words):
            raise DraftError(f"{key} 缺合法 words")
        word_texts = [w.get("w") for w in words]
        if not isinstance(segment.get("text"), str):
            raise DraftError(f"{key} 缺文本")
        try:
            texts = draft_segment(segment["text"], word_texts, max_chars, extra_terms)
        except DraftError as exc:
            raise DraftError(f"{key}: {exc}") from exc
        cards[key] = [[text, ""] for text in texts]
        contract_rows.append({"key": key, "text": segment["text"], "word_texts": word_texts})
    try:
        validate_cards(cards, {"segments": contract_rows},
                       extra_terms=extra_terms, max_chars=max_chars)
    except ContractError as exc:
        raise DraftError(f"正式分卡契约复验失败：{exc}") from exc
    for key, rows in cards.items():
        for text, _ in rows:
            if caption_width(text) > max_chars:
                raise DraftError(f"{key} 草案字宽复验失败：「{text}」")
            if not ACOUSTIC_CH_RE.search(text):
                raise DraftError(f"{key} 草案卡「{text}」缺可对齐的发音字")
    return {
        "status": "pending_semantic_review",
        "aspect": aspect,
        "aspect_source": aspect_source,
        "max_chars": max_chars,
        "cards": cards,
    }


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--force", action="store_true", help="显式覆盖已有草案")
    args = parser.parse_args()
    work = args.work.expanduser().resolve()
    output = work / OUTPUT_NAME
    if output.is_symlink():
        raise DraftError(f"{OUTPUT_NAME} 是符号链接，拒绝覆盖")
    if output.exists() and not args.force:
        raise DraftError(f"{OUTPUT_NAME} 已存在；如要重新生成，请显式使用 --force")
    payload = build_draft(work)
    stream = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=work,
                                         prefix=OUTPUT_NAME + ".", suffix=".tmp", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        if args.force:
            os.replace(temporary, output)
        elif os.name == "nt":
            os.rename(temporary, output)  # Windows 的 rename 在目标已存在时失败。
        else:
            os.link(temporary, output)
    except FileExistsError as exc:
        raise DraftError(f"{OUTPUT_NAME} 已存在，拒绝覆盖") from exc
    finally:
        temporary.unlink(missing_ok=True)
    print(f"✅ 待复核断卡草案：{output}（{sum(map(len, payload['cards'].values()))} 张）")
    print(f"   画幅依据：{payload['aspect_source']}；{payload['aspect']} / {payload['max_chars']:g} 字宽。")
    print("   请按语义逐卡复核、选择关键词，再另行写正式 cards.json 并运行核断点.py。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DraftError, OSError) as exc:
        print(f"⛔ p3a: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
