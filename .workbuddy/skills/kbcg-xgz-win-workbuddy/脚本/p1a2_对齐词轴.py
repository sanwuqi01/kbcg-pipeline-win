#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
工序①a2 对齐词轴（2026-08-06 接入 Qwen3 ForcedAligner · 词时间从"whisper 推断"升级为"帧级强制对齐"）
用法：p1a2_对齐词轴.py <工作目录> [--no-auto-anchor]
跑在 mlx-qwen3-asr 的独立 venv 下（见 shebang），不是 mlx-whisper 的。

═══ 为什么有这个模块（三类系统性病灶，2026-08-05/06 C2637 实证）═══
① 段首词轴外残声：whisper 漏转的「呃/嗯」贴在人声块头，p1 段头取块起点，
   残声原样带进成片（全片扫出 74 处候选）。whisper 词轴里根本没有这个音，
   谁也内收不到它。强制对齐后首词 ws=真实起音（实测「然」16.84 vs whisper 16.60，
   多裹的正是漏转的「呃」16.63-16.84）。p1 有 VAD 交集时优先以首个有效词的
   字级起音定位段头，并在帧网格上预留头柄。
② fix 补字挂邻词时间：keep.json 补的字（如漏转的「呢」）在 whisper 词轴上没有时间，
   p1 整并到首词后时间还是邻词的——字幕音画错位。对齐器把补字后的文本重新贴回
   音频，补字拿到真实时间（实测「呢」17.48-17.88）。
③ 词轴插值偏 ±10 帧：whisper 块内词时间是连续分配的推断值，p3 声学吸附只能救
   切点附近。对齐后全部词时间帧级可信。

═══ 契约（下游全链依赖，改前必读）═══
· 词的下标 i、文本 t、顺序【绝对不变】——keep.json 87 条 drop / 62+ 条 fix 全按
  下标引用，下标漂移 = 全毁。本脚本只改时间字段。
· 更新 ws/we（首字 start / 末字 end）。vs/ve 同步 = ws/we：对齐时间本身就是
  真实发音时间，p1a 那套「块首锚块起」的校正（治 whisper 块首虚早 0.2s）在
  对齐时间上不但不需要，还会把块头残声重新裹回首词（病灶①复活）。
  下游 p1 粗定位 / segments words s,e / p3 分卡 / p1b A0 读的都是 vs/ve，
  只改 ws/we 不改 vs/ve = 对齐白做。
· drop 的词绝不参与对齐：其中可能正是 ASR 幻觉，把不存在的字送进 aligner 会扭曲
  两侧保留词。drop 保留 p1a 原始时间并标记 alignment_skipped=drop。
· fix 先应用再对齐：等长逐字替换 / 不等长整并到首词（与 p1_建段.py 同一套规则，
  两处必须同步改）；整并的首词按替换后文本长度消耗对齐字符，区间内其余词
  消耗 0 个字 → 零时长空字词（ws==we，挂在前词末尾）。
· blk 按新词时间与 voice_blocks 最大重叠重判；orphan/weak 保持原值
  （幻觉词判定是 p1a 用声学证据做的，对齐器对不存在的音也会硬塞时间，不可信）。
· 其余顶层字段（fps/voice_blocks/voiced_spans/pause_tier1/2 …）原样保留。
· 所有任务都用原裁窗和完整文本决定是否缩窗；窗口选定后，若首词有安全的近邻
  VAD 起点，再单独对齐首词。修正记入 anchor_corrections，
  显式 --no-auto-anchor 关闭。

