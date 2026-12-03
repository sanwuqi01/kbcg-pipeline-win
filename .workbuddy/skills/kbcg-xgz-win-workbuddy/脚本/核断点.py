#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
核断点（字幕卡边界质量自检 · 写 cards.json 后、p3 投影前的辅助工具）
用法：核断点.py <工作目录> [--terms 词1,词2] [--json] [--strict]

═══ 为什么必须有这个 ═══
实测血泪（2026-09-29 医生口播）：机械按词贪心打包出的卡，字宽合规、
不拆声学词、不拆英文 token——旧契约全绿——但把「白带」切成了
「…是好白 | 带呢」、「厘米」切成「…10个厘 | 米像…」。

═══ 与 caption_boundary_contract 的分工 ═══
1. 硬法（p3 与 decision_contract 直接拒绝）：
   - 多字声学词、英文/数字专名、序数与「数值+单位」跨度
   - 高置信医疗/领域与固定复合词（HARD_PROTECTED_TERMS + custom_terms.json）
   - 多卡段非桥接单字孤卡、句首悬空助词（「的/了/呢/吗/吧…」起首）
2. 体检提示（本脚本额外扫描，只列候选不自动改 cards.json）：
   - 易受上下文影响的扩展二字词（如「激素」「试管」「保护」「检查」在跨词边界时）
   - 结构助词悬尾：单卡以「的/是」收尾且下卡续接实词（长定语链有时合理，需人工/Agent 按意群复核）
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from caption_boundary_contract import (
    CaptionBoundaryError,
    HARD_PROTECTED_TERMS,
    caption_aspect,
    max_chars_for_aspect,
    STANDALONE_SINGLE_CHAR_CARDS,
    protected_term_spans,
    load_workspace_terms,
    resolve_bridge_exemptions,
    validate_atomic_boundaries,
    validate_card_sequence,
)

# 除 contract 硬词表外，供人工/Agent 复核的软提示词（可能有跨词边界偶合，故只提示）
SOFT_REVIEW_TERMS = (
    "激素", "试管", "婴儿", "检查", "标准", "正常", "异常", "问题", "原因", "结果", "建议",
)
DEFAULT_TERMS = list(dict.fromkeys([*HARD_PROTECTED_TERMS, *SOFT_REVIEW_TERMS]))

# 句末语气词（了/呢/啊…）天然标记句界，收在卡尾是正确断点，不查；
# 只查「的/是」——结构助词悬尾提示复核是否把定语/系表硬拆成两半。
FILLER_TAIL = set("的是")


def load_cards(work: Path) -> dict:
    cards_path = work / "cards.json"
    if not cards_path.is_file():
        print(f"✗ 找不到 {cards_path}——先写 cards.json 再核断点")
        raise SystemExit(1)
    return json.loads(cards_path.read_text(encoding="utf-8"))


def load_rough_rows(work: Path) -> list[dict]:
    rough_path = work / "rough_segments.json"
    if not rough_path.is_file():
        return []
    return json.loads(rough_path.read_text(encoding="utf-8"))


def term_spans(text: str, terms: tuple[str, ...]) -> list[tuple[int, int, str]]:
    spans = []
    for term in terms:
        start = 0
        while True:
            idx = text.find(term, start)
            if idx < 0:
                break
            spans.append((idx, idx + len(term), term))
            start = idx + 1
    return spans


