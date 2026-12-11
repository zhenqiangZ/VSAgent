from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass

DEFAULT_GPU_ID = 0
DEFAULT_HEADROOM_MB = 4096
SMI_ENV = "VSA_NVIDIA_SMI"


class DeviceError(RuntimeError):
    """设备不可用；工具层把它翻译成 `ToolResult(failed=True)`。"""


@dataclass(frozen=True, slots=True)
class GpuInfo:
    index: int
    name: str
    memory_total_mb: int
    memory_free_mb: int


def smi_command() -> str:
    return os.environ.get(SMI_ENV, "").strip() or "nvidia-smi"


def list_gpus() -> list[GpuInfo]:
    query = "index,name,memory.total,memory.free"
    try:
        completed = subprocess.run(
            [smi_command(), f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []
    devices: list[GpuInfo] = []
    for line in completed.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            devices.append(
                GpuInfo(
                    index=int(parts[0]),
                    name=parts[1],
                    memory_total_mb=int(parts[2]),
                    memory_free_mb=int(parts[3]),
                )
            )
        except ValueError:
            continue
    return devices


def gpu_info(gpu_id: int) -> GpuInfo:
    for item in list_gpus():
        if item.index == gpu_id:
            return item
    raise DeviceError(f"找不到 GPU {gpu_id}；用 nvidia-smi 看清可用设备")


def ensure_free(gpu_id: int, need_mb: int = DEFAULT_HEADROOM_MB) -> GpuInfo:
    info = gpu_info(gpu_id)
    if info.memory_free_mb < need_mb:
        raise DeviceError(
            f"GPU {gpu_id} 只剩 {info.memory_free_mb} MiB 空闲，"
            f"低于 {need_mb} MiB 余量；先等别的任务结束或换一张卡"
        )
    return info


def resolve_device(requested: str, gpu_id: int = DEFAULT_GPU_ID) -> str:
    """把 auto 解析成 cpu 或 cuda；显式 cuda 不可用时报错，不静默退回 CPU。"""
    device = requested.strip().lower()
    if device not in ("auto", "cpu", "cuda"):
        raise DeviceError(f"device 只能是 auto / cpu / cuda，收到 {requested!r}")
    if device == "cpu":
        return "cpu"
    devices = list_gpus()
    if device == "auto":
        return "cuda" if devices else "cpu"
    if not devices:
        raise DeviceError("指定了 cuda，但 nvidia-smi 没列出可用 GPU")
    if not any(item.index == gpu_id for item in devices):
        raise DeviceError(f"指定了 cuda，但找不到 GPU {gpu_id}")
    return "cuda"
