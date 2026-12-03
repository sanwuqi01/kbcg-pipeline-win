# 剪辑工作台 · Agent 运行守则（Windows 通用坑 + 管线避坑）

> 写给下一个跑工作台的 agent：动手前先读完这页，能省一半往返。
> 宿主环境的命令**照抄，别试错**；管线坑是「遇到症状直接对症」，不用重新排查。
>
> **动手写第一份 JSON 之前，先过一遍《AGENT开工反问清单.md》（同目录）——先问/查清楚再干，别跑完再返工。**

---

## 1. Windows / 宿主环境通用坑（照抄命令，别试错）

| 场景 | 别这样做 | 这样做 |
|---|---|---|
| 跑状态机 | ❌ 双击 `剪辑.cmd`（含 `pause`，非交互环境卡死） | ✅ pwsh：`$env:PYTHONUTF8="1"; python -X utf8 工具/剪辑.py run` |
| 选命令工具 | ❌ Bash 工具（shim 缺 coreutils，`ls`/`grep` 都可能没有） | ✅ 一律用 PowerShell 工具；**它吞 stdout**（只回 exit code）→ 输出重定向到文件再 Read |
| 中文乱码 | ❌ 直接 `> 文件` 重定向（系统按 GBK 解码 python 的 UTF-8 输出 → 乱码） | ✅ 命令前加 `[Console]::OutputEncoding=[Text.Encoding]::UTF8`，重定向用 `*>&1 \| Out-File -Encoding utf8 <文件>` |
| bash 语法残留 | ❌ `PYTHONUTF8=1 python ...`（前缀设环境变量是 bash 写法，pwsh 直接报错） | ✅ pwsh 写法：`$env:PYTHONUTF8="1"; python -X utf8 ...` |
| 长输出 | ❌ 指望从工具回显里读长输出 | ✅ 重定向到文件再 Read；查文件用 Glob/Grep/Read 工具 |
| 写路径 | ❌ `/e/00 ...` 这类 Unix 风格路径 | ✅ 一律 Windows 正斜杠 `E:/某个 目录/...`（含空格路径加引号） |

**标准一条龙模板**（跑完用 Read 工具读 `运行记录\_输出.txt`）：

```powershell
[Console]::OutputEncoding=[Text.Encoding]::UTF8; $env:PYTHONUTF8="1"; python -X utf8 工具/剪辑.py status *>&1 | Out-File -Encoding utf8 运行记录\_输出.txt
```

---

## 2. 管线通用坑（遇到症状直接对症，别重新排查）

