"""受维护的 Python 科学运行时与同沙箱能力核验。

部署清单是唯一可信入口：工作目录、附件、任务文本与同名文件不能充当清单。
静态探测在目标用户与最小挂载下验证解释器、基础前缀、库导入、批准程序与
命名空间；每个任务另验实际输入、只读性和可写目录。协议失败只给出可定位
错误码，不扫描系统寻找替代解释器，也不安装任何软件。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from vsagent.core.agent.execution import input_contract
from vsagent.core.agent.execution.workspace import TaskWorkspace
from vsagent.core.agent.tools import ToolError
from vsagent.core.paths import config_home, project_root

OK = "ok"
RUNTIME_MISSING = "runtime_missing"
LIBRARY_UNAVAILABLE = "library_unavailable"
INPUT_UNREADABLE = "input_unreadable"
SANDBOX_UNAVAILABLE = "sandbox_unavailable"
EXECUTION_FAILED = "execution_failed"
OUTPUT_INVALID = "output_invalid"
MANIFEST_ENV = "VSA_RUNTIME_MANIFEST"
SANDBOX_RUNTIME_ROOT = "/opt/vsagent/runtime"
SANDBOX_BASE_ROOT = "/opt/vsagent/base"
SANDBOX_PYTHON = f"{SANDBOX_RUNTIME_ROOT}/bin/python"
SANDBOX_HOME = "/home/worker"
RUNTIME_PROBE_VERSION = 3
MANIFEST_SCHEMA = 1
DEFAULT_MANIFEST = Path("runtime/python/runtime-manifest.json")
_SAFE_EXECUTABLE = re.compile(r"[A-Za-z0-9_.+-]+\Z")


@dataclass(frozen=True)
class PackageSpec:
    name: str
    module: str
    version: str


@dataclass(frozen=True)
class RuntimeManifest:
    schema_version: int
    runtime_id: str
    build_id: str
    platform: str
    python_version: str
    environment_root: Path
    python: str
    base_prefix: Path
    api_version: int
    packages: tuple[PackageSpec, ...]
    executable_dirs: tuple[Path, ...]
    approved_executables: tuple[str, ...]
    system_libraries: tuple[str, ...]
    limits: dict[str, Any]
    lock_file: str
    lock_sha256: str
    manifest_path: Path
    manifest_sha256: str
    declared_capabilities: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeState:
    code: str
    reason: str = ""
    manifest: RuntimeManifest | None = None
    interpreter: str = ""
    python_version: str = ""
    verified_packages: dict[str, str] = field(default_factory=dict)
    unavailable_packages: dict[str, str] = field(default_factory=dict)
    verified_executables: tuple[str, ...] = ()
    unavailable_executables: tuple[str, ...] = ()
    capabilities: dict[str, Any] = field(default_factory=dict)
    limits: dict[str, Any] = field(default_factory=dict)
    interpreter_ready: bool = False
    environment_ok: bool = False
    verification_status: str = "FAIL"
    namespace: dict[str, str] = field(default_factory=dict)
    checked_at: float = 0.0
    interpreter_state: dict[str, Any] = field(default_factory=dict)
    dependency_state: dict[str, Any] = field(default_factory=dict)
    sandbox_state: dict[str, Any] = field(default_factory=dict)
    input_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    workspace_state: dict[str, Any] = field(default_factory=dict)
    execution_capabilities: dict[str, dict[str, Any]] = field(default_factory=dict)

    def public_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "reason": self.reason,
            "verification_status": self.verification_status,
            "runtime_id": self.manifest.runtime_id if self.manifest else "",
            "build_id": self.manifest.build_id if self.manifest else "",
            "manifest_sha256": self.manifest.manifest_sha256 if self.manifest else "",
            "interpreter": self.interpreter if self.interpreter_ready else "",
            "python_version": self.python_version,
            "verified_packages": dict(self.verified_packages),
            "unavailable_packages": dict(self.unavailable_packages),
            "verified_executables": list(self.verified_executables),
            "unavailable_executables": list(self.unavailable_executables),
            "capabilities": dict(self.capabilities),
            "limits": dict(self.limits),
            "interpreter_ready": self.interpreter_ready,
            "environment_ok": self.environment_ok,
            "interpreter_state": dict(self.interpreter_state),
            "dependency_state": dict(self.dependency_state),
            "sandbox_state": dict(self.sandbox_state),
            "input_states": {key: dict(value) for key, value in self.input_states.items()},
            "workspace_state": dict(self.workspace_state),
            "execution_capabilities": {
                key: dict(value) for key, value in self.execution_capabilities.items()
            },
        }

    def layers(self) -> dict[str, Any]:
        """C1 运行状态分层快照（六层分别表达，不用单一总闸覆盖输入）。"""
        return {
            "interpreter_state": dict(self.interpreter_state),
            "dependency_state": dict(self.dependency_state),
            "sandbox_state": dict(self.sandbox_state),
            "input_states": {key: dict(value) for key, value in self.input_states.items()},
            "workspace_state": dict(self.workspace_state),
            "execution_capabilities": {
                key: dict(value) for key, value in self.execution_capabilities.items()
            },
        }


class _ManifestError(ValueError):
    pass


def _manifest_path(workspace: TaskWorkspace | None) -> Path:
    raw = os.environ.get(MANIFEST_ENV, "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise _ManifestError("显式运行时清单必须是绝对路径")
    elif getattr(sys, "frozen", False):
        beside = Path(sys.executable).resolve().parent / DEFAULT_MANIFEST
        bundle_root = str(getattr(sys, "_MEIPASS", "") or "").strip()
        bundled = (Path(bundle_root) / DEFAULT_MANIFEST) if bundle_root else None
        path = beside if beside.is_file() else (
            bundled if bundled is not None and bundled.is_file() else beside
        )
    else:
        path = Path(__file__).resolve().parents[4] / DEFAULT_MANIFEST
    if workspace is not None:
        try:
            if path.resolve().is_relative_to(workspace.root.resolve()):
                raise _ManifestError("部署清单不能来自任务工作区")
        except OSError:
            pass
    return path


def _safe_relative(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or Path(text).is_absolute():
        raise _ManifestError("解释器路径必须是环境根内的相对路径")
    path = Path(text)
    if ".." in path.parts or "." in path.parts:
        raise _ManifestError("解释器路径不能包含目录跳转")
    return text


def load_manifest(workspace: TaskWorkspace | None = None) -> tuple[RuntimeManifest | None, str, str]:
    """读取并静态校验部署清单；返回 (manifest, code, reason)。"""
    try:
        path = _manifest_path(workspace)
    except _ManifestError as error:
        return None, RUNTIME_MISSING, str(error)
    if path.is_symlink() or not path.is_file():
        return None, RUNTIME_MISSING, "部署清单缺失或不是普通文件"
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None, RUNTIME_MISSING, "部署清单无法按当前格式读取"
    if not isinstance(data, dict) or int(data.get("schema_version") or 0) != MANIFEST_SCHEMA:
        return None, RUNTIME_MISSING, "部署清单版本不受支持"
    try:
        env_root = Path(str(data.get("environment_root") or "")).expanduser()
        base_prefix = Path(str(data.get("base_prefix") or "")).expanduser()
        if not env_root.is_absolute() or not base_prefix.is_absolute():
            raise _ManifestError("环境根和基础前缀必须是绝对路径")
        if env_root.is_symlink() or not env_root.is_dir():
            raise _ManifestError("版本化环境根缺失或为符号链接")
        if base_prefix.is_symlink() or not base_prefix.is_dir():
            raise _ManifestError("基础解释器前缀缺失或为符号链接")
        if workspace is not None and env_root.resolve().is_relative_to(workspace.root.resolve()):
            raise _ManifestError("解释器环境不能位于任务工作区")
        python_rel = _safe_relative(data.get("python"))
        candidate = env_root / python_rel
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise _ManifestError("部署清单指定的解释器不存在或不可执行")
        resolved = candidate.resolve()
        if not (resolved.is_relative_to(env_root.resolve()) or resolved.is_relative_to(base_prefix.resolve())):
            raise _ManifestError("解释器指向环境与基础前缀之外")
        if getattr(sys, "frozen", False) and resolved == Path(sys.executable).resolve():
            raise _ManifestError("冻结程序不能把自身当作 Python 解释器")
        cfg = env_root / "pyvenv.cfg"
        if cfg.is_file():
            home = ""
            try:
                for line in cfg.read_text(encoding="utf-8").splitlines():
                    if line.strip().lower().startswith("home") and "=" in line:
                        home = line.split("=", 1)[1].strip()
                        break
            except OSError:
                home = ""
            if home and Path(home).expanduser().resolve().parent != base_prefix.resolve():
                raise _ManifestError("venv 的基础解释器与部署清单不符")
        packages: list[PackageSpec] = []
        for row in data.get("packages") or []:
            if not isinstance(row, dict):
                raise _ManifestError("部署清单的库条目格式无效")
            name = str(row.get("name") or "").strip()
            module = str(row.get("module") or "").strip()
            version = str(row.get("version") or "").strip()
            if not name or not module or not version:
                raise _ManifestError("库条目缺少名称、模块或版本")
            packages.append(PackageSpec(name, module, version))
        dirs = tuple(Path(str(item)) for item in (data.get("executable_dirs") or ["/usr/bin"]))
        if any(not item.is_absolute() for item in dirs):
            raise _ManifestError("可执行目录必须是绝对路径")
        executables: list[str] = []
        for item in data.get("approved_executables") or []:
            name = str(item or "").strip()
            if name and _SAFE_EXECUTABLE.fullmatch(name) and name not in executables:
                executables.append(name)
        libs = tuple(
            str(item) for item in (data.get("system_libraries") or [])
            if str(item).startswith(("/usr/lib/", "/usr/lib64/"))
        )
        limits = dict(data.get("limits") or {})
        for key in ("cpu", "memory", "pids", "disk_quota"):
            limits.setdefault(key, "unknown")
        manifest = RuntimeManifest(
            schema_version=MANIFEST_SCHEMA,
            runtime_id=str(data.get("runtime_id") or ""),
            build_id=str(data.get("build_id") or ""),
            platform=str(data.get("platform") or ""),
            python_version=str(data.get("python_version") or ""),
            environment_root=env_root.resolve(),
            python=python_rel,
            base_prefix=base_prefix.resolve(),
            api_version=int(data.get("api_version") or 0),
            packages=tuple(packages),
            executable_dirs=dirs,
            approved_executables=tuple(executables),
            system_libraries=libs,
            limits=limits,
            lock_file=str(data.get("lock_file") or ""),
            lock_sha256=str(data.get("lock_sha256") or ""),
            manifest_path=path,
            manifest_sha256=hashlib.sha256(raw).hexdigest(),
            declared_capabilities=dict(data.get("capabilities") or {}),
        )
        if not manifest.runtime_id or not manifest.build_id or not manifest.lock_sha256:
            raise _ManifestError("部署清单缺少构建标识或锁摘要")
        return manifest, OK, ""
    except _ManifestError as error:
        return None, RUNTIME_MISSING, str(error)
    except (OSError, TypeError, ValueError):
        return None, RUNTIME_MISSING, "部署清单字段格式无效"


def manifest_for_workspace(workspace: TaskWorkspace | None = None) -> RuntimeManifest | None:
    manifest, _code, _reason = load_manifest(workspace)
    return manifest


def resolve_executables(manifest: RuntimeManifest) -> list[tuple[str, Path]]:
    """按清单列出的目录与名字定位批准程序，不扫描 PATH。"""
    found: list[tuple[str, Path]] = []
    for name in manifest.approved_executables:
        for folder in manifest.executable_dirs:
            candidate = folder / name
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if not any(resolved.is_relative_to(folder.resolve()) for folder in manifest.executable_dirs):
                continue
            if resolved.is_file():
                found.append((name, resolved))
                break
    return found

_PROBE_CODE = r"""
import hashlib, importlib, importlib.metadata, json, os, platform, socket, stat, sys
spec = json.loads(sys.argv[1])
def ns(name):
    try: return os.readlink('/proc/self/ns/' + name)
    except OSError: return ''
