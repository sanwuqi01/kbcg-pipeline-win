#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 rough_segments.json 生成逐切口听审模板；绝不代替实际听审。

用法：p2b_生成切口清单.py <工作目录>

每个最终播放段都要分别审核词头预卷和韵尾释放余量；只有前段
out_f 与后段 in_f 不连续或显式 split_after 的位置，才另外作为
真实删接/重排切口连续播放。脚本把检查初始化为 false，并拒绝覆盖
已有 cut_review.json。
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from expression_review_contract import pause_compress_boundaries
from decision_contract import (
    ANALYSIS_FPS,
    CUT_MARGIN_DRAFT_PREFIX,
    CUT_REVIEW_SCHEMA,
    HEAD_ROOM_TARGET_F,
    TAIL_ROOM_TARGET_F,
)



def key(row: dict[str, Any], pos: int) -> str:
    meta = row.get("_rough_structure")
    if isinstance(meta, dict):
        playback_key = meta.get("playback_key")
        if isinstance(playback_key, str) and playback_key:
            return playback_key
    line, part = row.get("line"), row.get("part")
    if not isinstance(line, str) or not isinstance(part, int) or isinstance(part, bool):
        raise ValueError(f"rough_segments[{pos}] 缺少合法 line/part")
    return f"{line}.{part}"


def atomic_json(path: Path, data: Any) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def acoustic_margins(row: dict[str, Any], pos: int) -> tuple[int, int, float]:
    starts: list[float] = []
    ends: list[float] = []
    for wi, word in enumerate(row.get("words") or []):
        if not isinstance(word, dict):
            raise ValueError(f"rough_segments[{pos}].words[{wi}] 不是对象")
        for ci, timing in enumerate(word.get("char_times") or []):
            if not isinstance(timing, dict):
                raise ValueError(
                    f"rough_segments[{pos}].words[{wi}].char_times[{ci}] 不是对象"
                )
            start, end = timing.get("s"), timing.get("e")
            if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
                raise ValueError(f"rough_segments[{pos}] 字级时码非法")
            starts.append(float(start))
            ends.append(float(end))
    if not starts:
        raise ValueError(f"rough_segments[{pos}] 没有可用字级声学时码")
    in_f, out_f = row.get("in_f"), row.get("out_f")
    if not isinstance(in_f, int) or not isinstance(out_f, int):
        raise ValueError(f"rough_segments[{pos}] 缺合法 in_f/out_f")
    first_f = math.floor(min(starts) * ANALYSIS_FPS + 1e-9)
    last_f = math.ceil(max(ends) * ANALYSIS_FPS - 1e-9)
    return first_f - in_f, out_f - last_f, max(ends)


def _word_boundary(word: Any, field: str) -> float | None:
    """相邻源词只采用词轴的实际时码；缺失时不猜测。"""
    if not isinstance(word, dict):
        return None
    value = word.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def _source_end_frame(config: Any) -> tuple[int, str] | None:
    if not isinstance(config, dict):
        return None
    full_us = config.get("full_us")
    if isinstance(full_us, int) and not isinstance(full_us, bool) and full_us > 0:
        return math.floor(full_us * ANALYSIS_FPS / 1_000_000), "config.full_us"
    media = config.get("media")
    duration = media.get("duration_s") if isinstance(media, dict) else None
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        duration = float(duration)
        if math.isfinite(duration) and duration > 0:
            return math.floor(duration * ANALYSIS_FPS + 1e-9), "config.media.duration_s"
    return None


def _drop_ranges(keep: dict[str, Any]) -> list[tuple[int, int]]:
    dropped: list[tuple[int, int]] = []
    rows = keep.get("drop", [])
    if not isinstance(rows, list):
        raise ValueError("keep.drop 必须是数组")
    for pos, item in enumerate(rows):
        if (
            not isinstance(item, list) or len(item) < 2
            or not all(isinstance(n, int) and not isinstance(n, bool) for n in item[:2])
            or item[0] < 0 or item[1] < item[0]
        ):
            raise ValueError(f"keep.drop[{pos}] 区间非法")
        dropped.append((item[0], item[1]))
    return dropped


