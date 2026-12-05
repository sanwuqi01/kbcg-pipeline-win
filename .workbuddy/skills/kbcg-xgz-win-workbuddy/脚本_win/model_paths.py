#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模型权重落地目录解析（KBCG-FIX-01 / FIX-03）。

═══ 为什么有这个模块 ═══
ASR 权重原本落在 `<skill>/模型/asr/` —— 而工作台把模块按 **commit sha** 分目录缓存
（`.workbench/modules/kbcg/<sha>/`）。每升级一次模块就换一个空目录，1.5 GB 权重
连带丢失，得按本机带宽重下一遍（实测约 1.4 小时）。本模块把「权重落在哪」与
「代码在哪」解耦，命中顺序：

  1. 显式参数 `--model-root`（**权重目录本身**，与老语义一致：调用方给的就是 `…/asr` 这一层）
  2. 环境变量 `KBCG_MODELS_ROOT`（**根目录**，其下按 `asr/` 分）
  3. 工作台 `config.local.json` 的 `models_root`（同上，是根目录，跨模块版本稳定）
  4. 旧位置 `<skill>/模型/asr/` —— r2 语义：**读取候选**（已有完整权重则离线直接
     命中，不重下）兼**无 models_root 时的可写下载目录**（与 r1 之前的落盘行为
     向后兼容；`asr_model_dirs()` 把这两个口径显式分开）

`config.local.json` 的查找顺序：`KBCG_CONFIG_LOCAL` 指定的文件 → 从起始目录
（默认当前工作目录）逐级向上 → 从 skill 目录逐级向上，遇到 `<祖先>/管线设置/config.local.json`
即命中。工作台布局下 skill 位于 `<工作区>/.workbench/modules/kbcg/<sha>/.workbuddy/skills/`，
向上第 6 层就是工作区根，因此不依赖调用方传 cwd。

═══ Windows 与符号链接（FIX-03）═══
Windows 未开开发者模式时 `snapshot_download` 建符号链接会报 `WinError 1314`。
`ensure_windows_no_symlinks()` 在 Windows 上默认注入 `HF_HUB_DISABLE_SYMLINKS=1`，
使 HF 下载直接写实体文件；显式设过的值不覆盖（**包括显式空串 `""`**——真值判断
会把它误改写成 `1`，见 r2）。注意 `huggingface_hub` 在导入时即固化该常量，本函数
必须在任何 Hub/Transformers 导入**之前**调用（转写 / 对齐器 / bootstrap 模块
顶部已就位）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

#: 显式指定 models_root 的环境变量（优先级低于命令行参数，高于 config.local.json）
ENV_MODELS_ROOT = "KBCG_MODELS_ROOT"
#: 显式指定 config.local.json 路径的环境变量；文件不存在时响亮失败，不静默降级
ENV_CONFIG_LOCAL = "KBCG_CONFIG_LOCAL"
ENV_ALIGNER_MODEL_DIR = "KBCG_ALIGNER_MODEL_DIR"
#: CT2 下载过滤白名单（只允许真实必需文件，排除 vocabulary.bak 等杂项；
#: 其中 preprocessor_config.json 仅 large-v3 / turbo 等 128-mel 模型必需，见 incomplete_asr_files）。
ASR_REQUIRED_PATTERNS = [
    "config.json", "model.bin", "tokenizer.json",
    "vocabulary.json", "vocabulary.txt", "preprocessor_config.json",
]
_ASR_CORE_FILES = ("config.json", "model.bin", "tokenizer.json")
_ASR_VOCAB_FILES = ("vocabulary.json", "vocabulary.txt")
#: 工作台部署契约里 models_root 下的 ASR 子目录名
ASR_SUBDIR = "asr"
#: 工作台 config.local.json 的相对位置
CONFIG_RELATIVE = Path("管线设置") / "config.local.json"


def eprint(*args) -> None:
    print(*args, file=sys.stderr, flush=True)


def skill_root() -> Path:
    """当前 skill 包根目录（本文件所在 脚本_win 的上一级）。"""
    return Path(__file__).resolve().parent.parent


def legacy_asr_root() -> Path:
    """旧位置：skill 包内的 模型/asr（升级模块即换目录，只作只读回退）。"""
    return skill_root() / "模型" / ASR_SUBDIR