═══ 断言（任一违反即报错退出，不写文件）═══
· 逐窗：对齐输出字符拼接（去空白）必须逐字等于窗文本
· 逐窗：窗内词新旧 ws 偏移中位 ≤0.5s（防整窗错位——错位是系统性的，中位必炸）
· 全片：词时间单调不减；每词 we≥ws（空字词 we==ws 容忍）
逐窗对齐内的断言先缩窗（240→120s）重试一轮。随后 VAD 钳制后的任务端点偏移
超过 0.65s 或全片合理性断言失败，直接中止，不写回词轴。
"""
import sys, os, json, re, shutil, wave, hashlib, argparse
from decimal import Decimal, ROUND_CEILING
import numpy as np

SR = 16000
WIN_MAX_DEFAULT = 240.0        # 单窗上限（模型上限 5min，留余量）
WIN_MAX_RETRY = 120.0          # 断言炸掉后的缩窗重试值
SPARSE_GAP_MAX = 15.0          # 无显式 drop 时，两段保留文本相隔更久也必须拆任务
POST_VAD_ENDPOINT_MOVE_MAX = 0.65
ANCHOR_MIN_MOVE = 0.08         # 小于此值是正常声学/帧级误差，不改任务输入
ANCHOR_MAX_MOVE = 1.25         # 仅允许起点后移到近邻块，不追随远处的另一句话
ANCHOR_MIN_VAD = 0.04          # 旧词区间必须真实覆盖目标 VAD 块
ANCHOR_VS_TOLERANCE = 0.03     # p1a 已确认起音与块起的最大误差（秒）
# DSCF2925 用户补回的岛首“既”：旧 ASR 早 0.548s，强制对齐+独立
# VAD 同时落在 164.608s，用户 FCP 刀口为 164.531s。这是旧词轴错误被
# 两套声学证据纠正，不是整窗错位。预钳制端点不再提前退出：整窗错位
# 由中位偏移硬闸阻断，单个端点必须先进入独立 VAD，随后再以 0.65s 验收。

parser = argparse.ArgumentParser(description='用强制对齐器对齐词轴')
parser.add_argument('work')
parser.add_argument('--no-auto-anchor', action='store_true',
                    help='关闭首保留词的 VAD 任务锚点回正')
args = parser.parse_args()
WORK = args.work.rstrip('/')

track = json.load(open(f'{WORK}/word_track.json'))
words = track['words']
kp = json.load(open(f'{WORK}/keep.json'))
cfg = json.load(open(f'{WORK}/config.json'))
VB = track['voice_blocks']

# ---- 音频：只认 p1a 与素材指纹绑定的 _vad16k.wav ----
def _sha256(path, limit=None):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        left = limit
        while True:
            size = 1 << 20 if left is None else min(1 << 20, left)
            if size <= 0:
                break
            b = f.read(size)
            if not b:
                break
            h.update(b)
            if left is not None:
                left -= len(b)
    return h.hexdigest()


def _file_identity(path):
    path = os.path.realpath(path)
    st = os.stat(path)
    return {
        'path': path,
        'bytes': st.st_size,
        'mtime_ns': st.st_mtime_ns,
        'sha256_head64m': _sha256(path, 64 << 20),
    }


apath = f'{WORK}/_vad16k.wav'
meta_path = f'{WORK}/_vad16k.meta.json'
if not os.path.isfile(apath) or not os.path.isfile(meta_path):
    sys.exit('⛔ p1a2: 缺 _vad16k.wav 或指纹侧车；必须先重跑 p1a，不许猜 audio.wav')
meta = json.load(open(meta_path))
source_identity = _file_identity(cfg['proxy'])
track_cache = track.get('audio_cache') or {}
if meta.get('source') != source_identity or track_cache.get('source') != source_identity:
    sys.exit('⛔ p1a2: 音频缓存绑定的素材与 config.proxy 不一致；请重跑 p1a')
wav_hash = _sha256(apath)
if meta.get('wav_sha256') != wav_hash or track_cache.get('wav_sha256') != wav_hash:
    sys.exit('⛔ p1a2: _vad16k.wav 内容与词轴/侧车指纹不一致；拒绝用陈旧音频对齐')
with wave.open(apath, 'rb') as wv:
    assert wv.getframerate() == SR and wv.getnchannels() == 1, \
        f'{apath} 不是 16k 单声道（{wv.getframerate()}Hz/{wv.getnchannels()}ch）'
    AUDIO = np.frombuffer(wv.readframes(wv.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
DUR = len(AUDIO) / SR

# ---- 1) 应用 fix 得到每词对齐文本（规则与 p1_建段.py 的 fix 段逐字同源）----
align_txt = [w['t'] for w in words]
for it in kp.get('fix', []):
    i0, i1, new = it[0], it[1], it[2]
    old = ''.join(words[i]['t'] for i in range(i0, i1 + 1))
    if len(new) == len(old):                    # 等长：逐字替换
        k = 0
        for i in range(i0, i1 + 1):
            L = len(words[i]['t'])
            align_txt[i] = new[k:k + L]; k += L
    else:                                        # 不等长：整并到首词，其余置空
        align_txt[i0] = new
        for i in range(i0 + 1, i1 + 1):
            align_txt[i] = ''

# 对齐器要无标点纯文本：每词剥掉非声学字符（标点/空白），只留 CJK/拉丁/数字。
# 剥的是【对齐消耗文本】，词轴里的显示文本 t 一个字不动。
_KEEP_CH = re.compile(r'[0-9A-Za-z㐀-䶿一-鿿぀-ヿ]+')
cons_txt = [''.join(_KEEP_CH.findall(t)) for t in align_txt]

# 内容决策明确 drop 的词可能是 ASR 幻觉，禁止把其文本硬塞进真实音频。
drop_indices = set()
for item in kp.get('drop', []):
    i0, i1 = item[0], item[1]
    if not (0 <= i0 <= i1 < len(words)):
        sys.exit(f'⛔ p1a2: keep.drop 越界 [{i0}, {i1}] / {len(words)} 词')
    drop_indices.update(range(i0, i1 + 1))
for i in drop_indices:
    cons_txt[i] = ''

# ---- 2) VAD 分窗：窗边界落在块间静音处（后半程里挑最大间隙）----
def make_windows(win_max):
    wins, cur = [], 0.0
    while True:
        if DUR - cur <= win_max:
            wins.append((cur, DUR)); break
        cands = []                              # (间隙长, 间隙中点)
        for i in range(len(VB) - 1):
            g0, g1 = VB[i][1], VB[i + 1][0]
            mid = (g0 + g1) / 2
            if mid <= cur + 1.0:
                continue
            if mid > cur + win_max:
                break
            cands.append((g1 - g0, mid))
        if not cands:
            sys.exit(f'⛔ p1a2: [{cur:.0f}s, {cur+win_max:.0f}s] 内找不到任何块间静音可切窗')
        tail = [c for c in cands if c[1] > cur + win_max * 0.5]
        best = max(tail if tail else cands, key=lambda c: c[0])
        wins.append((cur, best[1])); cur = best[1]
    return wins

def assign_words(wins):
    """按旧词时间把词【按序连续】分配进窗，返回每窗 (i0, i1)（含端点）"""
    spans, wi = [], 0
    for k, (lo, hi) in enumerate(wins):
        i0 = wi
        while wi < len(words):
            mid = (words[wi]['vs'] + words[wi]['ve']) / 2
            if mid <= hi or k == len(wins) - 1:
                wi += 1
            else:
                break
        spans.append((i0, wi - 1))
    assert wi == len(words), f'分窗漏词：{wi}/{len(words)}'
    return spans


def adjacent_timed_word(i, step):
    """沿词序找发声词或 drop；越过首尾时返回 -1 或词数。"""
    j = i + step
    while 0 <= j < len(words) and not cons_txt[j] and j not in drop_indices:
        j += step
    return j


def first_word_vad_anchor(i, base_lo, base_hi):
    """只用旧词范围和 p1a 声学证据，在模型运行前确定安全的任务头。"""
    if args.no_auto_anchor:
        return None
    w = words[i]
    old_ws, old_we = w['ws'], w['we']
    # 主 VAD 外的静音前引可以回正；主 VAD 内只有 p1a 已标出的
    # orphan/weak 且 vs 指向下一块时才动，保住真正的弱音和普通词头。
    current_block = next((k for k, (a, b) in enumerate(VB) if a <= old_ws < b), None)
    in_voice = current_block is not None
    if in_voice and not (w.get('orphan') and w.get('weak')):
        return None
    if w.get('orphan') and not w.get('weak'):
        return None
    previous = adjacent_timed_word(i, -1)
    if in_voice:
        # 当前块可能是前词尾音；必须有前词完整覆盖剩余语音，且 p1a
        # 已独立把该 orphan/weak 词重定位到下一块，才可跨过它。
        _, current_end = VB[current_block]
        if previous < 0 or words[previous]['we'] < current_end - ANCHOR_VS_TOLERANCE:
            return None
        next_block = current_block + 1
    else:
        next_block = next((k for k, (a, _) in enumerate(VB) if a > old_ws), None)
    if next_block is None or next_block >= len(VB):
        return None
    target, block_end = VB[next_block]
    # 回填时间只保留毫秒；锚点向上取整，避免任务起点落在目标块前。
    anchor_start = float(Decimal(str(target)).quantize(Decimal('0.001'), rounding=ROUND_CEILING))
    move = round(target - old_ws, 6)
    # 一定先选紧邻块再查阈值；若该块太近、太短或超界，不能跳到更晚的块。
    if not (ANCHOR_MIN_MOVE <= move <= ANCHOR_MAX_MOVE):
        return None
    if not base_lo <= anchor_start < min(base_hi, block_end):
        return None
    available_end = min(block_end, old_we, base_hi)
    following = adjacent_timed_word(i, 1)
    if following < len(words):
        available_end = min(available_end, words[following]['ws'])
    if round(available_end - anchor_start, 6) < ANCHOR_MIN_VAD:
        return None
    if previous >= 0 and target < words[previous]['we']:
        return None
    prior_vs = w.get('vs', old_ws)
    if w.get('weak') and prior_vs < target - ANCHOR_VS_TOLERANCE:
        return None
    if in_voice and abs(prior_vs - target) > ANCHOR_VS_TOLERANCE:
        return None
    audit = {'word_index': i, 'text': w['t'], 'old_ws': old_ws,
             'new_ws': anchor_start,
             'reason': 'orphan_weak_vad_start' if in_voice else 'silence_vad_start',
             'source': 'p1a2_auto_vad'}
    return audit, (anchor_start, available_end, block_end)


def anchor_reference(i, anchors):
    return anchors[i]['new_ws'] if i in anchors else words[i]['ws']


def make_alignment_jobs(wins, spans):
    """把全片 VAD 窗裁成只围绕保留文本的对齐任务。

    keep.drop 可能删掉一句里的口头语，也可能删掉整段乃至数十分钟。ForcedAligner
    假设任务音频和任务文本大体同源，所以任何显式 drop 边界都必须拆任务；否则
    被删声音仍在音频里，会挤压两侧时码。任务音频默认取首尾保留词的原 ws/we；
    多词任务始终保留完整裁窗和文本，整窗通过后才单独回正首词。
    无显式 drop 但声学间隙过大时也拆开。
    """
    jobs, anchors, anchor_bounds = [], {}, {}
    for window_index, ((base_lo, base_hi), (span_i0, span_i1)) in enumerate(zip(wins, spans)):
        if span_i1 < span_i0:
            continue
        active = [i for i in range(span_i0, span_i1 + 1) if cons_txt[i]]
        if not active:
            continue
        groups = [[active[0]]]
        for i in active[1:]:
            prev = groups[-1][-1]
            crosses_drop = any(x in drop_indices for x in range(prev + 1, i))
            if crosses_drop or words[i]['ws'] - words[prev]['we'] > SPARSE_GAP_MAX:
                groups.append([i])
            else:
                groups[-1].append(i)
        for group in groups:
            i0, i1 = group[0], group[-1]
            crossed = [i for i in range(i0, i1 + 1) if i in drop_indices]
            if crossed:
                raise AssertionError(
                    f'窗{window_index} 保留词[{i0}-{i1}] 内部仍含 drop {crossed[:12]}；'
                    '显式 drop 边界必须拆成独立对齐任务'
                )
            lo = max(base_lo, words[i0]['ws'])
            hi = min(base_hi, words[i1]['we'])
            anchor_result = first_word_vad_anchor(i0, base_lo, base_hi)
            if anchor_result is not None:
                anchor, (safe_start, safe_end, block_end) = anchor_result
                anchors[i0] = anchor
                anchor_bounds[i0] = (safe_start, min(safe_end, hi), block_end)
            if hi <= lo:
                raise AssertionError(
                    f'窗{window_index} 保留词[{i0}-{i1}] 裁窗非法：{lo:.3f}-{hi:.3f}s'
                )
            jobs.append((window_index, lo, hi, i0, i1))
    return jobs, anchors, anchor_bounds

# ---- 3/4) 逐窗对齐 + 字→词回填 ----
def align_chars(aligner, text, lo, hi, job_index, window_index):
    seg = AUDIO[int(lo * SR):int(hi * SR)]
    # Qwen 的 CJK 会天然逐字 tokenize，但连续拉丁/数字会合成一个 word-level 单元。
    # 显式按字符加空格，强制所有语种字符都各自产生真实时间戳；空格不参与 got 对账。
    aws = aligner.align(seg, ' '.join(text), 'Chinese')
    # 对齐单元 → 字符级时间流。多字符单元只有整体边界，内部没有真实字时；
    # 旧实现曾在线性均摊后冒充“精确字级”，现一律失败，禁止隐形插值回退。
    chars, ct = [], []
    for aw in aws:
        t_ = ''.join(aw.text.split())
        if not t_:
            continue
        if len(t_) != 1:
            raise AssertionError(
                f'任务{job_index}/原窗{window_index} 对齐器返回多字符单元「{t_}」'
                f'[{aw.start_time:.3f}-{aw.end_time:.3f}]；'
                '内部没有真实字级边界，禁止线性均摊。请切换/配置逐字符输出的 aligner'
            )
        chars.append(t_)
        ct.append((aw.start_time, aw.end_time))
    got = ''.join(chars)
    if got != text:
        # 报错前给足上下文：第一处不一致的前后 20 字
        p = next((x for x in range(min(len(got), len(text))) if got[x] != text[x]),
                 min(len(got), len(text)))
        raise AssertionError(
            f'任务{job_index}/原窗{window_index} [{lo:.0f}-{hi:.0f}s] '
            f'对齐字数/文本不符：输出 {len(got)} vs 输入 {len(text)}\n'
            f'   首异 @{p}：输出「{got[max(0,p-20):p+20]}」\n'
            f'            输入「{text[max(0,p-20):p+20]}」')
    return ct


def word_timing(text, ct, lo):
    rows = [{'c': ch, 's': round(lo + start, 3), 'e': round(lo + end, 3)}
            for ch, (start, end) in zip(text, ct)]
    return rows[0]['s'], rows[-1]['e'], rows


def run_pass(win_max, aligner):
    wins = make_windows(win_max)
    spans = assign_words(wins)
    jobs, anchors, anchor_bounds = make_alignment_jobs(wins, spans)
    print(f'对齐: {len(wins)} 个全片窗 → {len(jobs)} 个保留文本任务（≤{win_max:.0f}s）'
          ' · 模型 Qwen3-ForcedAligner-0.6B')
    new_ws = [None] * len(words)
    new_we = [None] * len(words)
    new_chars = [None] * len(words)
    # 不进 aligner 的词也必须拿到确定结果：drop 保留原时间；纯标点/整并余词先给
    # 零长锚点，若位于对齐任务内会在逐词回填时改挂到前一保留词末尾。
    for i in range(len(words)):
        if i in drop_indices:
            new_ws[i], new_we[i] = words[i]['ws'], words[i]['we']
            new_chars[i] = []
        elif not cons_txt[i]:
            anchor = round(words[i]['vs'], 3)
            new_ws[i] = new_we[i] = anchor
            new_chars[i] = []
    for job_index, (window_index, lo, hi, i0, i1) in enumerate(jobs):
        text = ''.join(cons_txt[i0:i1 + 1])
        assert text, f'任务{job_index} 不应为空文本'
        ct = align_chars(aligner, text, lo, hi, job_index, window_index)
        # 逐词消耗字符
        pos = 0
        prev_end = lo
        moves = []
        for i in range(i0, i1 + 1):
            n = len(cons_txt[i])
            if i in drop_indices:
                # 不参与 aligner，也不让它占据/推动保留词的字符流。
                new_ws[i], new_we[i] = words[i]['ws'], words[i]['we']
                new_chars[i] = []
                continue
            if n == 0:                          # 空字词（fix 整并余词/纯标点）：挂前词末尾
                new_ws[i] = new_we[i] = round(prev_end, 3)
                new_chars[i] = []
                continue
            new_ws[i], new_we[i], new_chars[i] = word_timing(cons_txt[i], ct[pos:pos + n], lo)
            moves.append(abs(lo + ct[pos][0] - words[i]['ws']))
            prev_end = new_we[i]
            pos += n
        assert pos == len(text), f'任务{job_index}/原窗{window_index} 回填消耗不平：{pos}/{len(text)}'
        moves.sort()
        med = moves[len(moves) // 2] if moves else 0.0
        # 已到最小窗时，可回正单词的最终中位偏移在锚点裁窗上验收。
        check_after_anchor = win_max == WIN_MAX_RETRY and i0 == i1 and i0 in anchors
        if med > 0.5 and not check_after_anchor:
            raise AssertionError(
                f'任务{job_index}/原窗{window_index} [{lo:.0f}-{hi:.0f}s] '
                f'新旧 ws 中位偏移 {med:.2f}s > 0.5s（疑窗错位）'
            )
        head_move = abs(new_ws[i0] - words[i0]['ws'])
        tail_move = abs(new_we[i1] - words[i1]['we'])
        print(f'   任务{job_index}/原窗{window_index}: [{lo:7.1f}-{hi:7.1f}s] '
              f'词[{i0}-{i1}] {len(text)} 字 · ws 中位移 {med*1000:.0f}ms'
              f' · 端点 {head_move*1000:.0f}/{tail_move*1000:.0f}ms')
    return new_ws, new_we, new_chars, jobs, anchors, anchor_bounds

# ---- 对齐器实例化（平台分派）----
# macOS 原路径：mlx_qwen3_asr.ForcedAligner —— Apple Metal 专属，Windows 无任何轮子。
# Windows 路径：脚本_win/aligner_win.py 的 Qwen3ForcedAligner，用**同款权重**
#   Qwen3-ForcedAligner-0.6B（官方 PyTorch/Transformers 实现）复刻同一个 align() 契约：
#   align(audio16k_float32, ' '.join(text), 'Chinese') → 每项单字符 {text, start_time, end_time}。
# 两者在小字符级时间的产出上已做 D2 闸门验收（四项判定 + silero-vad 声学旁证，
# 见 03_Windows迁移分析/02_实测记录.md 的 D2 节），故此处只做分派、不改任何对齐语义。
try:
    from mlx_qwen3_asr import ForcedAligner
except ImportError:
    _SCRIPTS_WIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '脚本_win')
    if os.path.isdir(_SCRIPTS_WIN) and _SCRIPTS_WIN not in sys.path:
        sys.path.insert(0, _SCRIPTS_WIN)
    from aligner_win import Qwen3ForcedAligner as ForcedAligner
al = ForcedAligner()
try:
    new_ws, new_we, new_chars, alignment_jobs, anchors, anchor_bounds = run_pass(WIN_MAX_DEFAULT, al)
except AssertionError as e:
    print(f'⚠ 240s 窗对齐断言失败，缩窗 {WIN_MAX_RETRY:.0f}s 重试一轮：\n   {e}')
    new_ws, new_we, new_chars, alignment_jobs, anchors, anchor_bounds = run_pass(WIN_MAX_RETRY, al)  # 再炸就非零退出

# 全局窗口已选定。只重对齐首词，后续发声词沿用原窗结果。
for job_index, (window_index, _, hi, i0, i1) in enumerate(alignment_jobs):
    if i0 not in anchors:
        continue
    lo = anchors[i0]['new_ws']
    head_hi = hi if i0 == i1 else min(hi, words[i0]['we'], anchor_bounds[i0][2])
    if head_hi <= lo:
        raise AssertionError(f'窗{window_index} 首词[{i0}] 裁窗非法：{lo:.3f}-{head_hi:.3f}s')
    ct = align_chars(al, cons_txt[i0], lo, head_hi, job_index, window_index)
    if i0 == i1 and abs(ct[0][0]) > 0.5:
        raise AssertionError(f'任务{job_index}/原窗{window_index} 单词回正后 ws 中位偏移'
                             f' {abs(ct[0][0]) * 1000:.1f}ms > 500ms（疑窗错位）')
    new_ws[i0], new_we[i0], new_chars[i0] = word_timing(cons_txt[i0], ct, lo)

# ---- 4b) VAD 主块钳制（2026-08-06 C2637 首跑实证，缺它 p1b 炸 11 处 A1/A3）----
# 对齐器的系统性短板：把词头/词尾的静音、呼吸裹进词区间——实测「怎么」标 1.84s
# 横跨 0.80s 的块间隙（真实发音只在前块内），「案」尾多裹 0.55s 静音跨进下一块。
# 后果：① 词骑在块间隙上，停顿候选发现不到间隙，段内残留 0.5~0.8s 死静音（A3）；
#       ② 词头标进块前静音，段头跟着提前，带静音进成片（A1）。
# 修法与旧架构同源：p1a 的 vs/ve 本来就锚块边界（块首词 vs=块起、块末词 ve=块止）。
# 规则：词的时间不许越出它的【主块】（重叠最大的 VAD 块）——
#   ws=max(ws, 主块起)：只钳「早于主块起」的越界；残声治理靠 ws【晚于】块起，不受影响。
#   we=min(we, 主块止)：块外弱音拖尾按块止裁，与旧架构块末词 ve=块止 完全同口径。
# 与任何主块都不相交的词（纯弱音/幻觉）保持对齐时间原样——内容红线，A1/A2 对
# 纯弱音段本来就有「弱音段」豁免口径。
n_ch = n_ct = 0
for i in range(len(words)):
    if not cons_txt[i] or new_we[i] <= new_ws[i]:
        continue
    s_, e_ = new_ws[i], new_we[i]
    best, bx, by = 0.0, None, None
    for x, y in VB:
        ov = min(y, e_) - max(x, s_)
        if ov > best:
            best, bx, by = ov, x, y
    if bx is None:
        continue
    if s_ < bx - 1e-6:
        new_ws[i] = round(bx, 3); n_ch += 1
    if e_ > by + 1e-6:
        new_we[i] = round(by, 3); n_ct += 1
    if new_we[i] < new_ws[i]:
        new_we[i] = new_ws[i]
print(f'      VAD 主块钳制: 头 {n_ch} / 尾 {n_ct}（对齐器裹进词区间的块外静音已裁）')

# 锚点只批准最终起音落在目标 VAD 块和原词轴安全邻域内。
# 回正后的首词还须与两侧最终词界相容，包括未参与对齐的 drop 邻词。
for i, (safe_start, safe_end, block_end) in anchor_bounds.items():
    # 目标块尾和下一词原始起点均不含；其他裁窗上界沿用闭区间。
    previous = adjacent_timed_word(i, -1)
    following = adjacent_timed_word(i, 1)
    end_exclusive = safe_end == block_end or (following < len(words) and safe_end == words[following]['ws'])
    within_end = new_ws[i] < safe_end if end_exclusive else new_ws[i] <= safe_end
    if not (safe_start <= new_ws[i] and within_end):
        raise AssertionError(
            f'VAD 首词回正越界：词[{i}]「{words[i]["t"]}」'
            f'最终起音 {new_ws[i]:.3f}，'
            f'安全起音范围 [{safe_start:.3f}, {safe_end:.3f}{")" if end_exclusive else "]"}'
            f'，目标块尾 {block_end:.3f} 不含'
        )
    # 最终词界逐毫秒验收，drop 邻词保留原时码，保留邻词使用原窗对齐时码。
    if previous >= 0 and new_ws[i] < new_we[previous]:
        raise AssertionError(f'VAD 首词回正越界：词[{i}] 起音 {new_ws[i]:.3f} 与前词重叠')
    if following < len(words) and new_we[i] > new_ws[following]:
        raise AssertionError(f'VAD 首词回正越界：词[{i}] 词尾 {new_we[i]:.3f} 与后词重叠')
    # 两侧占位点均保持零时长，按词序限制在相邻词的最终边界之间。
    for left, right in ((previous, i), (i, following)):
        for j in range(left + 1, right):
            point = new_ws[j]
            if j > 0:
                point = max(point, new_we[j - 1])
            if right < len(words):
                point = min(point, new_ws[right])
            new_ws[j] = new_we[j] = point

def describe_vad_position(ws):
    """描述输入端点与原始 VAD 块的位置，仅供端点断言排障。"""
    previous_end = None
    for start, end in VB:
        if start <= ws <= end:
            return f'落在 VAD 块 [{start:.3f}, {end:.3f}] 内'
        if ws < start:
            gap = (f'落在 {previous_end:.3f}–{start:.3f} 静音区内'
                   if previous_end is not None else '落在首个 VAD 块前的静音区')
            return f'{gap}（距下一 VAD 块起点 +{start - ws:.3f}s）'
        previous_end = end
    if previous_end is None:
        return '无 VAD 语音块可比较'
    return f'落在末个 VAD 块后的静音区（距末块终点 {previous_end:.3f} 已过 {ws - previous_end:.3f}s）'


def boundary_drop_spans(i0, i1):
    """取得紧贴任务两侧的完整 drop 区间，不用摘要文本参与匹配。"""
    spans = []
    for side, boundary, step in (('前', i0 - 1, -1), ('后', i1 + 1, 1)):
        if boundary not in drop_indices:
            continue
        edge = boundary
        while edge + step in drop_indices:
            edge += step
        a, b = sorted((boundary, edge))
        spans.append((side, a, b))
    return spans


def describe_boundary_drops(spans):
    """列出任务边界外已删区间的原始时码及文本摘要。"""
    rows = []
    for side, a, b in spans:
        label = ''.join(words[j]['t'] for j in range(a, b + 1))
        summary = label if len(label) <= 20 else label[:20] + '…'
        rows.append(f'{side}词[{a}-{b}]「{summary}」[{words[a]["ws"]:.3f}, {words[b]["we"]:.3f}]')
    return '、'.join(rows) if rows else '无紧贴任务边界的 drop'


def describe_near_repeats(i, spans):
    """列出邻近同词及边界 drop 内连续词的同文证据，供人工复听。"""
    target = ''.join(_KEEP_CH.findall(words[i]['t']))
    matches = set()
    if target:
        for j in range(max(0, i - 12), min(len(words), i + 13)):
            if j != i and ''.join(_KEEP_CH.findall(words[j]['t'])) == target:
                matches.add((j, j))
        for _, first, last in spans:
            tokens = [''.join(_KEEP_CH.findall(words[j]['t'])) for j in range(first, last + 1)]
            for start, token in enumerate(tokens):
                if not token or not target.startswith(token):
                    continue
                pos = 0
                for end in range(start, len(tokens)):
                    if not target.startswith(tokens[end], pos):
                        break
                    pos += len(tokens[end])
                    if pos == len(target):
                        matches.add((first + start, first + end))
                        break
    # 已删的同词优先，避免被三个更近的保留词挤出诊断摘要。
    ranked = sorted(matches, key=lambda m: (m[0] not in drop_indices, min(abs(j - i) for j in m), m))
    rows = []
    for a, b in ranked[:3]:
        indices = str(a) if a == b else f'{a}-{b}'
        label = ''.join(words[j]['t'] for j in range(a, b + 1))
        kind = 'drop' if a in drop_indices else '保留'
        rows.append(f'词[{indices}]「{label}」[{words[a]["ws"]:.3f}, {words[b]["we"]:.3f}]({kind})')
    return '、'.join(rows) or '邻近 12 词及边界 drop 区间无同词'


# 钳制是对齐后的第二次时间变换；不能只在钳制前查端点。
# 逐岛再验一次，防止少数首尾词被大幅内收却被全片中位数掩盖。
for job_index, (window_index, lo, hi, i0, i1) in enumerate(alignment_jobs):
    first_active = next(i for i in range(i0, i1 + 1) if cons_txt[i])
    last_active = next(i for i in range(i1, i0 - 1, -1) if cons_txt[i])
    head_move = abs(new_ws[first_active] - anchor_reference(first_active, anchors))
    tail_move = abs(new_we[last_active] - words[last_active]['we'])
    failed = []
    if head_move > POST_VAD_ENDPOINT_MOVE_MAX:
        failed.append(first_active)
    if tail_move > POST_VAD_ENDPOINT_MOVE_MAX and last_active not in failed:
        failed.append(last_active)
    if failed:
        boundary_spans = boundary_drop_spans(i0, i1)
        details = []
        for i in failed:
            w = words[i]
            # 保留附近的 drop 标记，方便定位被删的迟疑音或另一遍复述。
            context = ''.join(
                f'〔删:{words[j]["t"]}〕' if j in drop_indices else words[j]['t']
                for j in range(max(0, i - 3), min(len(words), i + 4))
            )
            details.append(
                f'词[{i}]「{w["t"]}」whisper ws {w["ws"]:.3f} {describe_vad_position(w["ws"])}，'
                f'we {w["we"]:.3f}，钳制后 [{new_ws[i]:.3f}, {new_we[i]:.3f}]，邻词「{context}」'
                f'；旧 we {describe_vad_position(w["we"])}，'
                f'旧/新词长 {w["we"] - w["ws"]:.3f}/{new_we[i] - new_ws[i]:.3f}s'
                f'（{len(cons_txt[i])} 字），任务边界外已删 {describe_boundary_drops(boundary_spans)}，'
                f'近重复词 {describe_near_repeats(i, boundary_spans)}'
            )
        raise AssertionError(
            f'任务{job_index}/原窗{window_index} [{lo:.3f}, {hi:.3f}] VAD 钳制后端点偏移过大：'
            f'首词 {head_move:.2f}s / 尾词 {tail_move:.2f}s'
            f'（VAD 钳制后阈值 {POST_VAD_ENDPOINT_MOVE_MAX:.2f}s）' + ' '.join('；'.join(details).splitlines())
        )

# 字级时间同步钳制到最终词边界。p3 会直接消费它，不再整段线性猜时间。
for i, rows in enumerate(new_chars):
    if rows is None:
        continue
    prev = new_ws[i]
    for row in rows:
        row['s'] = round(min(max(row['s'], prev, new_ws[i]), new_we[i]), 3)
        row['e'] = round(min(max(row['e'], row['s']), new_we[i]), 3)
        prev = row['e']

# ---- 5) 全片合理性断言 ----
assert all(x is not None for x in new_ws), 'p1a2: 有词没拿到对齐时间'
assert all(x is not None for x in new_chars), 'p1a2: 有词没拿到字级对齐时间'
_aligned_indices = [i for i in range(len(words)) if i not in drop_indices and cons_txt[i]]
if not _aligned_indices:
    sys.exit('⛔ p1a2: drop/fix 后没有任何可强制对齐的保留文本')
for a, b in zip(_aligned_indices, _aligned_indices[1:]):
    assert new_ws[b] >= new_ws[a] - 1e-6, \
        f'词时间非单调：词{a}({new_ws[a]}) → 词{b}({new_ws[b]})'
    assert new_ws[b] >= new_we[a] - 0.005, \
        f'相邻词时间重叠：词{a}({new_ws[a]}-{new_we[a]}) → 词{b}({new_ws[b]}-{new_we[b]})'
for i in range(len(words)):
    assert new_we[i] >= new_ws[i], f'词{i} we<ws：{new_ws[i]}→{new_we[i]}'
    assert ''.join(x['c'] for x in new_chars[i]) == cons_txt[i], \
        f'词{i} 字级文本与对齐文本不符'
    assert all(new_ws[i] <= x['s'] <= x['e'] <= new_we[i] for x in new_chars[i]), \
        f'词{i} 字级时间越出词边界'
_mv = sorted(abs(new_ws[i] - anchor_reference(i, anchors))
             for i in range(len(words)) if cons_txt[i])
med_all, p90_all = _mv[len(_mv) // 2], _mv[int(len(_mv) * 0.9)]
assert med_all <= 0.5, f'全片新旧 ws 中位偏移 {med_all:.2f}s > 0.5s'

history = track.get('anchor_corrections', [])
if not isinstance(history, list):
    raise AssertionError('p1a2: word_track.anchor_corrections 必须是数组，不能覆盖既有审计')
for i in sorted(anchors):
    row = dict(anchors[i], final_ws=new_ws[i])
    history.append(row)
if anchors:
    track['anchor_corrections'] = history

# ---- 6) 回写：ws/we 与 vs/ve 同步为对齐时间；blk 重判；orphan/weak 保持 ----
def blk_overlap(s_, e_):
    best, bi = 0.0, -1
    for k, (x, y) in enumerate(VB):
        ov = min(y, e_) - max(x, s_)
        if ov > best:
            best, bi = ov, k
    return bi

n_reblk = 0
for i, w in enumerate(words):
    if i in drop_indices:
        # drop 不写入任何强制对齐推断；保留 p1a 的原始声学字段供留删审计。
        w['align_text'] = ''
        w['char_times'] = []
        w['alignment_skipped'] = 'drop'
        continue
    w['ws'], w['we'] = new_ws[i], new_we[i]
    w['vs'], w['ve'] = new_ws[i], new_we[i]
    w['align_text'] = cons_txt[i]
    w['char_times'] = new_chars[i]
    w.pop('alignment_skipped', None)
    nb = blk_overlap(new_ws[i], new_we[i]) if new_we[i] > new_ws[i] else blk_overlap(new_ws[i] - 0.02, new_ws[i] + 0.02)
    if nb != w.get('blk', -1):
        w['blk'] = nb; n_reblk += 1

# 词轴外残声必须成为后续显式裁决项，不能只在终端打印后丢失。
resid = []
for k, (x, y) in enumerate(VB):
    first = next((i for i in range(len(words))
                  if words[i].get('blk') == k and cons_txt[i]), None)
    if first is not None and new_ws[first] - x >= 0.12:
        resid.append({
            'residual_id': f'R{k:04d}',
            'block_index': k,
            'start': round(float(x), 6),
            'end': round(float(new_ws[first]), 6),
            'duration': round(float(new_ws[first] - x), 6),
            'next_word_index': first,
            'next_word_text': words[first]['t'],
        })
track['residual_candidates'] = resid

# 备份原 whisper 词轴（输入若已是对齐版——重复跑 p1a2——不覆盖既有备份）
bak = f'{WORK}/word_track.whisper备份.json'
if track.get('aligner') is None:
    shutil.copy(f'{WORK}/word_track.json', bak)
track['aligner'] = 'Qwen/Qwen3-ForcedAligner-0.6B'
track['char_timing'] = 'forced-aligner-char@1'
with open(f'{WORK}/word_track.json', 'w') as stream:
    json.dump(track, stream, ensure_ascii=False, indent=1)
for i, anchor in anchors.items():
    label = ' '.join(anchor['text'].splitlines())
    print(f'      VAD 首词回正: 词[{i}]「{label}」'
          f' {anchor["old_ws"]:.3f}→锚点 {anchor["new_ws"]:.3f}s'
          f' · 实际起音 {new_ws[i]:.3f}s · {anchor["reason"]}')

# ---- 7) 统计 ----
print(f'词轴对齐: {len(words)} 词 · ws 移动 中位 {med_all*1000:.0f}ms / p90 {p90_all*1000:.0f}ms'
      f' · blk 重判 {n_reblk} · 备份 {os.path.basename(bak)}')
fixw = []
for it in kp.get('fix', []):
    i0, i1, new = it[0], it[1], it[2]
    old_len = sum(len(words[i]['t']) for i in range(i0, i1 + 1))
    if len(new) != old_len:
        fixw.append(f'词{i0}「{new}」{new_we[i0]-new_ws[i0]:.2f}s [{new_ws[i0]:.2f}-{new_we[i0]:.2f}]')
if fixw:
    print('      fix 整并/补字词新时长: ' + ' · '.join(fixw[:8]))
print(f'      块头词轴外残声候选 {len(resid)} 处（块起→首词真实起音 ≥0.12s，'
      f'已写入 word_track.residual_candidates，必须逐项裁决）')
for item in resid[:6]:
    print(f'         块{item["block_index"]} @{item["start"]:.2f}s '
          f'首词「{item["next_word_text"]}」起音 {item["end"]:.2f}s'
          f'（残声 {item["duration"]*1000:.0f}ms）')
