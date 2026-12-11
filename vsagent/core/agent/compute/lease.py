from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from vsagent.core import atomic

from . import device

COMPUTE_HOME_ENV = "VSA_COMPUTE_HOME"
DEFAULT_WAIT_S = 600.0
POLL_S = 0.5
OWNER_FILE = "owner.json"


class LeaseError(RuntimeError):
    """GPU 租约拿不到；调用方把整条计算判为失败，不偷偷换设备。"""


@dataclass(frozen=True, slots=True)
class GpuLease:
    gpu_id: int
    path: Path
    purpose: str

    @property
    def env(self) -> dict[str, str]:
        return {"CUDA_VISIBLE_DEVICES": str(self.gpu_id)}

    def release(self) -> None:
        owner = read_owner(self.path)
        if owner and int(owner.get("pid") or 0) not in (0, os.getpid()):
            raise LeaseError(
                f"{self.path} 已经属于进程 {owner.get('pid')}，当前进程不能释放"
            )
        shutil.rmtree(self.path, ignore_errors=True)


def claim_root() -> Path:
    raw = os.environ.get(COMPUTE_HOME_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".vsagent" / "compute"


def claim_path(gpu_id: int) -> Path:
    return claim_root() / f"gpu-{gpu_id}.claim"


def read_owner(path: Path) -> dict:
    try:
        return json.loads((path / OWNER_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        synchronize = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def acquire(
    gpu_id: int,
    *,
    purpose: str,
    timeout: float = DEFAULT_WAIT_S,
    need_mb: int = device.DEFAULT_HEADROOM_MB,
    check_memory: bool = True,
) -> GpuLease:
    if check_memory:
        device.ensure_free(gpu_id, need_mb)
    path = claim_path(gpu_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        try:
            path.mkdir()
        except FileExistsError:
            owner = read_owner(path)
            if owner and not pid_alive(int(owner.get("pid") or 0)):
                shutil.rmtree(path, ignore_errors=True)
                continue
            if not owner:
                try:
                    age = time.time() - path.stat().st_mtime
                except OSError:
                    continue
                if age > 10.0:
                    shutil.rmtree(path, ignore_errors=True)
                    continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                holder = f"进程 {owner.get('pid')}（{owner.get('purpose')}）" if owner else "另一个进程"
                raise LeaseError(
                    f"GPU {gpu_id} 正被{holder}占用，等了 {timeout:g} 秒仍未释放；"
                    f"租约在 {path}"
                )
            await asyncio.sleep(min(POLL_S, remaining))
            continue

        owner = {
            "pid": os.getpid(),
            "purpose": purpose,
            "started_at": time.time(),
            "host": socket.gethostname(),
        }
        atomic.write_text(
            path / OWNER_FILE,
            json.dumps(owner, ensure_ascii=False, indent=2),
            newline="\n",
        )
        return GpuLease(gpu_id=gpu_id, path=path, purpose=purpose)


def stale_claims() -> list[Path]:
    root = claim_root()
    if not root.is_dir():
        return []
    stale: list[Path] = []
    for path in sorted(root.glob("gpu-*.claim")):
        owner = read_owner(path)
        if owner and not pid_alive(int(owner.get("pid") or 0)):
            stale.append(path)
    return stale