1. **合并报 frame_rate_raw 冲突**：VFR 素材各期 ffprobe 分数不同、VFR 丢帧把容器 avg 再拉低一点，都是**正常现象**。`合并草稿.py` 已带浮点容差 3.0%；真档位差（30 vs 25 = 16.7%）仍会响亮失败。不要再去核素材。
2. **登记草稿箱报「索引不存在」**：`--root-meta` 必须传 **`root_meta_info.json` 文件路径**。若两份草稿 JSON 字节不一致，移走并备份旧稿。在报错给出的索引中，核对 `draft_fold_path` 与旧稿原目录，或核对 `draft_id` 与备份草稿的元数据，只清理与失败草稿匹配的条目。单期重跑 `pipeline.py finalize "<原工作目录>" jianying`，多期按原选期和顺序重跑合并。两者均自动登记，若新稿已通过验收但仍缺登记，再用提示的索引路径补登。
3. **F1 帧级验收 A1 FAIL（段头早于发音数帧）**：先查 word_track 里的 **orphan/weak 零时长幻词**（ws==we，blk=-1），按验收报告反推真实起音改时码（onset = in + fail_frames/60 + 0.014），**不要去改段或切口**。改完重跑建段之后的所有步骤；表达候选会自动重建并继承旧裁决，只需补 pending 项。
4. **对齐报「VAD 钳制后端点偏移过大」**。`p1a2` 比较任务首词实际起音与本次采用的首词锚点，并比较尾词实际终点与 Whisper 原词尾。任一偏移超过 0.65s 即在写回前中止。
   - **查看自动回正记录。** 默认在裁任务窗时检查首保留词。每次成功回正打印一行，并追加到 `word_track.json.anchor_corrections`。用 `word_index`、`text` 定位原声，`old_ws` 是 Whisper 起点，`new_ws` 是 VAD 任务锚点，`final_ws` 是模型对齐并经 VAD 钳制后的实际起音。记录给出 `reason` 和 `source="p1a2_auto_vad"`。要用旧锚点复现，运行 `"%PY%" "%BASE%\脚本\p1a2_对齐词轴.py" "<工作目录>" --no-auto-anchor`，输入使用未对齐的词轴。
   - **判断回正能否使用。** 静音区首词只考虑紧邻的下一块（`reason=silence_vad_start`）。块起须比 `ws` 晚 0.08–1.25s，且不早于前词尾。在原词尾、下一词起和任务窗界之前，目标块至少要容纳本词 0.04s。标为 `orphan` 且无 `weak` 证据时保持原锚点。有 `weak` 证据且 `vs` 比候选起点早超过 0.03s 时保留该弱音。若 `ws` 在有声块内，仅当 `orphan` 和 `weak` 同时为真、前词覆盖当前块余音（容差 0.03s），且 `vs` 与下一块起点相差不超过 0.03s，才允许采用该块（`reason=orphan_weak_vad_start`）。
   - **锚点落在静音区**。若日志显示 `ws` 在两块之间或首末块外，听相邻块开头和结尾，确认该词实际属于哪块。在词轴工序按真实起音修正锚点；弱音可能落在 VAD 块外，不能仅凭块边界把词移到下一块。
   - **拉长词吞迟疑**。若同一遍里只有一次该词，回听词尾到下一词头，分清持续发音和后接的「呃」、停顿。按最后一个字的真实收声修正词尾；迟疑音的留删或停顿压缩回到对应的内容、表达审查闸口裁决。
   - **近重复 take**。若相邻两遍都有相同字句，对照任务首尾的 `ws/we` 和 `keep.drop` 下标，确认保留文本对应哪一遍。`p1a2` 会在显式 drop 处分任务。把保留词的锚点对回选中的读法；两遍确属有意强调时，在内容闸口保留两遍，停顿另审。

   **核对建段采用的起音**。`p1` 取组内能用于定边界的首末词，整组均为幻词时跳过。若首词 `vs` 至末词 `ve` 与任一 VAD 块重叠超过 0.05s，初始段头按以下顺序计算。

   1. 首词的 `char_times` 有数值型 `s` 时取最早的一个。没有数值型 `s` 时，只有 `align_text` 和 `char_times` 均非空且 `ve > vs` 才取 `ws`，其余取 `vs`。将所选时间向下取整到帧，再退 2 帧，最低为第 0 帧。
   2. 仅在没有数值型字起点时检查 RMS 内收。若紧前一个词已删，其 `ve` 与当前首词的 `vs` 落在同一有效 VAD 块（块边界容差 0.02s），且该 `vs` 命中 RMS 出声区间（容差 0.01s），将区间起点同样向下取帧并退 2 帧、钳到第 0 帧。只在所得段头更晚时采用。

   若没有上述 VAD 重叠，初始段头取首词 `vs - 0.02s`。两条路径都检查弱音保护：首词同时标有 `orphan` 和 `weak` 且 `vs` 早于初始段头时，扩到 `vs - 0.02s`。修正起音后核对对应的逐字时间及 `ws/we`、`vs/ve`，再检查建段结果。

   **对齐完成后恢复 drop 词**。原词带有 `alignment_skipped="drop"`、空的 `align_text` 和 `char_times`。按以下顺序恢复。

   1. 在内容闸口修订并验证 `keep`，保留 `word_track.whisper备份.json`。按 `p1a2_对齐词轴.py` 的 `keep.fix` 和 `_KEEP_CH` 规则得到每个恢复词的 `align_text`。每段连续恢复的有声文本单独对齐。复听并记下该段在全片的起止秒数 `lo, hi`，从已核对指纹的 `_vad16k.wav` 读取对应的单声道 PCM16 样本 `[int(lo*16000):int(hi*16000)]`，转成 float32 并除以 32768 得到 `seg`。
   2. 在 Skill 目录用 `"%PY%"` 启动 Python，执行 `import sys; sys.path.insert(0, "脚本_win")` 和 `from aligner_win import Qwen3ForcedAligner`。把本段各词的 `align_text` 顺序拼为 `text`，调用 `Qwen3ForcedAligner().align(seg, ' '.join(text), 'Chinese')`。逐项核对返回的非空单元均为单字，拼接结果与 `text` 完全一致，再按各词字数分回。每个单元的时码相对片段起点，全片字时为 `s = round(lo + aw.start_time, 3)`、`e = round(lo + aw.end_time, 3)`。只回填恢复词的 `align_text` 和逐字 `{c,s,e}`。按 `p1a2` 用首末字定词界、按主 VAD 块钳制，并把字时限制在最终词界内。同步 `ws=vs`、`we=ve`，重判 `blk`，核对与相邻保留词的时间顺序后清除 `alignment_skipped`。禁止均摊字时或对已对齐词轴整片重跑 `p1a2`。
   3. 在 Skill 目录显式运行 `"%PY%" 脚本/p1a3_字缝吸附.py "<工作目录>" --force`。状态机的 `_char_snapped` 在旧 `char_snap_report.json` 存在、词轴的 `char_snap` 为真或该期已交付时都会跳过吸附。核对新报告和词轴，复听恢复词与相邻词的字缝，检查词界、块归属及重算的块头残声候选。
   4. 再运行工作台，让 `p1c` 按新指纹刷新表达候选，补判待审项后重新建段。复核 `structure.json` 引用的新段号和顺序，确认 `p2` 已生成对应的 `rough_segments.json`。旧 `cut_review.json` 存在时工作台会跳过清单生成，即使听审闸口因清单过期而重开。先把旧清单移到备份位置，再在 Skill 目录运行 `"%PY%" 脚本/p2b_生成切口清单.py "<工作目录>"` 生成新清单；该脚本拒绝覆盖已有记录。
   5. 按《工序与闸口》闸口 5 逐段听头尾、逐个真实切口连播左右两段，在新清单逐项填写听审结果、备注和必要的余量例外，最后填写 `review.status`、复审人及时间。旧 `decision_lock.json` 存在时工作台会跳过 F1。听审完成后，在 Skill 目录显式运行 `"%PY%" 脚本_win/pipeline.py f1 "<工作目录>" --force`，确认验收通过并生成新锁后再继续字幕分卡。

