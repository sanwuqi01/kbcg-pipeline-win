#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Qwen3-ForcedAligner 的 Windows / PyTorch 适配器（D2 产物）。

═══ 为什么有这个文件 ═══
macOS 侧 `脚本/p1a2_对齐词轴.py:312` 直接 `from mlx_qwen3_asr import ForcedAligner`。
`mlx-qwen3-asr` 是 Apple Silicon 专属（Metal GPU required，PyPI 上无 Windows 轮子），
Windows 无法安装。但 Qwen3-ForcedAligner-0.6B 有**官方 PyTorch/Transformers 实现**
（`Qwen/Qwen3-ForcedAligner-0.6B-hf`，随 transformers 5.x 发布），同样的权重、
非自回归单次前向。本文件把官方实现包成与 mlx 版**逐字段同签名**的适配器，
使 p1a2 只需换 import、不动任何对齐逻辑。

═══ 对外契约（与 mlx_qwen3_asr.ForcedAligner.align 一致，p1a2 依赖此签名）═══
    aws = aligner.align(seg, ' '.join(text), 'Chinese')
    for aw in aws:
        aw.text          # str，必须是**单个字符**（p1a2 会断言拒绝多字符单元）
        aw.start_time    # float，秒（相对 seg 起点的偏移）
        aw.end_time      # float，秒

- seg：np.ndarray，float32、16 kHz 单声道，值域 [-1, 1]（与 p1a2 的
  `AUDIO[int(lo*SR):int(hi*SR)]` 同型）。
- text：调用方已按字符加空格（`' '.join(text)`），强制逐字产生真实时间戳。
- 返回的时间是**相对 seg 起点**的偏移；调用方自己加 `lo`。绝不返回绝对时间。

═══ 为什么不能「多字符单元线性均摊」═══
p1a2 对多字符单元是硬断言失败（`禁止线性均摊`）——对齐器内部的字级边界必须真实存在。
Qwen 对 CJK 天然逐字 tokenize；调用方显式加空格后各语种字符都各自产生时间戳。
本适配器只做结构转换，**不做任何插值/均摊**。

═══ 运行开关（Windows 运维）═══
- `KBCG_ALIGNER_DEVICE=cpu`：跳过全部 CUDA 探测，直接 CPU（对齐在 CPU 实测约 12s/88s 片段，
  GPU 提速有限，而 torch cu126 构建在 sm_120 上必然回退）。不设置则维持 KBCG-01 自动探测。
- `KBCG_ALIGNER_MODEL_DIR=<绝对路径>`：首次下载改为 `snapshot_download(local_dir=…)`
  实体复制到该目录，不碰 HF 缓存、不建符号链接；不设置则沿用 HF 缓存（老机器零变化）。
  r2：显式指定该目录时，下载失败或下载后关键文件缺失/0 字节会**明确报错**，
  不再静默回落 repo ID 缓存（无静默失败红线）。
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:      # 被 p1a2 / 测试按文件路径 import 时也能找到同目录模块
    sys.path.insert(0, str(_HERE))
import model_paths  # noqa: E402

# FIX-03 r2：huggingface_hub 1.31.0 在**导入时**即固化符号链接常量（transformers
# 也会连带导入 Hub），事后设置无效。本模块的导入链里 transformers / Hub 都可能被
# 触发（`from transformers import AutoModelForTokenClassification` 等），所以必须在
# 模块顶部、任何 transformers / huggingface_hub 导入之前就位。
model_paths.ensure_windows_no_symlinks()

DEFAULT_MODEL_ID = "Qwen/Qwen3-ForcedAligner-0.6B-hf"

#: 强制对齐走 CPU 的开关（KBCG-FIX-02）：设 `cpu` 即跳过全部 CUDA 探测。
#: 未设置时保持 KBCG-01 自动探测 + 单行回退。只在调用方未显式指定 device 时生效。
ENV_DEVICE = "KBCG_ALIGNER_DEVICE"
#: 首次下载落地目录（KBCG-FIX-03）：设为绝对路径即按 local_dir 实体复制，
#: 不用 HF 缓存与符号链接。不设则沿用 HF 缓存（老机器零变化）。
ENV_MODEL_DIR = model_paths.ENV_ALIGNER_MODEL_DIR

