"""任务文件范围：只允许本次输入、工作区、交付区、临时区与获准参考。

范围由 `workspace.workspace_for` 给出，身份来自真实会话；不再使用
`.probe/pocket-tasks` 这类仓库内目录，也不采用模型提供的授权根。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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

    def _read_roots(self) -> tuple[Path, ...]:
        roots = [self.writable, self.references]
        if self.outputs is not None:
            roots.append(self.outputs)
        if self.tmp is not None:
            roots.append(self.tmp)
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
            if key not in REFERENCE_NAMES:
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
            return False, "仅允许修改本次任务的工作、交付与临时目录"
        if name == "grep" and not (target.is_file() or target.is_dir()):
            return False, "检索目标需要是本任务内的文件或目录"
        reference_root = self.references.resolve()
        if target.is_relative_to(reference_root):
            if target.parent == reference_root and target.name in REFERENCE_NAMES and target.is_file():
                return True, ""
            return False, "参考资料未列入本次可读目录"
        if any(target.is_relative_to(root) for root in self._read_roots()):
            if self._symlink_parent(candidate, self._read_roots()):
                return False, "读取路径含符号链接"
            return True, ""
        if target in {path.resolve() for path in self.inputs} and target.is_file():
            return True, ""
        return False, "仅允许读取本次输入、任务目录或获准参考资料"


def scope_for(session: Session, workspace_root: Path) -> PocketScope:
    """按真实会话身份取范围；任务会话用工作空间，根会话保留项目维护目录。"""
    from vsagent.core.agent.execution.workspace import workspace_for

    task = workspace_for(session, workspace_root)
    if task is not None:
        return PocketScope(
            workspace=task.root,
            writable=task.work,
            references=task.references,
            inputs=task.input_paths(),
            outputs=task.outputs,
            tmp=task.tmp,
        )
    root = workspace_root.resolve()
    references = (rules_home(root) / "references").resolve()
    return PocketScope(root, root, references, (), root / "outputs", root / "tmp")


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def output_snapshot(scope: PocketScope) -> dict[str, str]:
    """只统计本任务工作目录的普通文件，跨任务和原始输入不会进入产物清单。"""
    if not scope.writable.is_dir():
        return {}
    return {
        str(path.relative_to(scope.writable)): file_digest(path)
        for path in sorted(scope.writable.rglob("*"))
        if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(scope.writable)
    }
