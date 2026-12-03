#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基础字幕分卡的不可拆单元与卡片序列质量硬合同。

语义断句仍由 Agent 逐句判断；本模块只把任何情况下都不应发生的机械拆分
变成硬错误，避免“文字守恒、字数没超”却在字级词轴上把医疗/通用复合词、
数值+量词单位拆成半截，或留下非桥接单字残尾与助词起首碎卡后仍通过验收。
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Iterable


ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[ ._+&/-][A-Za-z0-9]+)*(?:\++|#)?")
ACOUSTIC_CH_RE = re.compile(r"[0-9A-Za-z㐀-䶿一-鿿぀-ヿ]")
_DISCOURSE_OK_ADJACENT_RE = re.compile(
    r"^(?:AI|IP|UI|PR|HR|IT|PC|APP|PPT|PDF|VIP|KPI|ROI|SOP)(?:OK)$"
    r"|^(?:OK)(?:AI|IP|UI|PR|HR|IT|PC|APP|PPT|PDF|VIP|KPI|ROI|SOP)$",
    re.IGNORECASE,
)

# 序数词与「数字 + 单位/量词」原子跨度（防止「第|一步」「10个厘|米」「3个|月」「2-4|天」）。
_NUMBER = r"(?:\d+(?:\.\d+)?|[零〇一二三四五六七八九十百千万亿两半]+)"
QUANTITY_UNIT_RE = re.compile(
    r"第[零〇一二三四五六七八九十百千万两\d]+(?:阶段|[步条项点次天周月年代件个位名])"
    rf"|{_NUMBER}(?:[~～\-—至到]{_NUMBER})?\s*"
    r"(?:%|％|个?厘米|个?毫米|微米|纳米|千米|公里|米|公斤|千克|毫克|微克|斤|克"
    r"|毫升|升|国际单位|岁|年|个?月|个?星期|个?礼拜|周|天|日|个?小时|个?钟头|分钟|秒钟|秒"
    r"|倍|成|次|遍|趟|个|条|项|点|件|套|种|位|名|张|份|期|代|步)"
)


# 字级 ASR 不会合并、但任何情况下都不允许在内部切卡的医疗/领域与高频固定复合词。
# 注意：刻意不收录「是不是/能不能/对不对」等正反重叠结构（防「前提是|不是」跨界误伤）。
HARD_PROTECTED_TERMS: tuple[str, ...] = (
    # 医疗 / 生殖 / 妇产 / 男科核心术语
    "无精子症", "无精症", "少精症", "弱精症", "畸形率", "精液常规",
    "多囊卵巢", "子宫内膜", "子宫肌瘤", "子宫颈", "输卵管", "宫腔镜", "腹腔镜",
    "宫外孕", "盆底肌", "盆腔炎", "阴道炎", "白细胞", "腺肌症",
    "试管婴儿", "人工授精", "辅助生殖", "生殖中心", "生殖科", "妇产科",
    "内分泌", "雌激素", "孕激素", "雄激素", "促排卵", "染色体", "基因检测",
    "生育力", "排卵期", "经前期", "剖腹产", "适应症", "禁忌症", "副作用", "并发症", "综合征",
    "鸡蛋清", "乳白色", "不孕不育", "不孕症", "不育症",
    "白带", "排卵", "备孕", "试孕", "怀孕", "早孕", "孕酮", "孕周",
    "卵泡", "卵巢", "早衰", "子宫", "宫颈", "阴道", "霉菌", "滴虫", "炎症",
    "月经", "绝经", "痛经", "闭经", "促排", "取卵", "移植", "囊胚", "胚胎",
    "着床", "保胎", "流产", "胎停", "胎儿", "羊水", "顺产",
    "精液", "精子", "睾丸", "前列腺", "妇科", "产科", "男科", "儿科",
    "肌瘤", "囊肿", "息肉", "浑浊", "粘稠", "拉丝", "同房",
    "门诊", "住院", "手术", "微创", "超声", "彩超", "造影", "化验",
    "复查", "随访", "确诊", "诊断", "治疗", "调理", "处方",
    "医保", "报销", "结算", "挂号", "医生", "主任", "医院", "患者", "保护",
    # 度量单位与高频固定复合词
    "厘米", "毫米", "微米", "纳米", "公斤", "千克", "毫克", "微克", "毫升",
    "分钟", "小时", "星期", "礼拜",
    "智能体", "工作流", "方法论", "知识库", "提示词", "大模型",
    "视频号", "公众号", "朋友圈", "二维码", "直播间", "评论区", "短视频", "自媒体", "互联网",
    "账号", "算法", "代码", "编程",
    "为什么", "怎么办", "怎么样", "怎么回事", "没关系", "不一定",
)

# 交集型歧义保护词：当这些词跨越二字保护词的左/右边界时（如「中医|生殖」含子串「医生」、
# 「医保|护理」含子串「保护」、「电子|宫腔」含子串「子宫」），不将该跨界二字子串判为硬原子。
OVERLAP_GUARD_WORDS: tuple[str, ...] = (
    "中医", "西医", "名医", "就医", "行医", "法医", "军医", "兽医", "牙医",
    "医保", "社保", "担保", "低保", "环保", "安保",
    "体检", "抽检", "质检", "巡检", "送检", "活检", "产检", "婚检", "孕检", "尿检", "血检",
    "考试", "面试", "笔试", "调试", "测试", "尝试", "初试", "复试",
    "电子", "分子", "原子", "离子", "肚子", "月子", "日子", "牌子", "片子", "方子",
    "美白", "经常",
)

MAX_CHARS_BY_ASPECT: dict[str, float] = {"portrait": 10.0, "landscape": 13.0}


def max_chars_for_aspect(aspect: str) -> float:
    """按字幕画幅取单行字宽上限；未知画幅沿用横版兼容口径。"""
    return MAX_CHARS_BY_ASPECT.get(aspect, MAX_CHARS_BY_ASPECT["landscape"])

# 多卡段中唯一允许独立成卡的单字（独立确认拍点、感叹词、拟声拍点、序数拍点）。
# 依据样本库 18 份人工终版 868 张基础字幕实证：仅「好」「啪」等独立拍点可单字成卡；
# 其余如「的/了/呢/带/米/护/号」等单字卡均为贪心切字残尾。
STANDALONE_SINGLE_CHAR_CARDS: frozenset[str] = frozenset(
    "好对行不嗯啊哦噢哎诶唉哇啪唰砰咚一二三四五"
)

# 禁止在非首张卡开头出现的黏着助词，以及合法的多音/实词前缀豁免。
LEXICAL_DE_PREFIXES: tuple[str, ...] = ("的确", "的士", "的卢", "的当")
LEXICAL_LE_PREFIXES: tuple[str, ...] = (
    "了解", "了不起", "了结", "了断", "了然", "了却", "了事", "了得",
)
BOUND_HEAD_PARTICLES: frozenset[str] = frozenset("吗呢吧呀啦呗喽")
LEXICAL_PARTICLE_PREFIXES: tuple[str, ...] = (
    "吗啡", "呢绒", "呢喃", "吧台",
)
_NUMERAL_HEAD_RE = re.compile(r"^[一二三四五六七八九十百千万两\d]")


class CaptionBoundaryError(ValueError):
    """字幕卡边界破坏不可拆单元或产生碎卡/悬空助词。"""


def caption_aspect(track: dict, config: dict) -> tuple[str, str]:
    """P0 的 width/height 已含旋转；旧配置缺显示尺寸时才使用词轴画幅。"""
    media = config.get("media")
    video = media.get("video") if isinstance(media, dict) else None
    if isinstance(video, dict) and ("width" in video or "height" in video):
        try:
            width, height = int(video["width"]), int(video["height"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise CaptionBoundaryError("config.json.media.video 画幅尺寸非法") from exc
        if width <= 0 or height <= 0:
            raise CaptionBoundaryError("config.json.media.video 画幅尺寸非法")
        return ("portrait" if height > width else "landscape"), "config.json.media.video"
    aspect = track.get("aspect")
    if aspect is None:
        return "landscape", "legacy_default_landscape"
    if aspect not in ("portrait", "landscape"):
        raise CaptionBoundaryError("word_track.json.aspect 必须是 portrait 或 landscape")
    return aspect, "word_track.json.aspect"


def load_workspace_terms(work: str | Path | None) -> tuple[str, ...]:
    """可选读取工作目录下的 custom_terms.json（数组或 {"terms": [...]}）。"""
    if work is None:
        return ()
    path = Path(work) / "custom_terms.json"
    if not path.is_file():
        return ()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CaptionBoundaryError(f"无法读取 {path}: {exc}") from exc
    raw = payload.get("terms") if isinstance(payload, dict) else payload
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise CaptionBoundaryError(
            f"{path} 格式非法：必须是字符串数组或含 terms 字符串数组的对象"
        )
    return tuple(dict.fromkeys(item.strip() for item in raw if len(item.strip()) > 1))


def card_boundaries(texts: Iterable[str]) -> list[int]:
    rows = list(texts)
    out: list[int] = []
    cursor = 0
    for text in rows[:-1]:
        cursor += len(text)
        out.append(cursor)
    return out


def clen(text: str) -> float:
    """全角字符计 1，其余字符计半字。"""
    return sum(1.0 if unicodedata.east_asian_width(c) in ("W", "F") else 0.5 for c in text)


caption_width = clen


def resolve_bridge_exemptions(
    ordered_keys: Iterable[str],
    texts_by_key: dict[str, list[str]],
    entries_by_key: dict,
    *,
    max_chars: float | None = None,
) -> tuple[dict[str, set[int]], list[dict]]:
    """验证相邻段的桥接声明，并返回孤字豁免端点与投影所需的桥接信息。"""
    keys = list(ordered_keys)
    bridged = {key: set() for key in keys}
    specs: list[dict] = []
    used: set[tuple[int, int]] = set()
    for li, key in enumerate(keys):
        entry = entries_by_key.get(key)
        if not isinstance(entry, dict) or "bridge_to_next" not in entry:
            continue
        bridge = entry["bridge_to_next"]
        prefix = f"{key}.bridge_to_next"
        if not isinstance(bridge, dict) or set(bridge) != {"left_text", "right_text", "reason"}:
            raise CaptionBoundaryError(f"{prefix} 必须且只能包含 left_text/right_text/reason")
        if any(not isinstance(bridge[field], str) or not bridge[field].strip()
               for field in ("left_text", "right_text", "reason")):
            raise CaptionBoundaryError(f"{prefix} 三个字段都必须是非空字符串")
        if li + 1 >= len(keys):
            raise CaptionBoundaryError(f"{prefix} 位于最后一段，后面没有紧邻段")
        right_key = keys[li + 1]
        left_cards, right_cards = texts_by_key.get(key, []), texts_by_key.get(right_key, [])
        if not left_cards or not right_cards:
            raise CaptionBoundaryError(f"{prefix} 两端都必须有字幕卡")
        left, right = left_cards[-1], right_cards[0]
        if bridge["left_text"] != left:
            raise CaptionBoundaryError(f"{prefix}.left_text 必须精确等于前段末卡「{left}」")
        if bridge["right_text"] != right:
            raise CaptionBoundaryError(f"{prefix}.right_text 必须精确等于紧邻后段首卡「{right}」")
        merged = left + right
        width = caption_width(merged)
        if max_chars is not None and width > max_chars:
            raise CaptionBoundaryError(f"{prefix} 合并后「{merged}」宽 {width:.1f} 字，超过单行上限 {max_chars:.0f} 字")
        endpoints = {(li, len(left_cards) - 1), (li + 1, 0)}
        overlap = used & endpoints
        if overlap:
            raise CaptionBoundaryError(f"{prefix} 与另一桥接重复消费字幕卡 {sorted(overlap)}")
        used.update(endpoints)
        bridged[key].add(len(left_cards) - 1)
        bridged[right_key].add(0)
        specs.append({"left_key": key, **bridge, "left_si": li, "right_si": li + 1,
                      "right_key": right_key, "left_card_index": len(left_cards) - 1,
                      "right_card_index": 0})
    return bridged, specs


def protected_term_spans(segment_text: str, extra_terms: Iterable[str] | None = None) -> list[tuple[int, int, str]]:
    guard_spans: list[tuple[int, int]] = []
    for guard in OVERLAP_GUARD_WORDS:
        start = 0
        while True:
            idx = segment_text.find(guard, start)
            if idx < 0:
                break
            guard_spans.append((idx, idx + len(guard)))
            start = idx + 1

    explicit = dict.fromkeys(t.strip() for t in (extra_terms or ()) if isinstance(t, str) and len(t.strip()) > 1)
    merged_terms = list(dict.fromkeys([*HARD_PROTECTED_TERMS, *explicit]))
    spans: list[tuple[int, int, str]] = []
    for term in merged_terms:
        start = 0
        while True:
            idx = segment_text.find(term, start)
            if idx < 0:
                break
            end = idx + len(term)
            # 若二字词恰好是「中医+生殖」这类交集型组合的跨界偶合，跳过硬拦截
            if term not in explicit and len(term) == 2 and any(
                (gs < idx < ge and ge < end) or (idx < gs and gs < end < ge)
                for gs, ge in guard_spans
            ):
                start = idx + 1
                continue
            spans.append((idx, end, term))
            start = idx + 1
    return spans


def atomic_spans(
    segment_text: str,
    word_texts: Iterable[str],
    *,
    extra_terms: Iterable[str] | None = None,
) -> list[tuple[int, int, str]]:
    """返回所有不可拆跨度：多字声学词、英文/数字专名、数量单位、医疗/固定复合词。"""
    words = list(word_texts)
    spans: list[tuple[int, int, str]] = []
    cursor = 0
    for word in words:
        start = cursor
        cursor += len(word)
        if len(word) > 1:
            spans.append((start, cursor, word))
    if cursor != len(segment_text):
        raise CaptionBoundaryError(
            f"词序列长度 {cursor} 与段文本长度 {len(segment_text)} 不一致"
        )
    for match in ASCII_TOKEN_RE.finditer(segment_text):
        m_start, m_end = match.start(), match.end()
        if m_end - m_start <= 1:
            continue
        if _DISCOURSE_OK_ADJACENT_RE.fullmatch(match.group()):
            seam = m_start + 2 if match.group().upper().startswith("OK") else m_end - 2
            spans.append((m_start, seam, segment_text[m_start:seam]))
            spans.append((seam, m_end, segment_text[seam:m_end]))
        else:
            spans.append((m_start, m_end, match.group(0)))
    for match in QUANTITY_UNIT_RE.finditer(segment_text):
        if match.end() - match.start() > 1:
            spans.append((match.start(), match.end(), match.group(0)))
    spans.extend(protected_term_spans(segment_text, extra_terms=extra_terms))
    return spans


def validate_atomic_boundaries(
    segment_text: str,
    word_texts: Iterable[str],
    card_texts: Iterable[str],
    *,
    label: str = "字幕",
    extra_terms: Iterable[str] | None = None,
) -> None:
    """拒绝落在不可拆词、医疗/固定术语、英文专名或数量单位内部的字幕边界。"""
    cards = list(card_texts)
    if "".join(cards) != segment_text:
        raise CaptionBoundaryError(f"{label} 文本不守恒")
    spans = atomic_spans(segment_text, word_texts, extra_terms=extra_terms)
    for boundary in card_boundaries(cards):
        for start, end, token in spans:
            if start < boundary < end:
                left = segment_text[max(0, boundary - 8):boundary]
                right = segment_text[boundary:min(len(segment_text), boundary + 8)]
                raise CaptionBoundaryError(
                    f"{label} 在不可拆单元「{token}」内部断开："
                    f"「{left}|{right}」；请回 cards.json 按完整词语与意群重切"
                )


def validate_card_sequence(
    card_texts: Iterable[str],
    *,
    bridged_indices: Iterable[int] = (),
    label: str = "字幕",
) -> None:
    """拒绝多卡段内的非桥接单字残尾孤卡与黏着助词起首卡。"""
    cards = list(card_texts)
    if len(cards) <= 1:
        return
    bridged = set(bridged_indices)
    for idx, raw_text in enumerate(cards):
        stripped = raw_text.strip()
        if not stripped:
            continue
        if (
            len(stripped) == 1
            and idx not in bridged
            and stripped not in STANDALONE_SINGLE_CHAR_CARDS
        ):
            neighbor = cards[idx - 1] if idx > 0 else cards[idx + 1]
            raise CaptionBoundaryError(
                f"{label} 卡{idx}「{raw_text}」为非桥接单字孤卡（相邻卡「{neighbor}」）；"
                "禁止按字宽贪心留单字残尾，请回 cards.json 按完整意群合并或重切"
            )
        if idx > 0:
            if stripped.startswith("的") and not stripped.startswith(LEXICAL_DE_PREFIXES):
                raise CaptionBoundaryError(
                    f"{label} 卡{idx}「{raw_text}」以结构助词「的」起首（上卡「{cards[idx - 1]}」）；"
                    "禁止把「的/的话/的时候」拆到下卡开头，请归入前卡或在修饰语前重切"
                )
            if stripped.startswith("了") and not stripped.startswith(LEXICAL_LE_PREFIXES):
                raise CaptionBoundaryError(
                    f"{label} 卡{idx}「{raw_text}」以助词「了」起首（上卡「{cards[idx - 1]}」）；"
                    "请将助词留在前卡或按句法边界重切"
                )
            if (
                stripped[0] in BOUND_HEAD_PARTICLES
                and not stripped.startswith(LEXICAL_PARTICLE_PREFIXES)
            ):
                raise CaptionBoundaryError(
                    f"{label} 卡{idx}「{raw_text}」以句末/动态助词「{stripped[0]}」起首"
                    f"（上卡「{cards[idx - 1]}」）；请将助词留在前卡末尾"
                )
        if idx < len(cards) - 1:
            nxt = cards[idx + 1].strip()
            if stripped.endswith("第") and _NUMERAL_HEAD_RE.match(nxt):
                raise CaptionBoundaryError(
                    f"{label} 卡{idx}「{raw_text}」在序数前缀「第」后断开（下卡「{cards[idx + 1]}」）；"
                    "请保持「第+数字+量词」在同一张字幕卡"
                )
