#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bootstrap.py 的权重预取子工具（KBCG-FIX-01/03 r2 新增）。

═══ 为什么有这个文件 ═══
r1 的 bootstrap.py 把目录路径拼进单引号 Python 源码字符串传给子进程
（``python -c "… Path(r'{model_root}') …"``）—— 路径含撇号 ``'``（如
``C:\\Users\\O'Brien\\模型``）时，r'…' 字面量被截断，子进程直接 ``SyntaxError``。
r2 起所有路径一律经 **sys.argv** 传入本工具，杜绝字符串拼接进源码。

用法（由 bootstrap.py 调用，也可手动跑）：
    # ASR：与 转写_faster_whisper.fetch_model 同一套逻辑
    prefetch_weights.py --repo large-v3-turbo --download-dir <可写目录> \
        [--read-candidate=<目录>] [--read-candidate=<目录2>] [--offline]

    # 对齐器：与 aligner_win.fetch_snapshot 同一套逻辑
    prefetch_weights.py --kind aligner --repo Qwen/Qwen3-ForcedAligner-0.6B-hf \
        [--download-dir <KBCG_ALIGNER_MODEL_DIR 实体目录>] [--offline]

成功打印 `Fetched: <路径>` / `SNAPSHOT=<路径>`；失败以非零码退出并显式报错
（**无静默失败**：显式 download-dir 不完整时不会静默回落 repo id）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_DEPLOY_DIR = Path(__file__).resolve().parent
_SCRIPTS_WIN = _DEPLOY_DIR.parent / "脚本_win"
for p in (str(_SCRIPTS_WIN),):
    if p not in sys.path:
        sys.path.insert(0, p)

import model_paths  # noqa: E402

# FIX-03 r2：必须在任何 huggingface_hub / transformers / faster_whisper 导入
# 之前注入（Hub 在导入时固化符号链接常量）。本文件顶部只 import 标准库与
# model_paths（纯标准库），下面函数内的延迟导入都在 ensure 之后。
model_paths.ensure_windows_no_symlinks()


def fetch_asr(repo: str, download_dir: Path, read_candidates: list[Path],
              offline: bool) -> Path:
    import 转写_faster_whisper as fw  # noqa: PLC0415  延迟导入（DLL/Hub 顺序已就位）

    return fw.fetch_model(repo, download_dir, offline,
                          read_candidates=read_candidates)


def fetch_aligner(repo: str, download_dir: Path | None,
                  offline: bool = False) -> str:
    import aligner_win  # noqa: PLC0415

    got = aligner_win.fetch_snapshot(repo, download_dir, offline=offline)
    if got is None:
        raise SystemExit(
            f"⛔ 对齐器预拉未就位（repo id：{repo}）。"
            "检查网络 / HF 缓存后重跑 bootstrap；显式指定过 KBCG_ALIGNER_MODEL_DIR "
            "时该错误为硬失败（实体目录不完整，删除后重拉）。"
        )
    return got


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="权重预取（bootstrap 子工具）")
    ap.add_argument("--repo", required=True,
                    help="HF repo id 或 faster-whisper 别名（如 large-v3-turbo）")
    ap.add_argument("--download-dir", type=Path, default=None,
                    help="可写下载目录（ASR：models_root 下的 asr 目录；"
                         "对齐器：KBCG_ALIGNER_MODEL_DIR 实体目录，不给则落 HF 缓存）")
    ap.add_argument("--read-candidate", action="append", type=Path, default=None,
                    help="读取候选目录（可多次；新 models_root 为空时只读检查旧位置）。"
                         "仅 ASR 使用")
    ap.add_argument("--offline", action="store_true", help="只用已下载的权重，不联网")
    ap.add_argument("--kind", choices=("asr", "aligner"), default="asr",
                    help="预取哪一类权重（决定校验口径与回退语义）")
    args = ap.parse_args(argv)

    if args.kind == "aligner":
        print(f"SNAPSHOT={fetch_aligner(args.repo, args.download_dir, offline=args.offline)}")
        return 0
    download_dir = args.download_dir
    if download_dir is None:
        raise SystemExit("⛔ ASR 预取必须显式给 --download-dir（可写下载目录）")
    candidates = args.read_candidate or [download_dir]
    print(f"Fetched: {fetch_asr(args.repo, download_dir, candidates, args.offline)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