out = {'executable': sys.executable, 'prefix': sys.prefix,
       'base_prefix': sys.base_prefix, 'version': platform.python_version(),
       'platform': sys.platform + '-' + platform.machine(),
       'home': os.environ.get('HOME'), 'cwd': os.getcwd(),
       'pid_ns': ns('pid'), 'net_ns': ns('net'),
       'base_exists': os.path.isdir(sys.base_prefix),
       'site_paths': [], 'forbidden': {}, 'imports': {},
       'executables': {}, 'writes': {}, 'inputs': {}, 'loopback': False}
try:
    import site
    out['site_paths'] = [p for p in list(site.getsitepackages()) if p]
except Exception:
    pass
for i, path in enumerate(spec.get('forbidden', [])):
    try: visible = os.path.exists(path) or os.path.isdir(path)
    except OSError: visible = True
    out['forbidden'][str(i)] = bool(visible)
for pkg in spec.get('packages', []):
    name, module, expected = pkg['name'], pkg['module'], pkg['version']
    try:
        mod = importlib.import_module(module)
        try: version = importlib.metadata.version(name)
        except Exception: version = str(getattr(mod, '__version__', ''))
        version = str(version).strip()
        out['imports'][name] = {'ok': version == expected, 'version': version,
                                'error': '' if version == expected else 'version_mismatch'}
    except BaseException as error:
        out['imports'][name] = {'ok': False, 'version': '',
                                'error': type(error).__name__ + ': ' + str(error)[:180]}
for name, path in spec.get('executables', {}).items():
    out['executables'][name] = bool(os.path.isfile(path) and os.access(path, os.X_OK))
for i, path in enumerate(spec.get('write_dirs', [])):
    fp = os.path.join(path, '.rt5_probe_' + str(i))
    ok = False
    try:
        with open(fp, 'w', encoding='utf-8') as handle: handle.write('probe')
        with open(fp, encoding='utf-8') as handle: ok = handle.read() == 'probe'
    except OSError:
        ok = False
    finally:
        try: os.unlink(fp)
        except OSError: pass
    out['writes'][str(i)] = bool(ok)
sock = None
try:
    sock = socket.socket()
    sock.settimeout(0.2)
    sock.connect(('127.0.0.1', 9))
    out['loopback'] = True
except OSError:
    out['loopback'] = False
finally:
    if sock is not None:
        try: sock.close()
        except OSError: pass

def lkind(p):
    try: st = os.lstat(p)
    except FileNotFoundError: return 'missing'
    except OSError: return 'denied'
    if stat.S_ISLNK(st.st_mode): return 'symlink'
    if stat.S_ISREG(st.st_mode): return 'file'
    if stat.S_ISDIR(st.st_mode): return 'dir'
    return 'special'