def models_root_from_config(config_path: Path) -> str | None:
    """从 config.local.json 读 models_root；读不出或字段缺失返回 None。"""
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        eprint(f"⚠ 读不了 {config_path}（{type(exc).__name__}: {exc}），按未配置处理")
        return None
    if not isinstance(data, dict):
        eprint(f"⚠ {config_path} 顶层不是对象，按未配置处理")
        return None
    raw = data.get("models_root")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _ancestors(start: Path) -> list[Path]:
    start = start.expanduser().resolve()
    return [start, *start.parents]


def find_config_local(start: Path | None = None) -> Path | None:
    """定位工作台 config.local.json：env → 起始目录向上 → skill 目录向上。"""
    explicit = os.environ.get(ENV_CONFIG_LOCAL)
    if explicit and explicit.strip():
        path = Path(explicit.strip()).expanduser()
        if not path.is_file():
            raise SystemExit(f"⛔ {ENV_CONFIG_LOCAL} 指向的文件不存在: {path}")
        return path.resolve()

    bases = [start] if start is not None else [Path.cwd()]
    bases.append(skill_root())
    seen: set[Path] = set()
    for base in bases:
        for ancestor in _ancestors(base):
            if ancestor in seen:
                continue
            seen.add(ancestor)
            candidate = ancestor / CONFIG_RELATIVE
            if candidate.is_file():
                return candidate.resolve()
    return None


def resolve_models_root(explicit=None, start: Path | None = None) -> tuple[Path | None, str]:
    """返回 (models_root, 来源说明)。解析不到时返回 (None, "")，由调用方走旧位置回退。"""
    if explicit is not None:
        return Path(explicit).expanduser(), "命令行参数指定"

    env_value = os.environ.get(ENV_MODELS_ROOT)
    if env_value and env_value.strip():
        return Path(env_value.strip()).expanduser(), f"环境变量 {ENV_MODELS_ROOT}"

    config_path = find_config_local(start)
    if config_path is not None:
        configured = models_root_from_config(config_path)
        if configured:
            return Path(configured).expanduser(), f"{config_path} 的 models_root"
    return None, ""


def asr_model_root(explicit=None, start: Path | None = None) -> tuple[Path, str]:
    """ASR 权重**读取**候选目录 + 来源说明（KBCG-FIX-01 r2 语义）。

    - 命令行显式给的路径**就是权重目录本身**（沿用 `--model-root` 老语义，防止
      `X/asr/asr` 这类套娃）；
    - models_root（env / config.local.json）是**根目录**，其下按 `asr/` 分；
    - 都解析不到时返回旧位置 `<skill>/模型/asr`，并在来源里显式标「只读回退」，
      避免被误读成迁移成功。

    ⚠ 本函数只解决「读的时候先看哪」：命中 models_root 时直接返回；models_root
    为空目录时**由 readable_asr_root() / asr_read_candidates() 负责回退检查旧位置
    是否有完整权重**，本函数不代劳（r1 缺口：调用方把本函数返回值直接当
    `local_dir` 写，导致「只读回退」目录被下载器写脏）。
    """
    if explicit is not None:
        resolved = Path(explicit).expanduser()
        return resolved, f"{resolved}（来源：命令行参数）"

    root, source = resolve_models_root()
    if root is not None:
        return root / ASR_SUBDIR, f"{root / ASR_SUBDIR}（来源：{source}）"
    fallback = legacy_asr_root()
    return fallback, f"{fallback}（来源：旧位置·只读回退，建议配置 models_root 迁出）"


def asr_model_dirs(explicit=None, start: Path | None = None) -> tuple[Path, list[Path], str]:
    """返回 (可写下载目录, 读取候选列表, 来源说明)——读取与下载两个口径分开（KBCG-FIX-01 r2）。

    读取候选顺序（`fetch_model` 按序找**完整权重**，先命中先用）：
      1. 新 `models_root/asr`（env / config.local.json / 显式参数）；
      2. 旧 `<skill>/模型/asr` —— 只读检查：已有完整权重就**直接读它**（离线
         `HF_HUB_OFFLINE=1` 下不再被迫重下 1.5 GB），没有才放弃。

    可写下载目录（下载器唯一的 `local_dir` 落点）：
      - 显式给了 models_root / `--model-root` → 该目录（用户明确指定，可写）；
      - 否则 → 旧位置 `<skill>/模型/asr`（向后兼容：r1 之前就是这么落的，
        老机器的既有权重继续在这里被命中；但**文案如实标明**，不再自称只读回退
        却又写脏它）。

    与 r1 的关键差异：解析到 models_root 时**不再**「新目录为空就死磕新目录」；
    旧目录有完整权重则读取回退到旧目录（避免已有离线权重的机器启动失败/重下）。
    """
    if explicit is not None:
        resolved = Path(explicit).expanduser()
        return resolved, [resolved], f"{resolved}（来源：命令行参数）"

    root, source = resolve_models_root()
    if root is not None:
        new_dir = root / ASR_SUBDIR
        candidates = [new_dir, legacy_asr_root()]     # 新目录为空时只读检查旧目录
        return new_dir, candidates, f"{new_dir}（来源：{source}）"
    fallback = legacy_asr_root()
    return fallback, [fallback, legacy_asr_root()], \
        f"{fallback}（来源：无 models_root，沿用旧位置·既读也写，建议配置迁出）"