def _voice_blocks(track: dict[str, Any] | None) -> list[tuple[float, float]] | None:
    if track is None or "voice_blocks" not in track:
        return None
    blocks = track["voice_blocks"]
    if not isinstance(blocks, list):
        raise ValueError("word_track.json.voice_blocks 必须是数组")
    parsed: list[tuple[float, float]] = []
    for pos, block in enumerate(blocks):
        if not isinstance(block, (list, tuple)) or len(block) != 2:
            raise ValueError(f"word_track.json.voice_blocks[{pos}] 区间非法")
        start, end = block
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0
            for value in (start, end)
        ) or end < start:
            raise ValueError(f"word_track.json.voice_blocks[{pos}] 时码非法")
        parsed.append((float(start), float(end)))
    return parsed


def _tail_anchor(row: dict[str, Any], fallback_i: Any, fallback_end: float) -> tuple[Any, float, str]:
    if "_p1_tail" not in row:
        return fallback_i, fallback_end, "旧粗剪未带 P1 末端证据，按末字 char_times 估算，并核对从当前切点起的 VAD 起点；"
    evidence = row["_p1_tail"]
    if not isinstance(evidence, dict):
        raise ValueError("rough_segments._p1_tail 必须是对象")
    index, end = evidence.get("last_word_i"), evidence.get("acoustic_end_s")
    if (
        not isinstance(index, int) or isinstance(index, bool)
        or isinstance(end, bool) or not isinstance(end, (int, float))
        or not math.isfinite(end) or end < 0
        or index not in [word.get("i") for word in row.get("words", []) if isinstance(word, dict)]
    ):
        raise ValueError("rough_segments._p1_tail 的末词下标/声学锚点非法")
    return index, float(end), f"P1 末词[{index}] _safe_tail 声学锚点={end:.6f}s；"


