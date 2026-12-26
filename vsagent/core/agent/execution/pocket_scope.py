"""任务文件范围：只允许本次输入、工作区、交付区、临时区与获准参考。

范围由 `workspace.workspace_for` 给出，身份来自真实会话；不再使用
`.probe/pocket-tasks` 这类仓库内目录，也不采用模型提供的授权根。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vsagent.core.agent.permission import reference_topics as _role_reference_topics
from vsagent.core.agent.roles.prompt import POCKET_REFERENCE_TOPICS, rules_home
from vsagent.core.agent.tools import ToolError
from vsagent.core.models import Session

FILE_TOOLS = frozenset({"read", "grep", "write", "patch"})
REFERENCE_NAMES = frozenset(name for name, _description in POCKET_REFERENCE_TOPICS)

@dataclass(frozen=True)
class PocketScope:
    """一次任务的文件范围。字段名沿用 Pocket 的旧称，语义是任务工作区。"""

    workspace: Path
    writable: Path
    references: Path
    inputs: tuple[Path, ...]
    outputs: Path | None = None
    tmp: Path | None = None
    role: str = ""
    # 根会话可读的本家族子任务报告目录：报告是框架写出的只读产物，父会话
    # 需要用 read 取细节，但它不在任务工作区里，不能靠普通输入范围放行。
    reports: Path | None = None

    def reference_names(self) -> frozenset[str]:
        """本角色获准的只读参考主题；空角色按根会话 `principal` 处理。

        唯一来源是 `permission.reference_topics`：实际文件、权限判定与
        展示用同一份映射，角色没有映射时不发布任何参考。
        """
        topics = _role_reference_topics(self.role, root=self.workspace)
        if not topics:
            return frozenset()
        return frozenset(name for name, _description in topics)

    def _read_roots(self) -> tuple[Path, ...]:
        roots = [self.writable, self.references]
        if self.outputs is not None:
            roots.append(self.outputs)
        if self.tmp is not None:
            roots.append(self.tmp)
        if self.reports is not None:
            roots.append(self.reports)
        return tuple(dict.fromkeys(path.resolve() for path in roots))

    def _write_roots(self) -> tuple[Path, ...]:
        roots = [self.writable]
        if self.outputs is not None:
            roots.append(self.outputs)
        if self.tmp is not None:
            roots.append(self.tmp)
        return tuple(dict.fromkeys(path.resolve() for path in roots))

    def read_path(self, raw: str) -> Path:
        """把模型给的路径解析成实际要打开的文件；`references/` 映射到只读副本。"""
        text = str(raw or "").strip()
        if text == "references":
            return self.references.resolve()
        if text.startswith("references/"):
            key = text.removeprefix("references/")
            if key not in self.reference_names():
                raise ToolError("参考资料未列入本次可读目录")
            if self.references.is_symlink():
                raise ToolError("参考资料目录是符号链接")
            source = self.references / key
            if source.is_symlink():
                raise ToolError("参考资料是符号链接")
            return source.resolve()
        given = Path(text).expanduser()
        candidate = given if given.is_absolute() else self.writable / given
        if candidate.is_symlink():
            raise ToolError("不能访问符号链接")
        return candidate.resolve()

    def write_path(self, raw: str) -> Path:
        text = str(raw or "").strip()
        if text.startswith("references/"):
            raise ToolError("参考资料只读，不能修改")
        given = Path(text).expanduser()
        candidate = given if given.is_absolute() else self.writable / given
        if candidate.is_symlink():
            raise ToolError("不能访问符号链接")
        return candidate.resolve()

    def _symlink_parent(self, candidate: Path, roots: tuple[Path, ...]) -> bool:
        for parent in (candidate, *candidate.parents):
            if parent in roots:
                break
            if parent.is_symlink():
                return True
        return False

    @staticmethod
    def _input_symlink(root: Path, target: Path) -> bool:
        current = target
        while current != root and root in current.parents:
            if current.is_symlink():
                return True
            current = current.parent
        return root.is_symlink()

    def permitted(self, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        if name not in FILE_TOOLS:
            return True, ""
        raw = arguments.get("path")
        if name == "grep" and raw is None:
            return False, "检索必须指定本任务内的文件或目录"
        if not isinstance(raw, str) or not raw.strip():
            return False, "文件操作需要明确路径"
        try:
            target = self.read_path(raw) if name in {"read", "grep"} else self.write_path(raw)
        except ToolError as error:
            return False, str(error)
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = self.writable / candidate
        if candidate.is_symlink():
            return False, "不能访问符号链接"
        if name in {"write", "patch"}:
            if any(target.is_relative_to(root) and target != root for root in self._write_roots()):
                if self._symlink_parent(candidate, self._write_roots()):
                    return False, "工作区路径含符号链接"
                return True, ""
            # 解析后落到任务目录之外的链接（父目录指向外部）与「路径含链接」
            # 是两件事：后者优先说明原因，避免把越界链接当成普通越界。
            if self._symlink_parent(candidate, self._write_roots()):
                return False, "工作区路径含符号链接"
            return False, "仅允许修改本次任务的工作、交付与临时目录"
        if name == "grep" and not (target.is_file() or target.is_dir()):
            return False, "检索目标需要是本任务内的文件或目录"
        reference_root = self.references.resolve()
        if target.is_relative_to(reference_root):
            if (
                target.parent == reference_root
                and target.name in self.reference_names()
                and target.is_file()
            ):
                return True, ""
            return False, "参考资料未列入本次可读目录"
        if any(target.is_relative_to(root) for root in self._read_roots()):
            if self._symlink_parent(candidate, self._read_roots()):
                return False, "读取路径含符号链接"
            return True, ""
        for entry in self.inputs:
            allowed = entry.resolve()
            if target == allowed:
                if allowed.is_symlink():
                    return False, "不能访问符号链接"
                return True, ""
            if allowed.is_dir() and target.is_relative_to(allowed):
                if self._input_symlink(allowed, target):
                    return False, "读取路径含符号链接"
                return True, ""
        return False, "仅允许读取本次输入、任务目录或获准参考资料"


def scope_for(session: Session, workspace_root: Path, ledger: Any = None) -> PocketScope:
    """按真实会话身份取范围；任务会话用工作空间，根会话保留项目维护目录。"""
    from vsagent.core.agent.execution.workspace import workspace_for

    role = str(getattr(session, "agent_role", "") or "").strip()
    if not role and int(getattr(session, "depth", 0) or 0) <= 0:
        role = "principal"
    task = workspace_for(session, workspace_root, ledger=ledger)
    if task is not None:
        reports = None
        family = str(getattr(session, "family_id", "") or "").strip()
        if family and not getattr(session, "is_subagent", False):
            from vsagent.core.agent.execution.reports import report_root

            reports = (report_root() / family).resolve()
        return PocketScope(
            workspace=task.root,
            writable=task.work,
            references=task.references,
            inputs=task.input_paths(),
            outputs=task.outputs,
            tmp=task.tmp,
            role=role,
            reports=reports,
        )
    root = workspace_root.resolve()
    references = (rules_home(root) / "references").resolve()
    return PocketScope(root, root, references, (), root / "outputs", root / "tmp", role=role)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# 路径 -> (size, mtime_ns, sha256)。只作为同一循环实例内的性能缓存；
# 文件元数据变化时重算摘要，不跨进程当作事实来源。
SnapshotCache = dict[str, tuple[int, int, str]]


def _cached_digest(path: Path, cache: SnapshotCache | None) -> str | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    if cache is not None:
        cached = cache.get(key)
        if cached is not None and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
            return cached[2]
    try:
        digest = file_digest(path)
    except OSError:
        return None
    if cache is not None:
        cache[key] = (stat.st_size, stat.st_mtime_ns, digest)
    return digest


def _snapshot_root(
    root: Path | None,
    prefix: str,
    cache: SnapshotCache | None,
    *,
    exclude: Path | None = None,
) -> dict[str, str]:
    if root is None or not root.is_dir():
        return {}
    root_resolved = root.resolve()
    excluded = exclude.resolve() if exclude is not None else None
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root_resolved):
            continue
        if excluded is not None and resolved.is_relative_to(excluded):
            continue
        digest = _cached_digest(path, cache)
        if digest is None:
            continue
        try:
            rel = str(path.relative_to(root)).replace("\\", "/")
        except ValueError:
            continue
        out[f"{prefix}{rel}"] = digest
    return out


def output_snapshot(scope: PocketScope, cache: SnapshotCache | None = None) -> dict[str, str]:
    """只统计本任务工作目录的普通文件，跨任务和原始输入不会进入产物清单。"""
    return _snapshot_root(scope.writable, "", cache)


def workspace_snapshot(scope: PocketScope, cache: SnapshotCache | None = None) -> dict[str, str]:
    """统计任务工作区与交付目录；键带 work/、outputs/ 区域前缀。

    覆盖 bash 脚本直接写出的文件，和 write/patch 的路径视图一致。只收
    普通文件，不跟随符号链接，也不创建不存在的目录。
    """
    outputs = getattr(scope, "outputs", None)
    writable_resolved = scope.writable.resolve()
    outputs_resolved = outputs.resolve() if outputs is not None else None
    exclude = (
        outputs_resolved
        if outputs_resolved is not None and outputs_resolved.is_relative_to(writable_resolved)
        else None
    )
    snapshot = _snapshot_root(scope.writable, "work/", cache, exclude=exclude)
    if outputs is not None and outputs_resolved != writable_resolved:
        snapshot.update(_snapshot_root(outputs, "outputs/", cache))
    return snapshot