5. **合并草稿不带 `--only` 会把后续日期未交付的期一起卷进来**（卡死在「还没就绪」）。挑期合并：`python 工具/合并草稿.py <日期> --only "期甲,期乙"`（逗号分隔，顺序=接龙顺序）。
6. **对齐报「p1a: config.proxy 不存在」/「音频缓存绑定的素材与 config.proxy 不一致」**：素材被挪了文件夹，config.json 的 `proxy/original_path/media.path` 与两处音频缓存绑定（`_vad16k.meta.json` 的 `source`、`word_track.json` 的 `audio_cache.source`）全指旧路径。**修法：同步路径，不要重跑 p1a**（重跑=重新 ASR，词轴可能变化，keep.json 全作废）。先用 sha256 核内容未变，再改三处路径+两处绑定。
7. **合并建稿报 SegmentOverlap（配图段）**：VFR 素材上两条时间轴逐段舍入漂移，同句多图一多必叠。`合并草稿.py` 已带合并端钳制；再遇此报错先确认工具带这段逻辑。
8. **放配图触发词唯一性校验必须用拼接后的成片文本**（`"".join(w["w"] ...)`），不能对 rough_segments.json 原文做 count——JSON 里词是逐字 token 存储，多字词会在原文碎片里假命中。
9. **配图改名/换图后删 `配图计划.json`**：mtime 不变时 p4i 不重算 → 删掉工作区里的 `配图计划.json` 强制重算，再跑状态机。p4i 同句多图只保留**触发词最长**的一张；trigger 必须是成片文本的**连续**子串。标准版分发包没有 `配图工厂\`，手工放成品图走 `工序与闸口.md` 第 18 步即可。

Windows 的 `p1a2` 使用 `aligner_win.py` 检查 PyTorch 的 CUDA 兼容性，探测不通过时输出原因并用 CPU 对齐。`p1a_建词轴.py` 没有自动选 CUDA 的入口。`转写_faster_whisper.py` 的 `--device auto` 独立选择 CTranslate2 转写设备，PyTorch 对齐器的回退仅影响对齐阶段。

---

## 3. 幂等与安全

- **分卡闸口只认已审稿。** `"%PY%" "%BASE%\脚本\p3a_断卡草案.py" "<工作目录>"` 生成 `cards.待复核草案.json`。其 `status=pending_semantic_review`，`aspect / aspect_source / max_chars` 记录画幅、依据和单行字宽上限，`cards` 中的关键词留空。命令末加 `--force` 只重建已有草案。逐段复核意群、桥接和关键词后，把确认的段键映射写入 `cards.json`，运行 `核断点.py` 再投影。
- 状态机**重复跑是安全的**：每步按「产物在不在」判断，做完的跳过。删某个 JSON 只会重做该环节之后的部分，不会重新转写。
- 裁决 JSON 是**编辑判断**，机械对齐可以写脚本批量生成，但「删什么留什么」的内容裁决必须基于听感/文本事实，不得编造。
- ⚠ **不要删 `word_track.whisper备份.json`** —— 它是「对齐已完成」的标记，删了会重跑声学对齐，两次对齐叠加会出问题。
- 契约验证命令模板（pwsh）：`[Console]::OutputEncoding=[Text.Encoding]::UTF8; $env:PYTHONUTF8="1"; python -X utf8 <Skill脚本目录>\<契约脚本>.py validate-keep <工作区路径> *>&1 | Out-File -Encoding utf8 运行记录\_输出.txt`（用 `E:/...` 正斜杠路径，跑完 Read 输出文件）。
