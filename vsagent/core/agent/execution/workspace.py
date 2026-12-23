"""科研任务的工作空间：输入、工作目录、交付目录与临时目录。

任务身份来自真实会话（会话号 / 任务号 / 尝试号），不来自模型给的路径，也不改
进程全局 cwd。目录固定在 `~/.vsagent/workspaces/<session>/<task>/<attempt>/`：

    inputs/     本次明确授权的附件副本（只读）
    work/       程序、中间结果与工作副本（可写）
    outputs/    交付文件（可写，登记从这里发布）
    tmp/        临时文件（可写，任务结束可清）
    references/ 获准参考主题的只读副本

原始附件在授权时复制到 inputs；之后的读写都以副本为准。没被授权的父目录、
其他任务目录和应用源码都不在范围内。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vsagent.core.agent.roles.prompt import POCKET_REFERENCE_TOPICS, rules_home
from vsagent.core.agent.tools import ToolError
from vsagent.core.models import PartType, Session
from vsagent.core.paths import project_root, workspaces_root

SAFE_ID = re.compile(r"[A-Za-z0-9_.-]+\Z")
REFERENCE_NAMES = frozenset(name for name, _description in POCKET_REFERENCE_TOPICS)
INPUT_LIMIT_BYTES = 512 * 1024 * 1024


def workspaces_home() -> Path:
    """任务工作空间的根。测试用 `VSA_WORKSPACES_ROOT` 换到临时目录。"""
    override = os.environ.get("VSA_WORKSPACES_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return workspaces_root().resolve()


def _safe_id(value: str, label: str = "") -> str:
    text = str(value or "").strip()
    if not text:
        text = "default"
    if SAFE_ID.fullmatch(text):
        return text
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def is_task_workspace(session: Session) -> bool:
    """这个会话是否使用任务工作空间。

    子会话默认使用；根会话默认是软件维护工作目录。需要科研隔离的主控可以用
    `workspace_mode="task"` 显式打开，避免把日常开发也塞进任务目录。
    """
    mode = str(getattr(session, "workspace_mode", "") or "").strip()
    if mode == "task":
        return True
    if mode == "project":
        return False
    return bool(getattr(session, "is_subagent", False))


def _declared_inputs(session: Session) -> list[Path]:
    """本次明确授权的附件与委派引用；不把历史附件或父目录自动带进来。

    委派引用只在本次任务创建时写入 `input_refs`，优先用它；没有结构化引用时
    只看最后一条用户消息里的附件，避免把上一任务的旧文件复制进新工作区。
    """
    found: list[Path] = []
    for value in (getattr(session, "input_refs", {}) or {}).values():
        text = str(value or "").strip()
        if not text:
            continue
        candidate = Path(text).expanduser()
        if candidate.is_file():
            found.append(candidate)
    if found:
        return list(dict.fromkeys(found))
    for message in reversed(session.messages):
        if message.role != "user":
            continue
        for part in message.parts:
            if part.type is PartType.FILE and part.file_path:
                candidate = Path(part.file_path).expanduser()
                if candidate.is_file():
                    found.append(candidate)
        break
    return list(dict.fromkeys(found))


def _copy_input(source: Path, folder: Path, used: set[str]) -> Path | None:
    source = source.expanduser()
    try:
        if source.is_symlink() or not source.is_file():
            return None
        if source.stat().st_size > INPUT_LIMIT_BYTES:
            return None
    except OSError:
        return None
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", source.name)[:80] or "input"
    stem, suffix = Path(name).stem, Path(name).suffix
    candidate = folder / name
    if name in used:
        candidate = folder / f"{stem}-{hashlib.sha256(str(source).encode()).hexdigest()[:8]}{suffix}"
    used.add(candidate.name)
    try:
        if candidate.exists():
            try:
                os.chmod(candidate, 0o644)
            except OSError:
                pass
        if not candidate.exists() or candidate.read_bytes() != source.read_bytes():
            shutil.copyfile(source, candidate)
        os.chmod(candidate, 0o444)
        return candidate
    except OSError:
        return None




@dataclass(frozen=True)
class TaskWorkspace:
    """一个任务尝试的目录与只读输入。"""

    session_id: str
    task_id: str
    attempt: int
    root: Path
    inputs: Path
    work: Path
    outputs: Path
    tmp: Path
    references: Path
    input_sources: tuple[Path, ...] = ()
    reference_files: tuple[str, ...] = ()
    project: Path = Path(".")

    @property
    def owner(self) -> dict[str, Any]:
        return {"session": self.session_id, "task": self.task_id, "attempt": self.attempt}

    def ensure(self) -> "TaskWorkspace":
        """创建目录、写所有权标记、复制授权输入与参考主题。"""
        root = self.root
        if root.is_symlink() or self.work.is_symlink() or self.references.is_symlink():
            raise ToolError("任务工作空间包含符号链接，拒绝使用")
        for folder in (root, self.inputs, self.work, self.outputs, self.tmp):
            folder.mkdir(parents=True, exist_ok=True)
            if folder.is_symlink():
                raise ToolError(f"任务工作空间目录是符号链接：{folder}")
        marker = root / "owner.json"
        if marker.is_file():
            try:
                saved = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = {}
            if saved and saved != self.owner:
                raise ToolError("任务工作空间属于另一个任务，拒绝复用")
        marker.write_text(json.dumps(self.owner, ensure_ascii=False), encoding="utf-8")
        # 首次创建可能早于附件复制；把目录临时恢复可写，复制完再收回只读。
        try:
            os.chmod(self.inputs, 0o755)
        except OSError:
            pass
        manifest_path = root / "inputs.json"
        copied: list[str] = []
        if manifest_path.is_file():
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                copied = [str(item) for item in raw if str(item)] if isinstance(raw, list) else []
            except (OSError, ValueError):
                copied = []
        used = {path.name for path in self.inputs.iterdir() if path.is_file()}
        for source in self.input_sources:
            key = str(source.expanduser().resolve())
            if key in copied:
                continue
            if _copy_input(source, self.inputs, used) is not None:
                copied.append(key)
        manifest_path.write_text(json.dumps(copied, ensure_ascii=False), encoding="utf-8")
        os.chmod(self.inputs, 0o555)
        return self

    def input_paths(self) -> tuple[Path, ...]:
        if not self.inputs.is_dir():
            return ()
        return tuple(sorted(path for path in self.inputs.iterdir() if path.is_file()))

    def reference_names(self) -> tuple[str, ...]:
        if not self.references.is_dir():
            return ()
        return tuple(
            sorted(
                path.name
                for path in self.references.iterdir()
                if path.name in REFERENCE_NAMES and path.is_file() and not path.is_symlink()
            )
        )

    def env_text(self) -> str:
        """任务环境模板。只列真实存在且获准的位置，空项明确说明。"""
        inputs = "、".join(str(path) for path in self.input_paths()) or "无（没有收到附件）"
        references = "、".join(self.reference_names()) or "无"
        return (
            f"本次可用输入为 {inputs}。\n"
            f"当前工作目录为 {self.work}，交付目录为 {self.outputs}。\n"
            f"可按需读取的参考主题为 {references}。\n"
            "从已知输入开始。原始输入与参考资料只读，程序和临时副本写入工作目录。"
            "只将需要交付的结果放入交付目录。缺少必要输入时明确指出缺口，"
            "不从其他任务中寻找同名替代文件。"
        )

    def cleanup_tmp(self) -> None:
        """只清本次自建的临时目录；工作、输入、输出与参考都保留。"""
        if not self.tmp.is_dir():
            return
        for path in self.tmp.iterdir():
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except OSError:
                continue


def workspace_for(session: Session, project: Path | None = None) -> TaskWorkspace | None:
    """按真实会话身份取任务工作空间；非任务会话返回 None。"""
    if not is_task_workspace(session):
        return None
    project_root_path = (project or project_root()).resolve()
    base = workspaces_home()
    session_id = _safe_id(session.id)
    task_id = _safe_id(session.logical_task_id or session.task_id or "task")
    attempt = max(1, int(getattr(session, "task_attempt", 0) or 1))
    root = base / session_id / task_id / str(attempt)
    workspace = TaskWorkspace(
        session_id=session.id,
        task_id=str(session.logical_task_id or session.task_id or "task"),
        attempt=attempt,
        root=root,
        inputs=root / "inputs",
        work=root / "work",
        outputs=root / "outputs",
        tmp=root / "tmp",
        references=rules_home(project_root_path) / "references",
        input_sources=tuple(_declared_inputs(session)),
        project=project_root_path,
    )
    return workspace.ensure()