def requires_preprocessor_config(model_id: str | None) -> bool:
    """large-v3 / turbo（128-mel）需要 preprocessor_config.json；small 等 80-mel 模型官方不含该文件。"""
    if model_id is None:
        return True
    lowered = model_id.lower()
    return "large-v3" in lowered or "turbo" in lowered


def incomplete_asr_files(directory: Path, model_id: str | None = None) -> list[str]:
    """列出缺失或为空的 ASR 必需文件。空列表表示权重已就位。"""
    missing: list[str] = []
    for name in _ASR_CORE_FILES:
        path = directory / name
        if not path.is_file() or path.stat().st_size == 0:
            missing.append(name)

    # CTranslate2 优先读取 vocabulary.json，不存在才回退 vocabulary.txt（不认 vocabulary.bak）。
    # 若空的 vocabulary.json 与非空 vocabulary.txt 共存，CTranslate2 会直接对空 JSON 报错。
    vocab_json = directory / "vocabulary.json"
    vocab_txt = directory / "vocabulary.txt"
    if vocab_json.is_file():
        if vocab_json.stat().st_size == 0:
            missing.append("vocabulary.json")
    elif vocab_txt.is_file():
        if vocab_txt.stat().st_size == 0:
            missing.append("vocabulary.txt")
    else:
        missing.append("vocabulary.json|vocabulary.txt")

    preproc = directory / "preprocessor_config.json"
    if requires_preprocessor_config(model_id):
        if not preproc.is_file() or preproc.stat().st_size == 0:
            missing.append("preprocessor_config.json")
    elif preproc.is_file() and preproc.stat().st_size == 0:
        missing.append("preprocessor_config.json")

    return missing


def is_complete_asr_dir(directory: Path, model_id: str | None = None) -> bool:
    return not incomplete_asr_files(directory, model_id=model_id)


def first_complete_model_dir(model_id: str, candidates: list[Path]) -> Path | None:
    """按读取顺序返回首个完整的 ASR 权重目录。"""
    for base in candidates:
        dest = local_dir_for(model_id, base)
        if is_complete_asr_dir(dest, model_id=model_id):
            return dest
    return None


def local_dir_for(model_id: str, base: Path) -> Path:
    """HF repo id → `local_dir` 实体目录名（与 fetch_model 的命名一致）。"""
    return base / model_id.replace("/", "__")


def resolve_aligner_model_dir() -> Path | None:
    """解析对齐器实体目录。相对路径提示后忽略，与未设置时一样使用 HF 缓存。"""
    raw = os.environ.get(ENV_ALIGNER_MODEL_DIR, "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        eprint(f"⚠ {ENV_ALIGNER_MODEL_DIR} 必须是绝对路径，已忽略：{raw}")
        return None
    return path


def ensure_windows_no_symlinks() -> bool:
    """Windows 上默认禁用 HF 符号链接（首次下载写实体文件）。返回是否由本次注入。

    显式设过则不覆盖 —— **包括显式空串 `""`**（r2：`huggingface_hub` 1.31.0 对
    空串同样按「用户显式关闭禁用」处理，且真值判断会把 `""` 误改写为 `1`）。
    必须在任何 `huggingface_hub` / `transformers` 导入**之前**调用：Hub 在模块
    导入时即固化符号链接常量，事后设置无效。
    """
    if os.name != "nt":
        return False
    if "HF_HUB_DISABLE_SYMLINKS" in os.environ:
        return False
    os.environ["HF_HUB_DISABLE_SYMLINKS"] = "1"
    return True
