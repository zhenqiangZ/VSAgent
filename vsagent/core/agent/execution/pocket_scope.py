from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vsagent.core.agent.roles.prompt import POCKET_REFERENCE_TOPICS, rules_directory, rules_home
from vsagent.core.agent.tools import ToolError
from vsagent.core.models import PartType, Session

FILE_TOOLS = frozenset({"read", "grep", "write", "patch"})
REFERENCE_NAMES = frozenset(name for name, _description in POCKET_REFERENCE_TOPICS)
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]+\Z")


@dataclass(frozen=True)
class PocketScope:
    workspace: Path
    writable: Path
    references: Path
    inputs: tuple[Path, ...]

    def permitted(self, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        if name not in FILE_TOOLS:
            return True, ""
        raw = arguments.get("path")
        if name == "grep" and raw is None:
            return False, "Pocket 检索必须指定本任务内的文件或目录"
        if not isinstance(raw, str) or not raw.strip():
            return False, "Pocket 文件操作需要明确路径"
        if name == "read" and raw.startswith("references/"):
            key = raw.removeprefix("references/")
            if key in REFERENCE_NAMES and self.references.is_relative_to(self.workspace) and not (
                (rules_directory(self.workspace) / "rules").is_symlink() or
                (rules_home(self.workspace) / "references").is_symlink()
            ):
                source = self.references / key
                if source.is_file() and not source.is_symlink() and source.resolve().parent == self.references:
                    return True, ""
            return False, "参考资料未列入本次可读目录"
        given = Path(raw).expanduser()
        candidate = given if given.is_absolute() else self.workspace / given
        if candidate.is_symlink():
            return False, "不能访问符号链接"
        target = candidate.resolve()
        # grep 原生递归会跟随目录中的链接，限定单文件才能保证目录检查与实际读取一致。
        if name == "grep" and not target.is_file():
            return False, "Pocket 检索需要指定本任务可读的单个文件"
        if name in {"write", "patch"}:
            if target.is_relative_to(self.writable) and target != self.writable and not any(
                parent.is_symlink() for parent in (candidate, *candidate.parents) if parent.is_relative_to(self.writable)
            ):
                return True, ""
            return False, "仅允许修改本次任务的程序副本与输出"
        if target.is_relative_to(self.writable) and not any(
            parent.is_symlink() for parent in (candidate, *candidate.parents) if parent.is_relative_to(self.writable)
        ):
            return True, ""
        if target in self.inputs and target.is_file() and not any(
            parent.is_symlink() for parent in (candidate, *candidate.parents) if parent.is_relative_to(self.workspace)
        ):
            return True, ""
        if name == "read" and self.references.is_relative_to(self.workspace) and target.parent == self.references and target.name in REFERENCE_NAMES and target.is_file() and not (
            (rules_directory(self.workspace) / "rules").is_symlink() or
            (rules_home(self.workspace) / "references").is_symlink()
        ):
            return True, ""
        return False, "仅允许读取本次输入、任务目录或获准参考资料"


def scope_for(session: Session, workspace_root: Path) -> PocketScope:
    """从真实会话身份和当前用户附件建立文件范围，不采用模型提供的授权根。"""
    root = workspace_root.resolve()
    raw_id = str(session.logical_task_id or session.task_id or session.id)
    if not _SAFE_ID.fullmatch(session.id):
        raise ToolError("Pocket 会话标识不能作为安全目录名")
    if not _SAFE_ID.fullmatch(raw_id):
        raw_id = hashlib.sha256(raw_id.encode()).hexdigest()[:24]
    writable = root / ".probe" / "pocket-tasks" / session.id / raw_id
    if writable.resolve() != writable or any(path.is_symlink() for path in (writable, *writable.parents) if path.is_relative_to(root)):
        raise ToolError("Pocket 任务目录含符号链接")
    references = (rules_home(root) / "references").resolve()
    inputs: list[Path] = []
    for message in session.messages:
        if message.role != "user":
            continue
        for part in message.parts:
            if part.type is PartType.FILE and part.file_path:
                original = Path(part.file_path).expanduser()
                path = original.resolve()
                if original.is_file() and not original.is_symlink():
                    inputs.append(path)
    return PocketScope(root, writable, references, tuple(dict.fromkeys(inputs)))


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def output_snapshot(scope: PocketScope) -> dict[str, str]:
    """只统计本任务目录的普通文件，跨任务和原始输入不会进入产物清单。"""
    if not scope.writable.is_dir():
        return {}
    return {
        str(path.relative_to(scope.writable)): file_digest(path)
        for path in sorted(scope.writable.rglob("*"))
        if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(scope.writable)
    }

