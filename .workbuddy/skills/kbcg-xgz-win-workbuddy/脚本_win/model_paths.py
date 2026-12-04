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
  4. 旧位置 `<skill>/模型/asr/` —— **只读回退**，兼容尚未迁移的老机器

`config.local.json` 的查找顺序：`KBCG_CONFIG_LOCAL` 指定的文件 → 从起始目录
（默认当前工作目录）逐级向上 → 从 skill 目录逐级向上，遇到 `<祖先>/管线设置/config.local.json`
即命中。工作台布局下 skill 位于 `<工作区>/.workbench/modules/kbcg/<sha>/.workbuddy/skills/`，
向上第 6 层就是工作区根，因此不依赖调用方传 cwd。

═══ Windows 与符号链接（FIX-03）═══
Windows 未开开发者模式时 `snapshot_download` 建符号链接会报 `WinError 1314`。
`ensure_windows_no_symlinks()` 在 Windows 上默认注入 `HF_HUB_DISABLE_SYMLINKS=1`，
使 HF 下载直接写实体文件；显式设过的值不覆盖（尊重运维/测试的显式意图）。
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
    """ASR 权重落地目录 + 来源说明。

    - 命令行显式给的路径**就是权重目录本身**（沿用 `--model-root` 老语义，防止
      `X/asr/asr` 这类套娃）；
    - models_root（env / config.local.json）是**根目录**，其下按 `asr/` 分；
    - 都解析不到时返回旧位置 `<skill>/模型/asr`，并在来源里显式标「只读回退」，
      避免被误读成迁移成功。
    """
    if explicit is not None:
        resolved = Path(explicit).expanduser()
        return resolved, f"{resolved}（来源：命令行参数）"

    root, source = resolve_models_root()
    if root is not None:
        return root / ASR_SUBDIR, f"{root / ASR_SUBDIR}（来源：{source}）"
    fallback = legacy_asr_root()
    return fallback, f"{fallback}（来源：旧位置·只读回退，建议配置 models_root 迁出）"


def local_dir_for(model_id: str, base: Path) -> Path:
    """HF repo id → `local_dir` 实体目录名（与 fetch_model 的命名一致）。"""
    return base / model_id.replace("/", "__")


def ensure_windows_no_symlinks() -> bool:
    """Windows 上默认禁用 HF 符号链接（首次下载写实体文件）。返回是否由本次注入。"""
    if os.name != "nt":
        return False
    if os.environ.get("HF_HUB_DISABLE_SYMLINKS"):
        return False
    os.environ["HF_HUB_DISABLE_SYMLINKS"] = "1"
    return True