def digest_file(p):
    h = hashlib.sha256(); n = 0
    fd = os.open(p, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError('not regular')
        with os.fdopen(fd, 'rb', closefd=False) as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk: break
                h.update(chunk); n += len(chunk)
    finally:
        os.close(fd)
    return h.hexdigest(), n

def dir_version(records):
    h = hashlib.sha256()
    for rel, digest in sorted(records):
        h.update(rel.encode('utf-8'))
        h.update(b'\0file\0')
        h.update(digest.encode('ascii'))
        h.update(b'\0')
    return h.hexdigest()

def file_writable(p):
    try:
        fd = os.open(p, os.O_WRONLY | getattr(os, 'O_APPEND', 0))
        os.close(fd); return True
    except OSError:
        return False

def dir_writable(p, idx):
    probe = os.path.join(p, '.rt5_ro_probe_' + str(idx))
    try:
        fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        try: os.unlink(probe)
        except OSError: pass
        return True
    except OSError:
        return False

for item in spec.get('input_objects', []):
    idx = str(item.get('index'))
    kind = str(item.get('kind') or '')
    path = str(item.get('path') or '')
    expected = str(item.get('version') or '')
    row = {'ok': False, 'kind': kind, 'state': 'denied', 'error': '',
           'version': '', 'readonly': False, 'entrypoint_readable': False,
           'members': []}
    k = lkind(path)
    if kind == 'file':
        if k == 'missing': row.update(state='missing', error='input_missing')
        elif k == 'symlink': row.update(state='denied', error='symlink_rejected')
        elif k == 'special': row.update(state='unsupported', error='special_file')
        elif k != 'file': row.update(state='unsupported', error='type_mismatch')
        else:
            try:
                digest, size = digest_file(path)
                ro = not file_writable(path)
            except OSError:
                row.update(state='denied', error='unreadable_file')
            else:
                row.update(version=digest, readonly=ro, entrypoint_readable=True)
                if digest != expected:
                    row.update(state='changed', error='version_mismatch')
                elif not ro:
                    row.update(state='denied', error='readonly_broken')
                else:
                    row.update(state='ready', ok=True, error='')
    else:
        if k == 'missing': row.update(state='missing', error='input_missing')
        elif k == 'symlink': row.update(state='denied', error='symlink_rejected')
        elif k == 'special': row.update(state='unsupported', error='special_file')
        elif k != 'dir': row.update(state='unsupported', error='type_mismatch')
        else:
            files = {}
            bad = None
            stack = [(path, ())]
            while stack and bad is None:
                current, parts = stack.pop()
                try:
                    entries = sorted(os.scandir(current), key=lambda e: e.name)
                except OSError:
                    bad = ('denied', 'unreadable_directory'); break
                for ent in entries:
                    try: st = ent.stat(follow_symlinks=False)
                    except OSError:
                        bad = ('denied', 'unreadable_directory'); break
                    rel = '/'.join(parts + (ent.name,))
                    if stat.S_ISLNK(st.st_mode):
                        bad = ('denied', 'symlink_rejected'); break
                    if stat.S_ISDIR(st.st_mode):
                        stack.append((ent.path, parts + (ent.name,)))
                    elif stat.S_ISREG(st.st_mode):
                        files[rel] = ent.path
                    else:
                        bad = ('unsupported', 'special_file'); break
            if bad is not None:
                row.update(state=bad[0], error=bad[1])
            else:
                expected_members = sorted(str(m) for m in (item.get('members') or []))
                actual = sorted(files)
                missing = [m for m in expected_members if m not in files]
                entry = str(item.get('entrypoint') or '')
                if missing:
                    reason = ('report_entrypoint_missing' if entry and entry in missing
                              else 'missing_member:' + missing[0])
                    row.update(state='missing', error=reason, members=actual)
                elif actual != expected_members:
                    row.update(state='changed', error='member_mismatch', members=actual)
                else:
                    records = []; ro = True; bad = None
                    for rel in expected_members:
                        p = files[rel]
                        try:
                            digest, size = digest_file(p)
                        except OSError:
                            bad = ('denied', 'unreadable_member:' + rel); break
                        records.append((rel, digest))
                        if file_writable(p):
                            ro = False
                    if bad is not None:
                        row.update(state=bad[0], error=bad[1])
                    else:
                        version = dir_version(records)
                        entry_ok = True
                        if entry:
                            if entry not in files:
                                entry_ok = False
                            else:
                                try:
                                    with open(files[entry], 'rb') as handle:
                                        handle.read(1)
                                except OSError:
                                    entry_ok = False
                        if not entry_ok:
                            row.update(state='missing', error='report_entrypoint_unreadable',
                                       version=version, readonly=ro)
                        elif dir_writable(path, idx):
                            row.update(state='denied', error='readonly_broken',
                                       version=version, readonly=False, entrypoint_readable=True)
                        elif version != expected:
                            row.update(state='changed', error='version_mismatch',
                                       version=version, readonly=ro, entrypoint_readable=True)
                        elif not ro:
                            row.update(state='denied', error='readonly_broken',
                                       version=version, readonly=False, entrypoint_readable=True)
                        else:
                            row.update(state='ready', ok=True, error='', version=version,
                                       readonly=True, entrypoint_readable=True, members=actual)
    out['inputs'][idx] = row
print('RT5_PROBE:' + json.dumps(out, ensure_ascii=False))
"""


def _run_capture(argv: list[str], timeout: float = 60.0) -> tuple[int, str, str]:
    process = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=(os.name != "nt"),
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return int(process.returncode or 0), stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(process.pid, 9)
            except OSError:
                process.kill()
        else:
            process.kill()
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        return -1, stdout or "", (stderr or "") + "\nprobe_timeout"


def _parse_probe(stdout: str) -> tuple[dict[str, Any] | None, str]:
    for line in reversed(stdout.splitlines()):
        if line.startswith("RT5_PROBE:"):
            try:
                payload = json.loads(line.split(":", 1)[1])
            except ValueError:
                return None, "探测输出不是有效 JSON"
            if isinstance(payload, dict):
                return payload, ""
            return None, "探测输出格式无效"
    return None, "隔离进程没有返回探测结果"


def _sanitize(text: str, manifest: RuntimeManifest) -> str:
    clean = str(text or "")
    for host, public in (
        (str(manifest.environment_root), SANDBOX_RUNTIME_ROOT),
        (str(manifest.base_prefix), "/opt/vsagent/base"),
        (str(project_root()), "<project>"),
        (str(config_home()), "<config>"),
    ):
        clean = clean.replace(host, public)
    return " ".join(clean.split())[:180]


_STATIC_CACHE: dict[tuple[Any, ...], RuntimeState] = {}
_MOUNT_CACHE: dict[tuple[Any, ...], RuntimeState] = {}


def clear_cache() -> None:
    _STATIC_CACHE.clear()
    _MOUNT_CACHE.clear()


def _static_key(manifest: RuntimeManifest, caps: Any) -> tuple[Any, ...]:
    return (
        str(manifest.manifest_path), manifest.manifest_sha256, caps.backend,
        caps.version, bool(caps.directory), bool(caps.network), bool(caps.process),
        RUNTIME_PROBE_VERSION, platform.platform(), sys.version_info[:2],
    )


def _static_probe(manifest: RuntimeManifest, caps: Any) -> RuntimeState:
    from types import SimpleNamespace
    from vsagent.core.agent.execution.sandbox import Sandbox

    temp = Path(tempfile.mkdtemp(prefix="vsagent-rt-static-"))
    try:
        root = temp / "task"
        dirs = {name: root / name for name in ("inputs", "work", "outputs", "tmp")}
        for folder in dirs.values():
            folder.mkdir(parents=True, exist_ok=True)
        dirs["inputs"].chmod(0o555)
        secret = temp / "secret.txt"
        secret.write_text("STATIC-PROBE-SECRET\n", encoding="utf-8")
        workspace = SimpleNamespace(
            root=root, work=dirs["work"], outputs=dirs["outputs"],
            tmp=dirs["tmp"], inputs=dirs["inputs"],
            references=project_root() / "dist" / "rules" / "references",
        )
        exec_map = dict(resolve_executables(manifest))
        spec = {
            "packages": [
                {"name": item.name, "module": item.module, "version": item.version}
                for item in manifest.packages
            ],
            "forbidden": [
                str(project_root() / "README.md"),
                str(config_home() / "connection.toml"),
                str(secret),
            ],
            "executables": {name: f"/usr/bin/{name}" for name in exec_map},
            "write_dirs": [str(dirs["work"]), str(dirs["outputs"]), str(dirs["tmp"])],
            "input_objects": [],
        }
        sandbox = Sandbox(workspace, manifest=manifest, capabilities=caps)
        argv = sandbox.wrap_exec(
            SANDBOX_PYTHON, ["-I", "-c", _PROBE_CODE, json.dumps(spec)],
            cwd=dirs["work"],
        )
        returncode, stdout, stderr = _run_capture(argv, timeout=90)
        parsed, parse_error = _parse_probe(stdout)
        if parsed is None:
            detail = _sanitize(parse_error or stderr, manifest)
            fail_reason = f"隔离自检未返回可解析结果：{detail or '无输出'}"
            return RuntimeState(
                code=EXECUTION_FAILED if returncode == 0 else SANDBOX_UNAVAILABLE,
                reason=fail_reason,
                manifest=manifest, limits=dict(manifest.limits),
                capabilities={"directory": False, "network": False, "process": False,
                              "resources": False},
                verification_status="FAIL", checked_at=time.time(),
                interpreter_state={"ready": False, "path": "", "version": "",
                                   "reason": fail_reason},
                dependency_state={"ready": False, "usable": False, "status": "unavailable",
                                  "verified_packages": {}, "unprobed_packages": [],
                                  "probe_failed_packages": [], "unavailable_packages": {},
                                  "verified_executables": [], "unavailable_executables": [],
                                  "reason": fail_reason},
                sandbox_state={"ready": False, "backend": getattr(caps, "backend", "none"),
                               "version": getattr(caps, "version", ""),
                               "directory": False, "network": False, "process": False,
                               "resources": False, "home_isolated": False,
                               "mount_verified": False, "inputs_readable": None,
                               "inputs_readonly": None, "readonly_check_failed": False,
                               "reason": fail_reason},
                execution_capabilities={"bash_task_grant": {
                    "supported": False, "reason": fail_reason, "scope_revision": "",
                }},
            )
        verified_execs: list[str] = []
        unavailable_execs: list[str] = []
        exe_checks = parsed.get("executables") or {}
        for name in manifest.approved_executables:
            if name in exec_map and exe_checks.get(name) is True:
                verified_execs.append(name)
            else:
                unavailable_execs.append(name)
        verified_packages: dict[str, str] = {}
        unavailable_packages: dict[str, str] = {}
        unprobed_packages: list[str] = []
        probe_failed_packages: list[dict[str, str]] = []
        imports = parsed.get("imports") or {}
        for item in manifest.packages:
            row = imports.get(item.name)
            if isinstance(row, dict) and row.get("ok"):
                verified_packages[item.name] = str(row.get("version") or item.version)
            else:
                failed = ""
                if isinstance(row, dict):
                    failed = str(row.get("error") or "import_failed")
                unavailable_packages[item.name] = _sanitize(
                    failed or "not_checked", manifest
                )
                if isinstance(row, dict):
                    probe_failed_packages.append({
                        "name": item.name,
                        "reason": unavailable_packages[item.name],
                    })
                else:
                    unprobed_packages.append(item.name)
        host_pidns = os.readlink("/proc/self/ns/pid")
        host_netns = os.readlink("/proc/self/ns/net")
        pid_ns = str(parsed.get("pid_ns") or "")
        net_ns = str(parsed.get("net_ns") or "")
        pid_ok = bool(pid_ns) and pid_ns != host_pidns
        net_ok = bool(net_ns) and net_ns != host_netns and not bool(parsed.get("loopback"))
        forbidden = parsed.get("forbidden") or {}
        forbidden_ok = len(forbidden) == 3 and all(not bool(value) for value in forbidden.values())
        writes = parsed.get("writes") or {}
        writes_ok = len(writes) == 3 and all(bool(value) for value in writes.values())
        home_ok = str(parsed.get("home") or "") == SANDBOX_HOME
        identity_ok = (
            str(parsed.get("executable") or "") == SANDBOX_PYTHON
            and str(parsed.get("prefix") or "") == SANDBOX_RUNTIME_ROOT
            and str(parsed.get("base_prefix") or "") == SANDBOX_BASE_ROOT
            and str(parsed.get("version") or "") == manifest.python_version
            and str(parsed.get("platform") or "") == manifest.platform
            and bool(parsed.get("base_exists"))
            and any(
                str(path).startswith(SANDBOX_RUNTIME_ROOT)
                for path in (parsed.get("site_paths") or [])
            )
        )
        directory_ok = forbidden_ok and writes_ok
        bash_ok = "bash" in verified_execs
        interpreter_ready = identity_ok and bash_ok
        dependency_ready = not unavailable_packages and not unavailable_execs
        dependency_usable = not unavailable_execs
        sandbox_ready = directory_ok and net_ok and pid_ok and home_ok
        environment_ok = interpreter_ready and dependency_ready and sandbox_ready
        if not identity_ok or not bash_ok:
            code = RUNTIME_MISSING
            reason = "解释器身份、基础前缀、标准库或批准 shell 未通过验证"
        elif not directory_ok or not net_ok or not pid_ok:
            code = SANDBOX_UNAVAILABLE
            reason = "目录、网络或进程命名空间未通过同沙箱验证"
        elif unavailable_packages:
            code = LIBRARY_UNAVAILABLE
            reason = "库导入失败：" + "、".join(sorted(unavailable_packages))
        elif unavailable_execs:
            code = RUNTIME_MISSING
            reason = "已声明命令行程序缺失：" + "、".join(unavailable_execs)
        else:
            code = OK
            reason = ""
        capabilities = {
            "backend": caps.backend,
            "directory": bool(directory_ok),
            "network": bool(net_ok),
            "process": bool(pid_ok),
            "resources": False,
            "home_isolated": bool(home_ok),
            "inputs_readable": None,
            "inputs_readonly": None,
        }
        interpreter_layer = {
            "ready": bool(interpreter_ready),
            "path": SANDBOX_PYTHON if identity_ok else "",
            "version": str(parsed.get("version") or ""),
            "reason": "" if (identity_ok and bash_ok) else reason,
        }
        dependency_status = (
            "verified" if dependency_ready else ("partial" if dependency_usable else "failed")
        )
        dependency_layer = {
            "ready": bool(dependency_ready),
            "usable": bool(dependency_usable and interpreter_ready),
            "status": dependency_status,
            "verified_packages": dict(verified_packages),
            "unprobed_packages": list(unprobed_packages),
            "probe_failed_packages": list(probe_failed_packages),
            "unavailable_packages": dict(unavailable_packages),
            "verified_executables": list(verified_execs),
            "unavailable_executables": list(unavailable_execs),
            "reason": "" if dependency_ready else reason,
        }
        sandbox_layer = {
            "ready": bool(sandbox_ready),
            "backend": caps.backend,
            "version": getattr(caps, "version", ""),
            "directory": bool(directory_ok),
            "network": bool(net_ok),
            "process": bool(pid_ok),
            "resources": False,
            "home_isolated": bool(home_ok),
            "mount_verified": False,
            "inputs_readable": None,
            "inputs_readonly": None,
            "readonly_check_failed": False,
            "reason": "" if sandbox_ready else reason,
        }
        return RuntimeState(
            code=code,
            reason=reason,
            manifest=manifest,
            interpreter=SANDBOX_PYTHON if identity_ok else "",
            python_version=str(parsed.get("version") or ""),
            verified_packages=verified_packages,
            unavailable_packages=unavailable_packages,
            verified_executables=tuple(verified_execs),
            unavailable_executables=tuple(unavailable_execs),
            capabilities=capabilities,
            limits=dict(manifest.limits),
            interpreter_ready=bool(interpreter_ready),
            environment_ok=bool(environment_ok),
            verification_status="PASS" if environment_ok else "FAIL",
            namespace={"pid": pid_ns, "net": net_ns},
            checked_at=time.time(),
            interpreter_state=interpreter_layer,
            dependency_state=dependency_layer,
            sandbox_state=sandbox_layer,
            execution_capabilities={"bash_task_grant": {
                "supported": False,
                "reason": "尚未完成任务挂载核验",
                "scope_revision": "",
            }},
        )
    finally:
        _rmtree(temp)


def _rmtree(path: Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)

def _workspace_bindings(workspace: Any) -> tuple[dict[str, Any], ...]:
    """工作区产生的唯一输入绑定（C1 对象 + 任务路径 + required）。"""
    method = getattr(workspace, "input_bindings", None)
    if not callable(method):
        return ()
    return tuple(dict(item) for item in method())


def _workspace_layer(workspace: Any) -> dict[str, Any]:
    root = Path(getattr(workspace, "root", "."))
    work = Path(getattr(workspace, "work", root / "work"))
    outputs = Path(getattr(workspace, "outputs", root / "outputs"))
    tmp = Path(getattr(workspace, "tmp", root / "tmp"))
    inputs = Path(getattr(workspace, "inputs", root / "inputs"))
    revision = 0
    try:
        method = getattr(workspace, "manifest_revision", None)
        if callable(method):
            revision = int(method())
    except (OSError, ToolError, ValueError):
        revision = 0
    missing = []
    for label, folder in (("root", root), ("work", work), ("outputs", outputs),
                          ("tmp", tmp), ("inputs", inputs)):
        if folder.is_symlink() or not folder.is_dir():
            missing.append(label)
    return {
        "ready": not missing,
        "root": str(root),
        "work": str(work),
        "outputs": str(outputs),
        "tmp": str(tmp),
        "inputs": str(inputs),
        "writable_roots": [str(work), str(outputs), str(tmp)],
        "readonly_inputs": True,
        "manifest_revision": revision,
        "reason": ("工作区目录缺失或为符号链接：" + "、".join(missing)) if missing else "",
    }


def _scope_revision(bindings: tuple[dict[str, Any], ...], workspace: Any) -> str:
    revision = 0
    try:
        method = getattr(workspace, "manifest_revision", None)
        if callable(method):
            revision = int(method())
    except (OSError, ToolError, ValueError):
        revision = 0
    payload = {
        "revision": revision,
        "objects": input_contract.object_summary_scope(
            item["object"] for item in bindings
        ),
        "required": [bool(item.get("required")) for item in bindings],
        "paths": [
            str(Path(item["path"]).relative_to(Path(workspace.inputs).resolve()))
            if item.get("path") is not None and Path(item["path"]).is_relative_to(Path(workspace.inputs).resolve())
            else ""
            for item in bindings
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _input_signature(workspace: Any) -> tuple[tuple[Any, ...], tuple[dict[str, Any], ...]]:
    """按 C1 描述与宿主实时复核生成签名；不对目录取字节。"""
    bindings = _workspace_bindings(workspace)
    rows: list[tuple[Any, ...]] = []
    for item in bindings:
        obj = item["object"]
        path = item.get("path")
        live_state = obj.state
        live_version = obj.version
        live_entry = obj.kind != input_contract.KIND_REPORT_DIR
        if obj.state == input_contract.STATE_READY and obj.kind in (
            input_contract.KIND_FILE, input_contract.KIND_DIR,
            input_contract.KIND_REPORT_DIR,
        ):
            if path is None:
                live_state, live_version, live_entry = (
                    input_contract.STATE_MISSING, "", False
                )
            else:
                verification = input_contract.verify_described_path(obj, path)
                live_state = verification.state
                live_version = verification.version or live_version
                live_entry = bool(verification.entrypoint_readable)
        rows.append((
            obj.ref, obj.kind, obj.state, obj.version, obj.entrypoint,
            tuple(obj.members), bool(obj.readonly), bool(item.get("required")),
            str(path or ""), live_state, live_version, bool(live_entry),
        ))
    return tuple(rows), bindings


def _keyed_bindings(bindings: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in bindings:
        obj = item["object"]
        base_key = obj.ref
        key = base_key
        suffix = str(item.get("asset") or "asset")
        index = 1
        while key in seen:
            key = f"{base_key}:{suffix}#{index}"
            index += 1
        seen.add(key)
        out.append({**item, "key": key})
    return out


def _initial_input_states(
    bindings: tuple[dict[str, Any], ...],
) -> tuple[dict[str, dict[str, Any]], set[str], list[dict[str, Any]]]:
    keyed = _keyed_bindings(bindings)
    states: dict[str, dict[str, Any]] = {}
    required: set[str] = set()
    for item in keyed:
        obj = item["object"]
        states[item["key"]] = obj.as_dict()
        if item.get("required"):
            required.add(item["key"])
    return states, required, keyed


def _bash_capability(
    interpreter_state: dict[str, Any],
    dependency_state: dict[str, Any],
    sandbox_state: dict[str, Any],
    input_states: dict[str, dict[str, Any]],
    required_keys: set[str],
    workspace_state: dict[str, Any],
    scope_revision: str,
) -> dict[str, Any]:
    reasons: list[str] = []
    if not interpreter_state.get("ready"):
        reasons.append(str(interpreter_state.get("reason") or "解释器未验证"))
    if not dependency_state.get("usable"):
        reasons.append(str(dependency_state.get("reason") or "依赖不可用"))
    if not sandbox_state.get("ready"):
        reasons.append(str(sandbox_state.get("reason") or "隔离未验证"))
    if not sandbox_state.get("mount_verified"):
        reasons.append("任务挂载尚未验证")
    if not workspace_state.get("ready"):
        reasons.append(str(workspace_state.get("reason") or "工作区不可用"))
    if sandbox_state.get("readonly_check_failed"):
        reasons.append("输入只读性检查失败")
    required_bad = sorted(
        key for key in required_keys
        if str(input_states.get(key, {}).get("state") or "") != input_contract.STATE_READY
    )
    if required_bad:
        reasons.append("必需输入不可用：" + "、".join(required_bad))
    unique = list(dict.fromkeys(item for item in reasons if item))
    return {
        "supported": not unique,
        "reason": "；".join(unique),
        "scope_revision": scope_revision,
    }


def _finalize_state(
    base_state: RuntimeState,
    *,
    code: str,
    reason: str,
    capabilities: dict[str, Any],
    interpreter_state: dict[str, Any],
    dependency_state: dict[str, Any],
    sandbox_state: dict[str, Any],
    input_states: dict[str, dict[str, Any]],
    required_keys: set[str],
    workspace_state: dict[str, Any],
    scope_revision: str,
) -> RuntimeState:
    required_bad = [
        key for key in required_keys
        if str(input_states.get(key, {}).get("state") or "") != input_contract.STATE_READY
    ]
    environment_ok = bool(
        interpreter_state.get("ready")
        and dependency_state.get("ready")
        and sandbox_state.get("ready")
        and workspace_state.get("ready")
    )
    capabilities_map = {
        "bash_task_grant": _bash_capability(
            interpreter_state, dependency_state, sandbox_state,
            input_states, required_keys, workspace_state, scope_revision,
        ),
        "python": {
            "supported": bool(interpreter_state.get("ready")),
            "reason": str(interpreter_state.get("reason") or ""),
            "scope_revision": scope_revision,
        },
        "workspace_write": {
            "supported": bool(workspace_state.get("ready")),
            "reason": str(workspace_state.get("reason") or ""),
            "scope_revision": scope_revision,
        },
    }
    return replace(
        base_state,
        code=code,
        reason=reason,
        capabilities=capabilities,
        interpreter_ready=bool(interpreter_state.get("ready")),
        environment_ok=environment_ok,
        verification_status=(
            "PASS" if environment_ok and not required_bad else "FAIL"
        ),
        interpreter_state=dict(interpreter_state),
        dependency_state=dict(dependency_state),
        sandbox_state=dict(sandbox_state),
        input_states={key: dict(value) for key, value in input_states.items()},
        workspace_state=dict(workspace_state),
        execution_capabilities=capabilities_map,
        checked_at=time.time(),
    )


def _base_missing_state(
    code: str,
    reason: str,
    caps: Any,
    workspace: Any = None,
    bindings: tuple[dict[str, Any], ...] = (),
) -> RuntimeState:
    capabilities = {
        "backend": getattr(caps, "backend", "none"),
        "directory": bool(getattr(caps, "directory", False)),
        "network": bool(getattr(caps, "network", False)),
        "process": bool(getattr(caps, "process", False)),
        "resources": bool(getattr(caps, "resources", False)),
        "home_isolated": None,
        "inputs_readable": None,
        "inputs_readonly": None,
    }
    limits = {
        "cpu": "unknown", "memory": "unknown", "pids": "unknown",
        "disk_quota": "unknown", "runtime_timeout_seconds": 600,
    }
    interpreter_state = {
        "ready": False, "path": "", "version": "", "reason": reason,
    }
    dependency_state = {
        "ready": False, "usable": False, "status": "unavailable",
        "verified_packages": {}, "unprobed_packages": [],
        "probe_failed_packages": [], "unavailable_packages": {},
        "verified_executables": [], "unavailable_executables": [],
        "reason": reason,
    }
    sandbox_state = {
        "ready": False,
        "backend": getattr(caps, "backend", "none"),
        "version": getattr(caps, "version", ""),
        "directory": bool(getattr(caps, "directory", False)),
        "network": bool(getattr(caps, "network", False)),
        "process": bool(getattr(caps, "process", False)),
        "resources": bool(getattr(caps, "resources", False)),
        "home_isolated": None,
        "mount_verified": False,
        "inputs_readable": None,
        "inputs_readonly": None,
        "readonly_check_failed": False,
        "reason": reason,
    }
    input_states, required_keys, _keyed = _initial_input_states(bindings)
    workspace_state = (
        _workspace_layer(workspace) if workspace is not None
        else {"ready": False, "reason": reason}
    )
    scope_revision = _scope_revision(bindings, workspace) if workspace is not None else ""
    base = RuntimeState(
        code=code, reason=reason, capabilities=capabilities, limits=limits,
        verification_status="FAIL", checked_at=time.time(),
    )
    return _finalize_state(
        base, code=code, reason=reason, capabilities=capabilities,
        interpreter_state=interpreter_state, dependency_state=dependency_state,
        sandbox_state=sandbox_state, input_states=input_states,
        required_keys=required_keys, workspace_state=workspace_state,
        scope_revision=scope_revision,
    )


def _run_mount_probe(
    workspace: Any,
    manifest: RuntimeManifest,
    caps: Any,
    mount_items: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str, str]:
    from vsagent.core.agent.execution.sandbox import Sandbox

    spec = {
        "packages": [],
        "forbidden": [
            str(project_root() / "README.md"),
            str(config_home() / "connection.toml"),
        ],
        "executables": {},
        "write_dirs": [
            str(workspace.work), str(workspace.outputs), str(workspace.tmp)
        ],
        "input_objects": [
            {
                "index": index, "kind": item["object"].kind,
                "path": str(item["path"]),
                "version": item["object"].version,
                "members": list(item["object"].members),
                "entrypoint": item["object"].entrypoint,
            }
            for index, item in enumerate(mount_items)
        ],
    }
    sandbox = Sandbox(workspace, manifest=manifest, capabilities=caps)
    argv = sandbox.wrap_exec(
        SANDBOX_PYTHON, ["-I", "-c", _PROBE_CODE, json.dumps(spec)],
        cwd=getattr(workspace, "work", None),
    )
    returncode, stdout, stderr = _run_capture(argv, timeout=30)
    parsed, parse_error = _parse_probe(stdout)
    return parsed, parse_error, stderr


def _mount_probe(
    workspace: Any,
    manifest: RuntimeManifest,
    caps: Any,
    base_state: RuntimeState,
    bindings: tuple[dict[str, Any], ...],
) -> RuntimeState:
    input_states, required_keys, keyed = _initial_input_states(bindings)
    scope_revision = _scope_revision(bindings, workspace)
    workspace_state = _workspace_layer(workspace)
    mount_items: list[dict[str, Any]] = []
    eviction_failed = False

    def remove_staged(path: Any) -> None:
        nonlocal eviction_failed
        if path is None:
            return
        if not input_contract.evict_staged_path(workspace.inputs, path):
            if os.path.lexists(path):
                eviction_failed = True

    for item in keyed:
        key = item["key"]
        obj = item["object"]
        state = input_states[key]
        required = bool(item.get("required"))
        if obj.state != input_contract.STATE_READY:
            remove_staged(item.get("path"))
            state["impact"] = state.get("impact") or input_contract.impact_text(
                obj.state, required
            )
            continue
        if obj.kind == input_contract.KIND_REGISTERED:
            state["readonly"] = bool(obj.readonly)
            continue
        if obj.kind not in (
            input_contract.KIND_FILE, input_contract.KIND_DIR,
            input_contract.KIND_REPORT_DIR,
        ):
            state.update(
                state=input_contract.STATE_UNSUPPORTED, reason="unsupported_kind",
                impact=input_contract.impact_text(input_contract.STATE_UNSUPPORTED, required),
                readonly=False,
            )
            continue
        path = item.get("path")
        if path is None:
            state.update(
                state=input_contract.STATE_MISSING, reason="staged_path_missing",
                impact=input_contract.impact_text(input_contract.STATE_MISSING, required),
                readonly=False,
            )
            continue
        verification = input_contract.verify_described_path(obj, path)
        if verification.state != input_contract.STATE_READY or (
            obj.kind == input_contract.KIND_REPORT_DIR and not verification.entrypoint_readable
        ):
            if verification.state == input_contract.STATE_READY:
                new_state, new_reason = (
                    input_contract.STATE_MISSING, "report_entrypoint_unreadable"
                )
            else:
                new_state = verification.state
                new_reason = verification.reason or "host_verify_failed"
            state.update(
                state=new_state,
                reason=new_reason,
                impact=input_contract.impact_text(new_state, required),
                readonly=False,
            )
            remove_staged(path)
            continue
        mount_items.append(item)

    readonly_check_failed = False
    mount_ok = True
    ns_ok = True
    probe_error = ""
    for _round in range(4):
        parsed, parse_error, stderr = _run_mount_probe(
            workspace, manifest, caps, mount_items
        )
        if parsed is None:
            probe_error = _sanitize(parse_error or stderr, manifest) or "无输出"
            mount_ok = False
            ns_ok = False
            break
        writes = parsed.get("writes") or {}
        forbidden = parsed.get("forbidden") or {}
        mount_ok = (
            len(writes) == 3
            and all(bool(value) for value in writes.values())
            and len(forbidden) == 2
            and all(not bool(value) for value in forbidden.values())
            and str(parsed.get("home") or "") == SANDBOX_HOME
            and str(parsed.get("prefix") or "") == SANDBOX_RUNTIME_ROOT
        )
        host_pidns = os.readlink("/proc/self/ns/pid")
        host_netns = os.readlink("/proc/self/ns/net")
        ns_ok = (
            bool(parsed.get("pid_ns")) and parsed.get("pid_ns") != host_pidns
            and bool(parsed.get("net_ns")) and parsed.get("net_ns") != host_netns
        )
        if not mount_ok or not ns_ok:
            probe_error = "任务目录挂载、HOME 隔离或命名空间未通过实测"
            break
        rows = parsed.get("inputs") or {}
        failed: list[dict[str, Any]] = []
        for index, item in enumerate(mount_items):
            key = item["key"]
            obj = item["object"]
            state = input_states[key]
            required = bool(item.get("required"))
            row = rows.get(str(index))
            if not isinstance(row, dict):
                new_state, reason = input_contract.STATE_MISSING, "probe_missing"
            else:
                pstate = str(row.get("state") or "")
                perr = str(row.get("error") or "")
                readonly = row.get("readonly") is True
                entry_ok = (
                    obj.kind != input_contract.KIND_REPORT_DIR
                    or bool(row.get("entrypoint_readable"))
                )
                version = str(row.get("version") or "")
                if (
                    pstate == input_contract.STATE_READY and readonly and entry_ok
                    and version == obj.version and row.get("ok")
                ):
                    state.update(
                        state=input_contract.STATE_READY, reason="", impact="",
                        readonly=True, version=version,
                    )
                    continue
                if pstate == input_contract.STATE_READY and not readonly:
                    new_state, reason = input_contract.STATE_DENIED, "readonly_broken"
                elif pstate == input_contract.STATE_READY and not entry_ok:
                    new_state, reason = (
                        input_contract.STATE_MISSING, "report_entrypoint_unreadable"
                    )
                elif pstate == input_contract.STATE_READY and version != obj.version:
                    new_state, reason = input_contract.STATE_CHANGED, "version_mismatch"
                elif pstate in (
                    input_contract.STATE_MISSING, input_contract.STATE_CHANGED,
                    input_contract.STATE_DENIED, input_contract.STATE_UNSUPPORTED,
                ):
                    new_state, reason = pstate, perr or pstate
                else:
                    new_state, reason = input_contract.STATE_DENIED, perr or "probe_failed"
            if reason == "readonly_broken":
                readonly_check_failed = True
            state.update(
                state=new_state, reason=reason,
                impact=input_contract.impact_text(new_state, required),
                readonly=False,
            )
            failed.append(item)
        if not failed:
            break
        failed_keys = {item["key"] for item in failed}
        for item in failed:
            remove_staged(item.get("path"))
        mount_items = [item for item in mount_items if item["key"] not in failed_keys]

    if eviction_failed:
        mount_ok = False
        probe_error = "失效输入未能从有效挂载移除"
    sandbox_layer = dict(base_state.sandbox_state or {})
    interpreter_layer = base_state.interpreter_state or {
        "ready": bool(base_state.interpreter_ready),
        "path": base_state.interpreter,
        "version": base_state.python_version,
        "reason": base_state.reason,
    }
    dependency_layer = base_state.dependency_state or {
        "ready": False, "usable": False, "status": "unavailable",
        "verified_packages": dict(base_state.verified_packages),
        "unprobed_packages": [],
        "probe_failed_packages": [],
        "unavailable_packages": dict(base_state.unavailable_packages),
        "verified_executables": list(base_state.verified_executables),
        "unavailable_executables": list(base_state.unavailable_executables),
        "reason": base_state.reason,
    }
    if not mount_ok or not ns_ok:
        sandbox_layer.update(
            ready=False, mount_verified=False,
            directory=bool(sandbox_layer.get("directory")) and mount_ok,
            network=bool(sandbox_layer.get("network")) and ns_ok,
            process=bool(sandbox_layer.get("process")) and ns_ok,
            inputs_readable=False,
            inputs_readonly=not readonly_check_failed,
            readonly_check_failed=readonly_check_failed,
            reason=probe_error or "任务挂载自检失败",
        )
        capabilities = {**base_state.capabilities, "directory": False}
        if not ns_ok:
            capabilities["network"] = False
            capabilities["process"] = False
        return _finalize_state(
            base_state, code=SANDBOX_UNAVAILABLE,
            reason=f"任务挂载自检失败：{probe_error or '无输出'}",
            capabilities=capabilities,
            interpreter_state=interpreter_layer, dependency_state=dependency_layer,
            sandbox_state=sandbox_layer, input_states=input_states,
            required_keys=required_keys, workspace_state=workspace_state,
            scope_revision=scope_revision,
        )
    required_bad = [
        key for key in sorted(required_keys)
        if input_states[key]["state"] != input_contract.STATE_READY
    ]
    inputs_readable = not required_bad
    inputs_readonly = not readonly_check_failed
    final_ready = bool(
        sandbox_layer.get("ready") and mount_ok and ns_ok and inputs_readonly
    )
    sandbox_layer.update(
        ready=final_ready,
        mount_verified=True,
        directory=bool(sandbox_layer.get("directory")) and mount_ok,
        network=bool(sandbox_layer.get("network")) and ns_ok,
        process=bool(sandbox_layer.get("process")) and ns_ok,
        home_isolated=bool(sandbox_layer.get("home_isolated")),
        inputs_readable=inputs_readable,
        inputs_readonly=inputs_readonly,
        readonly_check_failed=readonly_check_failed,
        reason=(
            "输入只读性检查失败" if readonly_check_failed
            else ("" if final_ready else "隔离验证未通过")
        ),
    )
    capabilities = dict(base_state.capabilities)
    capabilities.update(
        directory=bool(sandbox_layer.get("directory")),
        network=bool(sandbox_layer.get("network")),
        process=bool(sandbox_layer.get("process")),
        home_isolated=bool(sandbox_layer.get("home_isolated")),
        inputs_readable=inputs_readable,
        inputs_readonly=inputs_readonly,
    )
    if readonly_check_failed:
        capabilities["directory"] = False
    if required_bad:
        code = INPUT_UNREADABLE
        reason = "输入在隔离环境中不可读或与描述不一致：" + "、".join(
            f"{key}（{input_states[key]['state']}:"
            f"{input_states[key].get('reason') or 'unreadable'}）"
            for key in required_bad
        )
    elif base_state.code != OK:
        code = base_state.code
        reason = base_state.reason
    else:
        code = OK
        reason = ""
    return _finalize_state(
        base_state, code=code, reason=reason, capabilities=capabilities,
        interpreter_state=interpreter_layer, dependency_state=dependency_layer,
        sandbox_state=sandbox_layer, input_states=input_states,
        required_keys=required_keys, workspace_state=workspace_state,
        scope_revision=scope_revision,
    )

def _copy_state(state: RuntimeState) -> RuntimeState:
    return replace(
        state,
        verified_packages=dict(state.verified_packages),
        unavailable_packages=dict(state.unavailable_packages),
        capabilities=dict(state.capabilities),
        limits=dict(state.limits),
        namespace=dict(state.namespace),
        interpreter_state=copy.deepcopy(state.interpreter_state),
        dependency_state=copy.deepcopy(state.dependency_state),
        sandbox_state=copy.deepcopy(state.sandbox_state),
        input_states=copy.deepcopy(state.input_states),
        workspace_state=copy.deepcopy(state.workspace_state),
        execution_capabilities=copy.deepcopy(state.execution_capabilities),
    )


def _unmounted_state(
    base_state: RuntimeState,
    workspace: Any,
    bindings: tuple[dict[str, Any], ...],
) -> RuntimeState:
    """解释器或静态隔离未通过时仍分层给出输入/工作区，不伪造挂载已验证。"""
    input_states, required_keys, _keyed = _initial_input_states(bindings)
    workspace_state = _workspace_layer(workspace)
    sandbox_layer = copy.deepcopy(base_state.sandbox_state or {})
    sandbox_layer.update(
        mount_verified=False, inputs_readable=None, inputs_readonly=None,
        readonly_check_failed=False,
    )
    interpreter_layer = copy.deepcopy(base_state.interpreter_state or {}) or {
        "ready": bool(base_state.interpreter_ready),
        "path": base_state.interpreter,
        "version": base_state.python_version,
        "reason": base_state.reason,
    }
    dependency_layer = copy.deepcopy(base_state.dependency_state or {}) or {
        "ready": False, "usable": False, "status": "unavailable",
        "verified_packages": dict(base_state.verified_packages),
        "unprobed_packages": [],
        "probe_failed_packages": [],
        "unavailable_packages": dict(base_state.unavailable_packages),
        "verified_executables": list(base_state.verified_executables),
        "unavailable_executables": list(base_state.unavailable_executables),
        "reason": base_state.reason,
    }
    return _finalize_state(
        base_state, code=base_state.code, reason=base_state.reason,
        capabilities=dict(base_state.capabilities),
        interpreter_state=interpreter_layer, dependency_state=dependency_layer,
        sandbox_state=sandbox_layer, input_states=input_states,
        required_keys=required_keys, workspace_state=workspace_state,
        scope_revision=_scope_revision(bindings, workspace),
    )


def runtime_state(workspace: Any) -> RuntimeState:
    """取得当前任务在同一隔离层中验证过的运行时状态。"""
    from vsagent.core.agent.execution import sandbox as sandbox_module

    manifest_error = ""
    try:
        bindings = _workspace_bindings(workspace)
    except (OSError, ToolError, input_contract.InputContractError) as error:
        bindings = ()
        manifest_error = str(error)
    caps = sandbox_module.probe()
    if not (caps.directory and caps.network and caps.process):
        return _base_missing_state(
            SANDBOX_UNAVAILABLE,
            f"隔离后端不可用：{caps.reason}",
            caps, workspace=workspace, bindings=bindings,
        )
    manifest, code, reason = load_manifest(workspace)
    if manifest is None:
        return _base_missing_state(
            code or RUNTIME_MISSING, reason, caps,
            workspace=workspace, bindings=bindings,
        )
    key = _static_key(manifest, caps)
    state = _STATIC_CACHE.get(key)
    if state is None:
        state = _static_probe(manifest, caps)
        _STATIC_CACHE[key] = state
    state = _copy_state(state)
    if not state.interpreter_ready or state.code not in {OK, LIBRARY_UNAVAILABLE}:
        return _unmounted_state(state, workspace, bindings)
    if manifest_error:
        unmounted = _unmounted_state(state, workspace, ())
        return replace(
            unmounted,
            code=INPUT_UNREADABLE,
            reason=manifest_error,
            verification_status="FAIL",
            checked_at=time.time(),
        )
    signature, expected = _input_signature(workspace)
    scope_revision = _scope_revision(expected, workspace)
    identity = (
        str(getattr(workspace, "session_id", "")),
        str(getattr(workspace, "task_id", "")),
        int(getattr(workspace, "attempt", 0) or 0),
    )
    mount_key = (
        str(Path(getattr(workspace, "root")).resolve()),
        manifest.manifest_sha256,
        signature,
        scope_revision,
        identity,
        caps.backend,
        caps.version,
        RUNTIME_PROBE_VERSION,
    )
    mounted = _MOUNT_CACHE.get(mount_key)
    if mounted is None:
        mounted = _mount_probe(workspace, manifest, caps, state, expected)
        _MOUNT_CACHE[mount_key] = mounted
    return _copy_state(mounted)


def _flag_text(label: str, value: Any) -> str:
    if value is True:
        return f"{label}=已验证"
    if value is False:
        return f"{label}=false"
    return f"{label}=unknown"


def capability_text(state: RuntimeState) -> str:
    caps = state.capabilities
    parts = [
        _flag_text("目录隔离", caps.get("directory")),
        _flag_text("网络隔离", caps.get("network")),
        _flag_text("进程隔离", caps.get("process")),
        "资源限制=false（CPU/内存/进程数/磁盘配额=unknown）",
        _flag_text("HOME 隔离", caps.get("home_isolated")),
    ]
    if caps.get("inputs_readable") is not None:
        parts.append(_flag_text("输入可读", caps.get("inputs_readable")))
    if caps.get("inputs_readonly") is not None:
        parts.append(_flag_text("输入只读", caps.get("inputs_readonly")))
    if state.unavailable_packages:
        parts.append(
            "不可用库：" + "、".join(
                f"{name}（{state.unavailable_packages[name]}）"
                for name in sorted(state.unavailable_packages)
            )
        )
    if state.unavailable_executables:
        parts.append("缺失程序：" + "、".join(state.unavailable_executables))
    if state.code != OK:
        detail = state.reason
        if state.manifest is not None:
            detail = _sanitize(detail, state.manifest)
        parts.append(f"环境验收=FAIL（{state.code}：{detail}）")
    else:
        parts.append("环境验收=PASS")
    return "；".join(parts)


def validate_output(
    path: Any,
    *,
    expected_sha256: str = "",
    expected_size: int | None = None,
) -> tuple[str, str]:
    """Verify a produced file without widening permissions or guessing content."""
    target = Path(path)
    try:
        if target.is_symlink() or not target.is_file():
            return OUTPUT_INVALID, "输出不存在或不是普通文件"
        data = target.read_bytes()
    except OSError as error:
        return OUTPUT_INVALID, f"输出无法读取：{type(error).__name__}"
    if expected_size is not None and len(data) != int(expected_size):
        return OUTPUT_INVALID, "输出长度与预期不一致"
    if expected_sha256:
        actual = hashlib.sha256(data).hexdigest()
        if actual != str(expected_sha256):
            return OUTPUT_INVALID, "输出摘要与预期不一致"
    return OK, ""


def dynamic_environment_lines(state: RuntimeState, active_scope: str) -> str:
    """RT5-02 产品原文 A：只展示同沙箱核验后的能力，不发送占位符。"""
    interp = (
        f"{state.interpreter}（Python {state.python_version}）"
        if state.interpreter_ready and state.interpreter
        else f"不可用（{state.code}）"
    )
    libs = "、".join(
        f"{name} {version}" for name, version in sorted(state.verified_packages.items())
    ) or "无"
    executables = "、".join(state.verified_executables) or "无"
    scope = str(active_scope or "").strip() or "无（未覆盖）"
    lines = [
        f"本次可用 Python　{interp}",
        f"已验证可导入的库　{libs}",
        f"已获准的命令行程序　{executables}",
        f"隔离能力与未验证限制　{capability_text(state)}",
        f"当前授权范围　{scope}",
    ]
    for key in sorted(state.input_states):
        row = state.input_states.get(key) or {}
        if str(row.get("state") or "") == input_contract.STATE_READY:
            continue
        ref = str(row.get("ref") or key)
        kind = str(row.get("kind") or input_contract.KIND_UNAVAILABLE)
        current = str(row.get("state") or input_contract.STATE_MISSING)
        impact = str(row.get("impact") or "").strip()
        sentence = f"输入 {ref} 的类型为 {kind}，当前状态为 {current}。"
        if impact:
            sentence += impact + ("" if impact.endswith("。") else "。")
        sentence += "仅使用已验证且获准的输入。必要资料不可读取时说明缺口，继续不依赖它的工作。"
        lines.append(sentence)
    lines.append(
        "只使用本次确认可用的运行环境。缺少必要能力时，说明影响并继续能够独立完成的工作。"
        "不要自行安装软件、改变系统配置或切换到未经验证的解释器。"
    )
    return "\n".join(lines)


__all__ = [
    "EXECUTION_FAILED",
    "INPUT_UNREADABLE",
    "LIBRARY_UNAVAILABLE",
    "MANIFEST_ENV",
    "OUTPUT_INVALID",
    "OK",
    "PackageSpec",
    "RUNTIME_MISSING",
    "SANDBOX_BASE_ROOT",
    "SANDBOX_HOME",
    "SANDBOX_PYTHON",
    "SANDBOX_RUNTIME_ROOT",
    "SANDBOX_UNAVAILABLE",
    "RuntimeManifest",
    "RuntimeState",
    "capability_text",
    "clear_cache",
    "dynamic_environment_lines",
    "load_manifest",
    "manifest_for_workspace",
    "resolve_executables",
    "runtime_state",
    "validate_output",
]