# 判断"本地快照可用"必须存在的文件。缺任何一个都算不完整，宁可联网重取。
# 2026-09-14 实测：本机 HF 缓存里 snapshot 是**实体文件**（Windows 上
# symlink 缓存修过一次），1.83GB 的 model.safetensors 完整存在。
_REQUIRED_SNAPSHOT_FILES = (
    "config.json",
    "model.safetensors",
    "tokenizer.json",
    "processor_config.json",
)


def _hub_cache_root() -> Path:
    """与 huggingface_hub 同口径解析缓存根，不依赖其内部 API。"""
    for name in ("HUGGINGFACE_HUB_CACHE", "HF_HUB_CACHE"):
        override = os.environ.get(name)
        if override:
            return Path(override)
    home = os.environ.get("HF_HOME")
    if home:
        return Path(home) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def local_snapshot(model_id: str) -> str | None:
    """返回 HF 缓存里该模型的**完整**本地快照路径；没有就返回 None。

    为什么需要这个：`from_pretrained(model_id)` 即使权重已在本地，也会先向
    Hub 发请求做元数据/模板检查。本机走代理时该请求会 502，整条对齐直接崩，
    而模型其实完好——把"能不能跑"绑在了"当前网络通不通"上。这里改成
    离线优先：本地有完整快照就用本地路径，彻底不发网络请求。
    """
    repo = _hub_cache_root() / ("models--" + model_id.replace("/", "--"))
    snapshots = repo / "snapshots"
    if not snapshots.is_dir():
        return None
    for snap in sorted(
        (p for p in snapshots.iterdir() if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        if all(
            (snap / name).is_file() and (snap / name).stat().st_size > 0
            for name in _REQUIRED_SNAPSHOT_FILES
        ):
            return str(snap)
    return None


def _snapshot_complete(path: Path) -> bool:
    """实体目录/快照目录是否含全部必需文件且非 0 字节。"""
    try:
        return all(
            (path / name).is_file() and (path / name).stat().st_size > 0
            for name in _REQUIRED_SNAPSHOT_FILES
        )
    except OSError:
        return False


def fetch_snapshot(model_id: str, local_dir: Path | None = None,
                   *, offline: bool = False) -> str | None:
    """首次下载对齐器权重（KBCG-FIX-03 r2）。

    Windows 未开开发者模式时 `snapshot_download` 建符号链接会报 `WinError 1314`，
    故默认注入 `HF_HUB_DISABLE_SYMLINKS=1`（已显式设置过——**包括空串**——则不
    覆盖；模块顶部已保证在任何 Hub/Transformers 导入之前生效）。给了 `local_dir`
    就走实体复制（不碰 HF 缓存），否则仍按原行为落 HF 缓存，老机器零变化。
    `offline=True` 时严格只读本地（`local_files_only=True`），不联网。

    r2 失败语义（无静默失败红线）：
    - **显式给了 local_dir**：下载抛异常、或下载后关键文件缺失/0 字节 →
      `raise RuntimeError`（明确报错），**绝不**静默返回 None 改走 repo ID 缓存
      ——用户显式指定的落点不可用时，静默换地方会让人以为权重在自己指定的目录。
    - **未给 local_dir**（走 HF 缓存的老路径）：下载失败仍返回 None、由调用方
      沿用「直接把 repo id 交给 from_pretrained」的原路径，保持 r1 语义
      （老机器零变化）。
    """
    model_paths.ensure_windows_no_symlinks()
    if local_dir is not None and _snapshot_complete(local_dir):
        return str(local_dir)
    if local_dir is None and offline:
        hit = local_snapshot(model_id)
        if hit is not None:
            return hit
    try:
        from huggingface_hub import snapshot_download

        if local_dir is not None:
            print(f"下载对齐器权重 {model_id} → {local_dir}（实体复制，不走符号链接）")
            snapshot_download(
                repo_id=model_id,
                local_dir=str(local_dir),
                local_files_only=offline,
            )
            if not _snapshot_complete(local_dir):
                missing = [name for name in _REQUIRED_SNAPSHOT_FILES
                           if not ((local_dir / name).is_file()
                                   and (local_dir / name).stat().st_size > 0)]
                raise RuntimeError(
                    f"⛔ {ENV_MODEL_DIR} 实体目录下载后不完整（缺 {missing}）："
                    f"{local_dir}\n"
                    "   删除该目录后重跑；不要相信「下载完成」的旧目录。"
                )
            return str(local_dir)
        snapshot_download(repo_id=model_id, local_files_only=offline)
        return local_snapshot(model_id)
    except Exception as exc:  # noqa: BLE001
        if local_dir is not None:
            raise RuntimeError(
                f"⛔ 对齐器权重下载到实体目录失败（{type(exc).__name__}: {exc}）："
                f"{local_dir}\n"
                "   显式指定的 KBCG_ALIGNER_MODEL_DIR 不可用时按契约硬失败，"
                "不静默改走 HF 缓存。"
            ) from exc
        if offline:
            print(f"⚠ 离线模式未在本地 HF 缓存找到对齐器权重（{type(exc).__name__}: {exc}）",
                  file=sys.stderr)
        else:
            print(f"⚠ 对齐器权重下载未完成（{type(exc).__name__}: {exc}），"
                  f"回退到直接按 repo id 加载", file=sys.stderr)
        return None


def _env_device(default: str | None) -> str | None:
    """读 `KBCG_ALIGNER_DEVICE`：`cpu` 即钉死 CPU；其他值不猜，按自动探测处理。

    调用方显式传了 device 就原样返回 —— 代码里写死的意图永远压过环境变量。
    """
    if default is not None:
        return default
    raw = os.environ.get(ENV_DEVICE)
    if raw is None or not raw.strip():
        return default
    value = raw.strip()
    if value.lower() == "cpu":
        return "cpu"
    print(f"⚠ {ENV_DEVICE}={value} 不受支持（当前只接受 cpu），按自动探测处理",
          file=sys.stderr)
    return default


@dataclass
class AlignedUnit:
    """单个对齐单元。字段名与 mlx_qwen3_asr 返回对象保持一致。"""

    text: str
    start_time: float
    end_time: float

    def __repr__(self) -> str:  # 便于 spike 打印
        return f"AlignedUnit({self.text!r}, {self.start_time:.3f}, {self.end_time:.3f})"


def _field(item, name):
    """兼容 decode_forced_alignment 返回 dict 或 dataclass 两种形态。"""
    if isinstance(item, dict):
        return item[name]
    return getattr(item, name)


def _select_device(torch, requested: str | None) -> tuple[str, bool, str]:
    """在加载权重前验证当前 PyTorch 构建确实能执行 GPU kernel。"""
    if requested is not None:
        if not requested.startswith("cuda"):
            return requested, False, ""
        if not re.fullmatch(r"cuda(?::\d+)?", requested):
            raise ValueError(f"无效的 CUDA 设备：{requested}")
    index = int(requested.split(":", 1)[1]) if requested and ":" in requested else None

    name, capability = "unknown", "unknown"

    def device_info() -> str:
        return f"device={' '.join(name.split())} · capability={capability}"

    def fallback(reason: str) -> tuple[str, bool, str]:
        # CUDA 异常文本可能换行；每次回退只输出一行，便于运行日志检索。
        print(f"⚠ CUDA 回退 CPU：{device_info()} · reason={' '.join(reason.split())}")
        return "cpu", True, device_info()

    stage = "CUDA 环境检查"
    try:
        available = torch.cuda.is_available()
    except (RuntimeError, OSError) as exc:
        return fallback(f"CUDA 可用性检测失败：{type(exc).__name__}: {exc}")
    if not available:
        return fallback("CUDA 不可用")
    try:
        if index is None:
            index = torch.cuda.current_device()
        name = torch.cuda.get_device_name(index)
        major, minor = torch.cuda.get_device_capability(index)
        capability = f"sm_{major}{minor}"
        build_archs = torch.cuda.get_arch_list()
        archs = [int(match.group(1)) for arch in build_archs
                 if (match := re.fullmatch(r"sm_(\d+)", arch))]
        ptx_archs = [int(match.group(1)) for arch in build_archs
                     if (match := re.fullmatch(r"compute_(\d+)", arch))]
        if archs and major > max(archs) // 10 and not any(
            ptx <= major * 10 + minor for ptx in ptx_archs
        ):
            return fallback(f"PyTorch 构建最高支持 sm_{max(archs)}，无可用 PTX")
        device = f"cuda:{index}"
        stage = "CUDA kernel 冒烟"
        probe = torch.ones(1, device=device) * 2
        torch.cuda.synchronize(index)
        del probe
        return device, False, device_info()
    except (RuntimeError, OSError) as exc:
        return fallback(f"{stage}失败：{type(exc).__name__}: {exc}")


def _cuda_kernel_incompatible(exc: Exception) -> bool:
    """只识别 CUDA 架构/kernel 不兼容，避免掩盖 OOM 或模型自身错误。"""
    if not isinstance(exc, (RuntimeError, OSError)) and type(exc).__name__ != "AcceleratorError":
        return False
    message = str(exc).lower()
    return any(marker in message for marker in (
        "no kernel image", "invalid device function", "cudaerrorinvaliddevicefunction",
        "unsupported gpu architecture", "unsupported cuda architecture",
        "cublas_status_arch_mismatch", "kernel image is invalid",
        "not compiled for this gpu", "not compiled with cuda enabled",
    ))


class Qwen3ForcedAligner:
    """官方 PyTorch Qwen3-ForcedAligner 的 mlx 同签名封装。

    模型按需惰性加载（首次 align 时），避免仅 import 就吃掉几 GB 内存。
    """

    def __init__(
        self,
        model_id: str = DEFAULT_MODEL_ID,
        device: str | None = None,
        dtype=None,
    ) -> None:
        self.model_id = model_id
        # KBCG-FIX-02：env 只在调用方没显式指定 device 时生效，显式参数永远优先。
        self._device = _env_device(device)
        self._device_pinned_by_env = device is None and self._device == "cpu"
        self._dtype = dtype
        self._processor = None
        self._model = None
        self._source = None

    def _fallback_to_cpu(self, torch, reason: str, stage: str) -> None:
        """丢弃 CUDA 模型，以 CPU float32 从原始权重重新构造。"""
        print(f"⚠ CUDA 回退 CPU：stage={stage} · {self._cuda_info} · reason={' '.join(reason.split())}")
        self._model = None
        self._device = "cpu"
        self._dtype = torch.float32
        self._load_model()

    def _load_model(self) -> None:
        """每次从原始权重创建模型；失败后不保留半加载实例。"""
        from transformers import AutoModelForTokenClassification

        model = AutoModelForTokenClassification.from_pretrained(
            self._source, dtype=self._dtype
        )
        model = model.to(self._device)
        model.eval()
        self._model = model

    # ---- 惰性加载 ----
    def _ensure_loaded(self):
        if self._model is not None:
            return
        import torch
        from transformers import AutoProcessor

        self._device, cuda_fallback, self._cuda_info = _select_device(torch, self._device)
        if self._device_pinned_by_env:
            # 单行说明，便于运行日志检索：这不是「回退」，是运维显式钉死的选择。
            print(f"对齐器设备：CPU（{ENV_DEVICE}=cpu，已跳过 CUDA 探测）")
        if cuda_fallback:
            # CUDA 请求回退后，不能继续沿用 CUDA 的半精度配置。
            self._dtype = torch.float32
        if self._dtype is None:
            # CPU 上 float32 数值最忠实且最快；CUDA 上按**算力**选半精度：
            #   bfloat16 需 Ampere（SM 8.0）及以上才有原生支持。
            #   Turing/Volta（本机 GTX 1650 = SM 7.5）跑 bf16 会退化成模拟路径，
            #   又慢又可能失真 → 这些卡必须用 float16。
            if self._device == "cpu":
                self._dtype = torch.float32
            else:
                major, _minor = torch.cuda.get_device_capability(
                    int(self._device.split(":", 1)[1]) if self._device.startswith("cuda:") else 0
                )
                self._dtype = torch.bfloat16 if major >= 8 else torch.float16

        # 离线优先：若显式配置了 KBCG_ALIGNER_MODEL_DIR 且实体目录已完整就位，
        # 优先使用该实体目录（与 bootstrap 预拉落点一致，不被旧 HF 快照抢占）；
        # 否则再检查旧 HF 缓存快照。
        mirror = model_paths.resolve_aligner_model_dir()
        if mirror is not None and _snapshot_complete(mirror):
            source = str(mirror)
        else:
            source = local_snapshot(self.model_id)
        if source is None:
            if os.environ.get("HF_HUB_OFFLINE") == "1":
                raise RuntimeError(
                    f"HF_HUB_OFFLINE=1，但本地缓存里没有 {self.model_id} 的完整快照；"
                    "请先联网下载一次权重"
                )
            print(f"⚠ 本地没有 {self.model_id} 的完整快照，将从 HuggingFace 下载")
            source = fetch_snapshot(self.model_id, mirror) or self.model_id
        else:
            print(f"对齐器权重（本地快照，不联网）: {source}")

        self._source = source
        self._processor = AutoProcessor.from_pretrained(source)
        try:
            self._load_model()
        except Exception as exc:
            if not self._device.startswith("cuda") or not _cuda_kernel_incompatible(exc):
                raise
            reason = f"{type(exc).__name__}: {exc}"
        else:
            reason = None
        if reason is not None:
            # 离开异常处理块，释放 traceback 持有的半加载模型后再读权重。
            self._fallback_to_cpu(torch, reason, "模型加载")

        sr = getattr(
            getattr(self._processor, "feature_extractor", None), "sampling_rate", None
        )
        self.sampling_rate = int(sr) if sr else 16000

    @property
    def device(self) -> str:
        self._ensure_loaded()
        return self._device

    # ---- 主入口：与 mlx 版同签名 ----
    def align(self, audio, text: str, language: str = "Chinese") -> list[AlignedUnit]:
        """对齐一段音频与文本，返回逐单元时间。

        audio：np.ndarray(float32, 采样率见 self.sampling_rate)，或文件路径。
        """
        self._ensure_loaded()
        import torch

        if isinstance(audio, np.ndarray):
            audio = np.ascontiguousarray(audio.astype(np.float32))

        def run_alignment():
            inputs, word_lists = self._processor.prepare_forced_aligner_inputs(
                audio=audio, transcript=text, language=language
            )
            inputs = inputs.to(self._device, self._dtype)
            with torch.inference_mode():
                outputs = self._model(**inputs)
            decoded = self._processor.decode_forced_alignment(
                logits=outputs.logits,
                input_ids=inputs["input_ids"],
                word_lists=word_lists,
                timestamp_token_id=self._model.config.timestamp_token_id,
            )
            rows = decoded[0] if isinstance(decoded, (list, tuple)) else decoded
            return [
                AlignedUnit(
                    text=str(_field(row, "text")),
                    start_time=float(_field(row, "start_time")),
                    end_time=float(_field(row, "end_time")),
                )
                for row in rows
            ]

        try:
            return run_alignment()
        except Exception as exc:
            if not self._device.startswith("cuda") or not _cuda_kernel_incompatible(exc):
                raise
            reason = f"{type(exc).__name__}: {exc}"
        self._fallback_to_cpu(torch, reason, "对齐")
        return run_alignment()


if __name__ == "__main__":
    # 自检：仅验证模型能加载，不做对齐。
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    model_paths.ensure_windows_no_symlinks()
    al = Qwen3ForcedAligner()
    al._ensure_loaded()
    print(f"model   : {al.model_id}")
    print(f"device  : {al.device}")
    print(f"dtype   : {al._dtype}")
    print(f"sr      : {al.sampling_rate}")