def _margin_draft(
    row: dict[str, Any], side: str, margin: int, words: list[Any] | None,
    drop_ranges: list[tuple[int, int]], source_end: tuple[int, str] | None,
    voice_blocks: list[tuple[float, float]] | None, acoustic_end: float,
) -> str:
    target = HEAD_ROOM_TARGET_F if side == "head" else TAIL_ROOM_TARGET_F
    if margin >= target:
        return ""
    segment_words = row.get("words") or []
    acoustic_words = [
        word for word in segment_words
        if isinstance(word, dict) and word.get("char_times")
    ]
    edge = acoustic_words[0] if side == "head" else acoustic_words[-1]
    index = edge.get("i") if isinstance(edge, dict) else None
    anchor_note = ""
    if side == "tail":
        index, acoustic_end, anchor_note = _tail_anchor(row, index, acoustic_end)
    cut_field = "in_f" if side == "head" else "out_f"
    cut = row[cut_field]
    intro = f"{CUT_MARGIN_DRAFT_PREFIX}段{'头' if side == 'head' else '尾'}实测 {margin} 帧，低于目标 {target} 帧；当前 {cut_field}={cut}。"
    if words is None:
        return intro + "word_track.json 不可用；无法核算相邻源词时码与 drop 边界，待补录并逐段听审签字。"
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(words):
        return intro + "段边词下标无效，无法计算源时码安全上界；先修正词轴，再听审签字。"

    neighbor = index - 1 if side == "head" else index + 1
    boundary: int | None = None
    source = ""
    source_note = ""
    if 0 <= neighbor < len(words):
        field = "we" if side == "head" else "ws"
        stamp = _word_boundary(words[neighbor], field)
        drop_text = "是" if any(start <= neighbor <= end for start, end in drop_ranges) else "否"
        if stamp is None:
            source_note = f"相邻源词[{neighbor}] keep.drop={drop_text}，{field} 时码不可用；"
            if side == "head":
                return intro + source_note + "无法计算安全上界，需核对词轴并听审签字。"
        else:
            boundary = (
                math.ceil(stamp * ANALYSIS_FPS - 1e-9)
                if side == "head" else math.floor(stamp * ANALYSIS_FPS + 1e-9)
            )
            source = (
                f"相邻源词[{neighbor}]「{words[neighbor].get('t', '')}」"
                f" keep.drop={drop_text}，{field}={stamp:.6f}s"
            )
    elif side == "head":
        boundary, source = 0, "源素材起点 0s"
    else:
        if source_end is None:
            source_note = "没有下一源词，素材时长不可用；无法计算素材尾安全上界；"
        else:
            boundary, source = source_end
            source = f"源素材尾（{source}）第 {boundary} 帧"

    bound_name = "词时码参考最早 in_f" if side == "head" else "词时码参考最晚 out_f"
    word_boundary = boundary
    vad_note = ""
    if side == "tail":
        if source_end is not None and neighbor < len(words):
            source_frame, source_label = source_end
            source_note += f"源素材尾（{source_label}）第 {source_frame} 帧；"
            boundary = min(boundary, source_frame) if boundary is not None else source_frame
        if voice_blocks is None:
            vad_note = "word_track.voice_blocks 不可用，VAD 上界待核对；"
        else:
            # 旧段无法重建 P1 当时的精确锚点。即使字尾偏晚，现有 out_f
            # 及之后的起音也可能正是 P1 的上界，不能把它当作可延长的静音。
            threshold = acoustic_end + 0.01
            legacy_segment = "_p1_tail" not in row
            next_voice_start = min(
                (start for start, _ in voice_blocks
                 if start > threshold or (legacy_segment and math.floor(start * ANALYSIS_FPS + 1e-9) >= cut)),
                default=None,
            )
            if next_voice_start is None:
                vad_note = "声学锚点 + 0.01s 后无下一 VAD 起点；"
            else:
                vad_boundary = math.floor(next_voice_start * ANALYSIS_FPS + 1e-9)
                vad_note = (
                    f"下一 VAD 起点={next_voice_start:.6f}s → VAD 参考最晚 out_f={vad_boundary} 帧；"
                )
                boundary = min(boundary, vad_boundary) if boundary is not None else vad_boundary
        if boundary is not None:
            if voice_blocks is None:
                vad_note += f"仅按源词/素材已知上界={boundary} 帧；"
            else:
                vad_note += f"取源词/素材与 VAD 较严上界={boundary} 帧（已知证据）；"
        if word_boundary is None:
            source_note += "相邻源词/素材尾证据不全，需核对完整安全上界；"
    if boundary is None:
        return intro + anchor_note + source_note + vad_note + "无可用安全上界，需补录证据并听审签字。"
    # acoustic_margins 已按段内字级时码算出首字/末字帧，此处复用同一帧值。
    acoustic_f = cut + margin if side == "head" else cut - margin
    max_margin = acoustic_f - boundary if side == "head" else boundary - acoustic_f
    possible = f"按段内字级时码估算最大余量 {max_margin} 帧；"
    overlap = (
        "当前切点与安全参考边界交叠，需核对量化共帧、VAD 与已批准的边界例外；"
        if (side == "head" and cut < boundary) or (side == "tail" and cut > boundary)
        else ""
    )
    if max_margin >= target:
        possible += "按源边界估算可能达到默认目标，需听审判断是否调整切点；"
    return (
        intro + anchor_note + (
            f"{source} → {bound_name}={word_boundary} 帧；" if word_boundary is not None else ""
        ) + f"{source_note}{vad_note}{possible}{overlap}"
        "此为源时码参考，实际还受声学、量化共帧及已批准边界例外约束；"
        "逐段听审词头/韵尾和相邻残声后复核签字。"
    )


def edit_purpose(
    left: dict[str, Any], right: dict[str, Any], split_after: set[int],
    pause_after: set[int],
) -> str:
    left_words = left.get("words") or []
    right_words = right.get("words") or []
    last_i = left_words[-1].get("i") if left_words and isinstance(left_words[-1], dict) else None
    first_i = right_words[0].get("i") if right_words and isinstance(right_words[0], dict) else None
    if isinstance(last_i, int) and isinstance(first_i, int) and first_i <= last_i:
        return "reorder"
    if isinstance(last_i, int) and last_i in split_after:
        return "split_after"
    if isinstance(last_i, int) and isinstance(first_i, int) and first_i > last_i + 1:
        return "content_delete"
    if isinstance(last_i, int) and last_i in pause_after:
        return "pause_compression"
    raise ValueError("相邻保留词出现切口，但没有 split_after 或显式停顿压缩裁决")