def _card_texts(entry) -> list[str]:
    rows = entry.get("cards", []) if isinstance(entry, dict) else entry
    return [c[0] for c in rows if isinstance(c, list) and c] if isinstance(rows, list) else []


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("work", type=Path)
    ap.add_argument(
        "--terms",
        default="",
        help="追加术语（逗号分隔），与内置词表及 custom_terms.json 去重合并",
    )
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument(
        "--strict",
        action="store_true",
        help="发现任何硬错误或候选即退出码 2（默认发现硬错误返回 2，仅软候选返回 0）",
    )
    args = ap.parse_args()
    work = args.work.expanduser().resolve()

    cards = load_cards(work)
    track_path = work / "word_track.json"
    track = json.loads(track_path.read_text(encoding="utf-8")) if track_path.is_file() else {}
    config_path = work / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    aspect, _ = caption_aspect(track, config)
    max_chars = max_chars_for_aspect(aspect)
    rough_rows = load_rough_rows(work)
    seg_by_key: dict[str, dict] = {}
    ordered_keys: list[str] = []
    for row in rough_rows:
        key = (row.get("_rough_structure") or {}).get("playback_key") or f"{row.get('line')}.{row.get('part')}"
        seg_by_key[key] = row
        ordered_keys.append(key)
    if not ordered_keys:
        ordered_keys = list(cards.keys())

    ws_terms = load_workspace_terms(work)
    cli_terms = [t.strip() for t in args.terms.split(",") if len(t.strip()) > 1]
    terms = list(dict.fromkeys([*DEFAULT_TERMS, *ws_terms, *cli_terms]))
    extra_hard_terms = list(dict.fromkeys([*ws_terms, *cli_terms]))

    parsed: dict[str, list[str]] = {
        key: _card_texts(cards[key]) for key in ordered_keys if key in cards
    }
    keys_in_order = [k for k in ordered_keys if k in parsed]

    problems: dict[str, list[dict]] = {
        "hard_contract": [],
        "term_split": [],
        "filler_tail": [],
        "particle_head": [],
        "orphan_card": [],
    }
    try:
        bridged_by_key, _ = resolve_bridge_exemptions(
            ordered_keys, parsed, cards, max_chars=max_chars,
        )
    except CaptionBoundaryError as exc:
        problems["hard_contract"].append({"key": "bridge_to_next", "error": str(exc)})
        bridged_by_key = {key: set() for key in keys_in_order}

    for key in keys_in_order:
        card_texts = parsed[key]
        joined = "".join(card_texts)
        bridged = bridged_by_key[key]
        row = seg_by_key.get(key)
        word_texts = [w["w"] for w in (row.get("words") or [])] if row else list(joined)
        seg_text = row.get("text", joined) if row else joined

        # 0) 先跑与 p3 完全一致的硬合同检查
        for check in (
            lambda: validate_atomic_boundaries(
                seg_text, word_texts, card_texts, label=key, extra_terms=extra_hard_terms
            ),
            lambda: validate_card_sequence(
                card_texts, bridged_indices=bridged, label=key
            ),
        ):
            try:
                check()
            except CaptionBoundaryError as exc:
                problems["hard_contract"].append({"key": key, "error": str(exc)})

        # ① 术语切界（含软复核词，去重）
        cursor = 0
        boundaries = []
        for t in card_texts[:-1]:
            cursor += len(t)
            boundaries.append(cursor)
        seen_splits: set[tuple[int, str]] = set()
        spans = protected_term_spans(joined, extra_hard_terms) + term_spans(joined, SOFT_REVIEW_TERMS)
        for b in boundaries:
            for s, e, term in spans:
                if s < b < e and (b, term) not in seen_splits:
                    seen_splits.add((b, term))
                    left = joined[max(0, b - 6):b]
                    right = joined[b:b + 6]
                    problems["term_split"].append({
                        "key": key,
                        "boundary": b,
                        "term": term,
                        "context": f"「{left}|{right}」",
                    })

        # ② 虚词悬尾：末字是「的/是」，下卡还续着实词
        for i, t in enumerate(card_texts):
            if len(t) > 1 and t[-1] in FILLER_TAIL:
                nxt = card_texts[i + 1] if i + 1 < len(card_texts) else ""
                if nxt and nxt[0] not in FILLER_TAIL:
                    problems["filler_tail"].append({
                        "key": key, "card": t, "next": nxt[:6],
                    })

        # 「着」有动态助词和实词两种用法，仅作语义复核提示。
        for i, t in enumerate(card_texts):
            stripped = t.strip()
            if i > 0 and stripped.startswith("着"):
                problems["particle_head"].append({"key": key, "position": i, "card": t})

        # ③ 单字孤卡（桥接端点豁免）
        if (len(card_texts) == 1 and len(card_texts[0].strip()) == 1
                and card_texts[0].strip() not in STANDALONE_SINGLE_CHAR_CARDS
                and 0 not in bridged and row is not None):
            problems["orphan_card"].append({
                "key": key, "card": card_texts[0], "prev_tail": "",
                "position": 0, "total": 1,
                "hint": "该粗剪段独占非独立拍点单字卡；请退回粗剪或检查桥接",
            })
        if len(card_texts) > 1:
            for i, t in enumerate(card_texts):
                if i in bridged:
                    continue
                if len(t.strip()) == 1:
                    prev = card_texts[i - 1] if i > 0 else ""
                    problems["orphan_card"].append({
                        "key": key,
                        "card": t,
                        "prev_tail": prev[-4:] if prev else "",
                        "position": i,
                        "total": len(card_texts),
                    })

    n = sum(len(v) for v in problems.values())
    total_cards = sum(len(v) for v in parsed.values())
    if args.json:
        print(json.dumps({"problems": problems, "count": n}, ensure_ascii=False, indent=1))
    else:
        print("=" * 78)
        print(f"核断点：{work.name}   卡数 {total_cards}   术语表 {len(terms)} 词")
        print("  ⛔ hard_contract 为 p3 必拒硬错误；其余为语义复核候选")
        print("=" * 78)
        for group, title in (
            ("hard_contract", "⓪ 硬合同违规（p3 / decision_contract 必拒）"),
            ("term_split", "① 术语切界（最伤医疗口播）"),
            ("filler_tail", "② 虚词悬尾（意群复核提示）"),
            ("particle_head", "② 助词「着」起首（语义复核提示）"),
            ("orphan_card", "③ 单字孤卡（读感破碎）"),
        ):
            print(f"\n【{title}】{len(problems[group])} 处")
            if group == "hard_contract":
                for p in problems[group]:
                    print(f"  ⛔ {p['error']}")
            elif group == "term_split":
                for p in problems[group]:
                    print(f"  ⚠ {p['key']} {p['context']}  ←「{p['term']}」被切在卡界")
            elif group == "filler_tail":
                for p in problems[group]:
                    print(f"  ⚠ {p['key']} 「{p['card']}」收在虚词，下一卡「{p['next']}…」")
            elif group == "particle_head":
                for p in problems[group]:
                    print(f"  ⚠ {p['key']} 第{p['position'] + 1}卡「{p['card']}」以「着」起首，请复核句法")
            else:
                for p in problems[group]:
                    detail = p.get("hint") or f"（上卡尾「…{p['prev_tail']}」）"
                    print(f"  ⚠ {p['key']} 第{p['position'] + 1}/{p['total']}卡 单字「{p['card']}」 {detail}")
        if n == 0:
            print("\n  （干净：无硬合同违规、无术语切界、无虚词悬尾、无单字孤卡）")
        else:
            print(f"\n共 {n} 处——请回 cards.json 按完整词语与意群重切；别为清零把卡硬拉长超单行上限")

    if problems["hard_contract"] or (args.strict and n):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
