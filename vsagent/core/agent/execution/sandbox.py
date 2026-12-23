"""本机可验证的命令执行隔离。

`bwrap` 可用时把命令放进独立目录与网络命名空间：应用源码、`~/.vsagent` 配置和
其他任务目录被 tmpfs 遮住，只绑定本任务的 inputs/work/outputs/tmp/references。
`bwrap` 不可用时明确返回 `isolated=False`，保留原有审批，不假装已经隔离。

资源限制没有可靠后端时不声称支持；目录、网络、进程生命周期逐项由自检决定。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from vsagent.core.agent.execution.workspace import TaskWorkspace, workspaces_home
from vsagent.core.paths import config_home, project_root


@dataclass(frozen=True)
class SandboxCapabilities:
    backend: str = "none"
    directory: bool = False
    network: bool = False
    process: bool = False
    resources: bool = False
    reason: str = "没有可用的隔离后端"

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "directory": self.directory,
            "network": self.network,
            "process": self.process,
            "resources": self.resources,
            "reason": self.reason,
        }


@lru_cache(maxsize=1)
def probe() -> SandboxCapabilities:
    """运行一次最小自检；配置存在不等于隔离成功。"""
    binary = shutil.which("bwrap")
    if not binary:
        return SandboxCapabilities(reason="没有 bwrap")
    command = [
        binary,
        "--ro-bind", "/", "/",
        "--tmpfs", "/tmp",
        "--unshare-net",
        "--die-with-parent",
        "--new-session",
        "--",
        "/bin/true",
    ]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=3, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return SandboxCapabilities(reason=f"bwrap 自检失败：{type(error).__name__}")
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        return SandboxCapabilities(reason="bwrap 自检失败：" + (detail[-1] if detail else "退出码非零"))
    return SandboxCapabilities(
        backend="bwrap",
        directory=True,
        network=True,
        process=True,
        resources=False,
        reason="bwrap 目录/网络/进程可用；资源限制未实施",
    )


def _under(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _dir_args(base: Path, target: Path) -> list[str]:
    """在 tmpfs 上补齐 target 的父目录，再绑定 target。"""
    args: list[str] = []
    try:
        relative = target.relative_to(base)
    except ValueError:
        return args
    current = base
    for part in relative.parts:
        current = current / part
        args.extend(["--dir", str(current)])
    return args


class Sandbox:
    """一次命令的隔离包装。"""

    def __init__(self, workspace: TaskWorkspace) -> None:
        self.workspace = workspace
        self.capabilities = probe()

    def wrap(self, command: str) -> tuple[list[str], bool, dict[str, Any]]:
        caps = self.capabilities
        if not caps.directory:
            return ["/bin/bash", "-c", command], False, caps.as_dict()
        args = [
            "bwrap",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
        ]
        project = project_root().resolve()
        top = project.parts[1] if len(project.parts) > 1 else ""
        if top and project != Path("/"):
            args.extend(["--tmpfs", f"/{top}"])
        # 配置目录（含其他任务的工作空间）先遮住，再补本任务目录。
        home = config_home().resolve()
        base = workspaces_home()
        anchor = home if _under(self.workspace.root, home) else base
        if anchor.exists() and anchor != Path("/"):
            args.extend(["--tmpfs", str(anchor)])
            args.extend(_dir_args(anchor, self.workspace.root))
            # Only the three writable task directories are writable; the task
            # root (owner.json, inputs.json) and the read-only inputs stay ro.
            args.extend(["--ro-bind", str(self.workspace.root), str(self.workspace.root)])
            args.extend(["--bind", str(self.workspace.work), str(self.workspace.work)])
            args.extend(["--bind", str(self.workspace.outputs), str(self.workspace.outputs)])
            args.extend(["--bind", str(self.workspace.tmp), str(self.workspace.tmp)])
        # 解释器本身只读可用；项目源码仍被遮住。科学脚本需要本机 Python。
        python_prefix = Path(sys.prefix).resolve()
        if python_prefix.exists() and not _under(python_prefix, self.workspace.root):
            args.extend(_dir_args(Path("/"), python_prefix))
            args.extend(["--ro-bind", str(python_prefix), str(python_prefix)])
        for name, path in (
            ("inputs", self.workspace.inputs),
            ("references", self.workspace.references),
        ):
            if not path.exists():
                continue
            if not _under(path, self.workspace.root):
                args.extend(_dir_args(Path("/"), path))
            args.extend(["--ro-bind", str(path), str(path)])
        args.extend(["--chdir", str(self.workspace.work)])
        args.extend(
            [
                "--clearenv",
                "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
                "--setenv", "HOME", str(self.workspace.root),
                "--setenv", "TMPDIR", str(self.workspace.tmp),
                "--setenv", "LANG", "C.UTF-8",
                "--die-with-parent",
                "--new-session",
            ]
        )
        if caps.network:
            args.append("--unshare-net")
        args.extend(["--", "/bin/bash", "-c", command])
        return args, True, caps.as_dict()