def main() -> int:
    if len(sys.argv) != 2:
        sys.exit("用法: p2b_生成切口清单.py <工作目录>")
    work = Path(sys.argv[1]).expanduser().resolve()
    source = work / "rough_segments.json"
    target = work / "cut_review.json"
    if target.exists():
        sys.exit(f"⛔ {target} 已存在；拒绝覆盖已有听审记录")
    try:
        rough = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.exit(f"⛔ 无法读取 {source}: {exc}")
    if not isinstance(rough, list) or not rough:
        sys.exit("⛔ rough_segments.json 必须是非空数组")
    keep_path = work / "keep.json"
    try:
        keep = json.loads(keep_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.exit(f"⛔ 无法读取 {keep_path}: {exc}")
    if not isinstance(keep, dict):
        sys.exit("⛔ keep.json 必须是对象")
    split_after = set(keep.get("split_after", []))
    try:
        drop_ranges = _drop_ranges(keep)
        track_path = work / "word_track.json"
        track = json.loads(track_path.read_text(encoding="utf-8")) if track_path.exists() else None
        if track is not None and (
            not isinstance(track, dict) or not isinstance(track.get("words"), list)
        ):
            raise ValueError("word_track.json.words 必须是数组")
        source_words = track["words"] if track is not None else None
        voice_blocks = _voice_blocks(track)
        config_path = work / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else None
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        sys.exit(f"⛔ 无法读取安全边界依据: {exc}")
    source_end = _source_end_frame(config)
    try:
        expression = json.loads((work / "expression_review.json").read_text(encoding="utf-8"))
        pause_after = pause_compress_boundaries(expression)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        sys.exit(f"⟂ 无法读取停顿裁决: {exc}")
    segment_reviews: list[dict[str, Any]] = []
    for pos, row in enumerate(rough):
        if not isinstance(row, dict):
            sys.exit(f"⛔ rough_segments[{pos}] 不是对象")
        head_f, tail_f, acoustic_end = acoustic_margins(row, pos)
        segment_reviews.append(
            {
                "key": key(row, pos),
                "head_preroll_frames": head_f,
                "tail_release_frames": tail_f,
                "head_margin_exception": _margin_draft(
                    row, "head", head_f, source_words, drop_ranges, source_end,
                    voice_blocks, acoustic_end,
                ),
                "tail_margin_exception": _margin_draft(
                    row, "tail", tail_f, source_words, drop_ranges, source_end,
                    voice_blocks, acoustic_end,
                ),
                "head_complete": False,
                "tail_complete": False,
                "head_note": "",
                "tail_note": "",
            }
        )

    cuts: list[dict[str, Any]] = []
    for pos, (left, right) in enumerate(zip(rough, rough[1:])):
        if not isinstance(left, dict) or not isinstance(right, dict):
            sys.exit(f"⛔ rough_segments[{pos}] 或下一段不是对象")
        left_out, right_in = left.get("out_f"), right.get("in_f")
        if not isinstance(left_out, int) or not isinstance(right_in, int):
            sys.exit(f"⛔ rough_segments[{pos}] 缺合法 out_f/in_f")
        left_words = left.get("words") or []
        last_i = left_words[-1].get("i") if left_words and isinstance(left_words[-1], dict) else None
        if left_out == right_in and last_i not in split_after:
            continue
        cuts.append(
            {
                "left_key": key(left, pos),
                "right_key": key(right, pos + 1),
                "edit_purpose": edit_purpose(left, right, split_after, pause_after),
                "no_deleted_audio": False,
                "semantic_natural": False,
                "joined_playback_checked": False,
                "joined_note": "",
            }
        )
    payload = {
        "schema": CUT_REVIEW_SCHEMA,
        "segments": segment_reviews,
        "cuts": cuts,
        "review": {
            "status": "pending",
            "reviewer_type": "agent",
            "reviewed_by": "",
            "reviewed_at": "",
        },
        "_instruction": (
            f"逐段播放词头/气口和韵尾/衰减；段头默认目标≥{HEAD_ROOM_TARGET_F}帧，"
            f"段尾默认目标≥{TAIL_ROOM_TARGET_F}帧。低于目标时只预填源时码边界草案，"
            "需核对 drop 状态和最大余量，逐段听审后由 Agent/人工复核签字；"
            "每个真实切口再连续播放左右两段，确认没有吸住、弹断、吞字或跳气口。"
            "不得批量填 true，也不得用统一补帧代替听审。"
        ),
    }
    atomic_json(target, payload)
    print(f"✅ 已生成 {target}: {len(cuts)} 个真实切口（当前全部未审）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
