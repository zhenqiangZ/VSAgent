"""最小可验证的命令执行隔离。

`bwrap` 可用时命令只看到独立根、运行时、获准程序、系统共享库与本任务目录：
应用源码、`~/.vsagent` 配置、其他任务和宿主用户目录都不在挂载表里。HOME、缓存、
临时目录独立，工作区只写 work/outputs/tmp；网络与 PID 命名空间分别实测。
`bwrap` 不可用时明确返回 `isolated=False`，保留原有审批，不假装已经隔离。
资源限制没有可靠后端时不声称支持。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from vsagent.core.agent.execution.workspace import TaskWorkspace

SANDBOX_RUNTIME_ROOT = "/opt/vsagent/runtime"
SANDBOX_BASE_ROOT = "/opt/vsagent/base"
_PYVENV_FILES: dict[str, Path] = {}

BASE_EXECUTABLES: tuple[str, ...] = (
    "bash", "sh", "cat", "pwd", "ls", "sleep", "head", "tail", "true",
    "false", "test", "grep", "sed", "cut", "sort", "wc", "mkdir", "rm",
    "cp", "mv", "touch", "env", "dirname", "basename", "find", "xargs",
    "tr", "printf", "readlink",
)
BASE_SYSTEM_LIBRARIES: tuple[str, ...] = (
    "/usr/lib64/ld-linux-x86-64.so.2",
    "/usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
    "/usr/lib/x86_64-linux-gnu/libacl.so.1",
    "/usr/lib/x86_64-linux-gnu/libattr.so.1",
    "/usr/lib/x86_64-linux-gnu/libc.so.6",
    "/usr/lib/x86_64-linux-gnu/libcrypt.so.1",
    "/usr/lib/x86_64-linux-gnu/libdl.so.2",
    "/usr/lib/x86_64-linux-gnu/libgcc_s.so.1",
    "/usr/lib/x86_64-linux-gnu/libm.so.6",
    "/usr/lib/x86_64-linux-gnu/libpcre.so.3",
    "/usr/lib/x86_64-linux-gnu/libpcre2-8.so.0",
    "/usr/lib/x86_64-linux-gnu/libpthread.so.0",
    "/usr/lib/x86_64-linux-gnu/librt.so.1",
    "/usr/lib/x86_64-linux-gnu/libselinux.so.1",
    "/usr/lib/x86_64-linux-gnu/libstdc++.so.6",
    "/usr/lib/x86_64-linux-gnu/libtinfo.so.6",
    "/usr/lib/x86_64-linux-gnu/libutil.so.1",
    "/usr/lib/x86_64-linux-gnu/libz.so.1",
)


@dataclass(frozen=True)
class SandboxCapabilities:
    backend: str = "none"
    directory: bool = False
    network: bool = False
    process: bool = False
    resources: bool = False
    reason: str = "没有可用的隔离后端"
    version: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "version": self.version,
            "directory": self.directory,
            "network": self.network,
            "process": self.process,
            "resources": self.resources,
            "reason": self.reason,
        }


def _sandbox_pyvenv_cfg(manifest: Any) -> Path:
    """Generate a public-path pyvenv.cfg bind source; never exposes host prefix."""
    version = str(getattr(manifest, "python_version", "") or "")
    content = (
        f"home = {SANDBOX_BASE_ROOT}/bin\n"
        "implementation = CPython\n"
        f"version_info = {version}\n"
        "include-system-site-packages = false\n"
    )
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    cached = _PYVENV_FILES.get(digest)
    if cached is not None and cached.is_file() and cached.read_text(encoding="utf-8") == content:
        return cached
    target = Path(tempfile.gettempdir()) / f"vsagent-pyvenv-{digest}.cfg"
    fd, temporary = tempfile.mkstemp(prefix="vsagent-pyvenv-", dir=tempfile.gettempdir())
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(temporary, 0o444)
        os.replace(temporary, target)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return target
    _PYVENV_FILES[digest] = target
    return target


class _Builder:
    """按固定顺序组装 bwrap 参数，重复目录只声明一次。"""

    def __init__(self, bwrap: str) -> None:
        self.args: list[str] = [
            bwrap, "--unshare-pid", "--unshare-net", "--unshare-ipc",
            "--unshare-uts", "--die-with-parent", "--new-session",
            "--tmpfs", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        ]
        self.dirs: set[str] = {"/"}

    def mkdir(self, path: Path | str) -> None:
        absolute = Path(path)
        if not absolute.is_absolute():
            raise ValueError(path)
        current = Path("/")
        for part in absolute.parts[1:]:
            current = current / part
            text = str(current)
            if text not in self.dirs:
                self.dirs.add(text)
                self.args.extend(["--dir", text])

    def symlink(self, source: str, dest: str) -> None:
        self.args.extend(["--symlink", source, dest])

    def bind(self, source: Path | str, dest: Path | str, *, ro: bool) -> bool:
        src, dst = Path(source), Path(dest)
        if not src.exists():
            return False
        if dst not in {Path("/"), Path("/usr"), Path("/usr/bin"), Path("/usr/lib"), Path("/usr/lib64")}:
            self.mkdir(dst if src.is_dir() else dst.parent)
        self.args.extend(["--ro-bind" if ro else "--bind", str(src), str(dst)])
        return True

    def mount_tmpfs(self, dest: Path | str) -> None:
        path = Path(dest)
        self.mkdir(path.parent)
        self.args.extend(["--tmpfs", str(path)])


def _system_libs_for_probe() -> list[Path]:
    return [Path(item) for item in BASE_SYSTEM_LIBRARIES if Path(item).exists()]


def _base_probe_argv(bwrap: str, probe_dir: Path) -> list[str]:
    builder = _Builder(bwrap)
    for folder in ("/usr", "/usr/bin", "/usr/lib", "/usr/lib64", "/usr/lib/x86_64-linux-gnu"):
        builder.mkdir(folder)
    builder.symlink("usr/bin", "/bin")
    builder.symlink("usr/lib", "/lib")
    builder.symlink("usr/lib64", "/lib64")
    for lib in _system_libs_for_probe():
        builder.bind(lib, lib, ro=True)
    for name in ("bash", "readlink"):
        src = Path("/usr/bin") / name
        if src.exists():
            builder.bind(src.resolve(), Path("/usr/bin") / name, ro=True)
    builder.mkdir("/probe")
    builder.bind(probe_dir / "visible.txt", "/probe/visible.txt", ro=True)
    script = (
        "printf 'PIDNS=%s\\n' \"$(readlink /proc/self/ns/pid)\"; "
        "printf 'NETNS=%s\\n' \"$(readlink /proc/self/ns/net)\"; "
        "[[ -r /probe/visible.txt ]] && echo VISIBLE_OK; "
        "[[ -e /probe/secret.txt ]] && echo SECRET_SEEN || echo SECRET_BLOCKED; "
        "printf x > /probe/visible.txt 2>/dev/null && echo WRITE_ALLOWED || echo READONLY"
    )
    builder.args.extend([
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/home/worker",
        "--setenv", "LANG", "C",
        "--setenv", "PYTHONUTF8", "1",
        "--", "/bin/bash", "-c", script,
    ])
    return builder.args


@lru_cache(maxsize=1)
def probe() -> SandboxCapabilities:
    """在同一用户下做一次最小挂载、命名空间与只读挂载自检。"""
    binary = shutil.which("bwrap")
    if not binary:
        return SandboxCapabilities(reason="没有 bwrap")
    version = ""
    try:
        raw_version = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=3, check=False
        )
        version = (raw_version.stdout or raw_version.stderr or "").strip().split()[-1]
    except (OSError, subprocess.TimeoutExpired, IndexError):
        version = ""
    temp = Path(tempfile.mkdtemp(prefix="vsagent-bwrap-probe-"))
    try:
        (temp / "visible.txt").write_text("VISIBLE\n", encoding="utf-8")
        (temp / "secret.txt").write_text("SECRET\n", encoding="utf-8")
        done = subprocess.run(
            _base_probe_argv(binary, temp),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            start_new_session=True,
        )
        output = done.stdout or ""
        pidns = next((line.split("=", 1)[1] for line in output.splitlines() if line.startswith("PIDNS=")), "")
        netns = next((line.split("=", 1)[1] for line in output.splitlines() if line.startswith("NETNS=")), "")
        host_pidns = os.readlink("/proc/self/ns/pid")
        host_netns = os.readlink("/proc/self/ns/net")
        directory = (
            done.returncode == 0
            and "VISIBLE_OK" in output
            and "SECRET_BLOCKED" in output
            and "READONLY" in output
        )
        network = bool(netns and netns != host_netns)
        process = bool(pidns and pidns != host_pidns)
        if directory and network and process:
            return SandboxCapabilities(
                backend="bwrap",
                directory=True,
                network=True,
                process=True,
                resources=False,
                reason=f"bwrap {version or '已安装'} 的目录/网络/进程命名空间已实测；资源限制未实施",
                version=version,
            )
        detail = (done.stderr or output).strip().splitlines()
        reason = "bwrap 自检未通过：" + (detail[-1][:160] if detail else "能力未全部实测")
        return SandboxCapabilities(
            backend="bwrap", version=version, directory=False, network=False,
            process=False, resources=False, reason=reason,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return SandboxCapabilities(
            reason=f"bwrap 自检失败：{type(error).__name__}", version=version
        )
    finally:
        shutil.rmtree(temp, ignore_errors=True)


_UNSET = object()


class Sandbox:
    """一次命令的隔离包装。"""

    def __init__(
        self,
        workspace: TaskWorkspace,
        manifest: Any = _UNSET,
        capabilities: SandboxCapabilities | None = None,
    ) -> None:
        self.workspace = workspace
        if manifest is _UNSET:
            from vsagent.core.agent.execution import scientific_runtime

            manifest = scientific_runtime.manifest_for_workspace(workspace)
        self.manifest = manifest
        self.capabilities = capabilities if capabilities is not None else probe()

    def _executables(self) -> list[tuple[str, Path]]:
        from vsagent.core.agent.execution import scientific_runtime

        if self.manifest is not None:
            return scientific_runtime.resolve_executables(self.manifest)
        return [
            (name, (Path("/usr/bin") / name).resolve())
            for name in BASE_EXECUTABLES
            if (Path("/usr/bin") / name).is_file()
        ]

    def _system_libs(self) -> list[Path]:
        if self.manifest is not None:
            configured = [
                Path(item) for item in self.manifest.system_libraries
                if str(item).startswith(("/usr/lib/", "/usr/lib64/")) and Path(item).exists()
            ]
            if configured:
                return configured
        return _system_libs_for_probe()

    def _argv(
        self,
        command: list[str],
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> list[str]:
        binary = shutil.which("bwrap") or "bwrap"
        builder = _Builder(binary)
        for folder in (
            "/usr", "/usr/bin", "/usr/lib", "/usr/lib64",
            "/usr/lib/x86_64-linux-gnu", "/opt", "/opt/vsagent",
            "/opt/vsagent/runtime", "/home",
        ):
            builder.mkdir(folder)
        builder.symlink("usr/bin", "/bin")
        builder.symlink("usr/lib", "/lib")
        builder.symlink("usr/lib64", "/lib64")
        for lib in self._system_libs():
            builder.bind(lib, lib, ro=True)

        runtime_root = ""
        if self.manifest is not None:
            runtime_root = SANDBOX_RUNTIME_ROOT
            env_root = Path(self.manifest.environment_root)
            base_prefix = Path(self.manifest.base_prefix)
            if base_prefix.is_dir():
                builder.bind(base_prefix, SANDBOX_BASE_ROOT, ro=True)
                if (base_prefix / "bin").is_dir():
                    builder.bind(base_prefix / "bin", f"{runtime_root}/bin", ro=True)
            if (env_root / "lib").is_dir():
                builder.bind(env_root / "lib", f"{runtime_root}/lib", ro=True)
            builder.bind(_sandbox_pyvenv_cfg(self.manifest), f"{runtime_root}/pyvenv.cfg", ro=True)
        for name, source in self._executables():
            builder.bind(source, Path("/usr/bin") / name, ro=True)

        root = self.workspace.root
        builder.bind(root, root, ro=True)
        builder.bind(self.workspace.work, self.workspace.work, ro=False)
        builder.bind(self.workspace.outputs, self.workspace.outputs, ro=False)
        builder.bind(self.workspace.tmp, self.workspace.tmp, ro=False)
        references = self.workspace.references
        if references.is_dir() and not references.is_symlink():
            from vsagent.core.agent.execution.workspace import reference_files_for

            role = str(getattr(self.workspace, "role", "") or "")
            project = getattr(self.workspace, "project", None)
            builder.mkdir(references)
            for source in reference_files_for(role, project):
                if source.is_file() and not source.is_symlink():
                    builder.bind(source, references / source.name, ro=True)

        builder.mkdir("/home")
        builder.mount_tmpfs("/home/worker")
        path = f"{runtime_root}/bin:/usr/bin:/bin" if runtime_root else "/usr/bin:/bin"
        builder.args.extend([
            "--chdir", str(cwd or self.workspace.work),
            "--clearenv",
            "--setenv", "PATH", path,
            "--setenv", "HOME", "/home/worker",
            "--setenv", "XDG_CACHE_HOME", "/home/worker/.cache",
            "--setenv", "XDG_CONFIG_HOME", "/home/worker/.config",
            "--setenv", "XDG_DATA_HOME", "/home/worker/.local/share",
            "--setenv", "TMPDIR", str(self.workspace.tmp),
            "--setenv", "LANG", "C",
            "--setenv", "LC_ALL", "C",
            "--setenv", "PYTHONUTF8", "1",
            "--setenv", "PYTHONNOUSERSITE", "1",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        ])
        for key, value in (extra_env or {}).items():
            builder.args.extend(["--setenv", str(key), str(value)])
        builder.args.extend(["--", *command])
        return builder.args

    def wrap_exec(self, executable: str, args: list[str], *, cwd: Path | None = None) -> list[str]:
        """绕过 shell，按固定可执行路径构造同一隔离层的 argv。"""
        return self._argv([executable, *args], cwd=cwd)

    def wrap(self, command: str) -> tuple[list[str], bool, dict[str, Any]]:
        caps = self.capabilities
        if not (caps.directory and caps.network and caps.process):
            return ["/bin/bash", "-c", command], False, caps.as_dict()
        argv = self._argv(["/bin/bash", "-c", command], cwd=self.workspace.work)
        return argv, True, caps.as_dict()


__all__ = [
    "BASE_EXECUTABLES",
    "BASE_SYSTEM_LIBRARIES",
    "Sandbox",
    "SandboxCapabilities",
    "probe",
]
