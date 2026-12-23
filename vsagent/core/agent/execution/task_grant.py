"""Task-scoped approvals for the current execution.

The legacy family authorization in :mod:`vsagent.core.agent.authorization`
is kept for software-maintenance sessions.  A task workspace gets a different
kind of grant: it is valid only for the current session, logical task, attempt,
role, tool and verified execution capabilities.  It is held in the loop's
memory, never serialized into a session, so closing the task or restarting the
process drops it.

The dialog must not show this option unless :func:`request_for` returns a
scope.  In particular, a task that has no working sandbox cannot obtain a
persistent grant for arbitrary Bash commands.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any

from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.execution.sandbox import SandboxCapabilities, probe
from vsagent.core.agent.execution.workspace import is_task_workspace
from vsagent.core.agent.permission import TASK_GRANT_TOOLS
from vsagent.core.agent.tools import ToolError
from vsagent.core.models import Session
from vsagent.core.paths import project_root

TASK_GRANT_HOURS = 8.0
STATUS_ACTIVE = "active"


def _role(session: Session) -> str:
    role = str(getattr(session, "agent_role", "") or "").strip()
    if role:
        return role
    return "principal" if session.depth <= 0 else ""


def _task_id(session: Session) -> str:
    return str(session.logical_task_id or session.task_id or "task")


def _attempt(session: Session) -> int:
    return max(1, int(getattr(session, "task_attempt", 0) or 1))


def _operation(tool: str) -> str:
    if tool == "bash":
        return "execute"
    if tool == "register_artifact":
        return "publish"
    return "write"


def key(session: Session, tool: str) -> str:
    """Stable key for one task/role/tool grant in this process."""
    return "|".join(
        (
            session.id,
            _task_id(session),
            str(_attempt(session)),
            _role(session),
            tool,
        )
    )


def _capabilities(tool: str) -> dict[str, Any]:
    if tool == "bash":
        return probe().as_dict()
    return SandboxCapabilities(
        backend="task-scope",
        directory=True,
        network=False,
        process=False,
        resources=False,
        reason="文件工具由 PocketScope 控制；Bash 需另验后端",
    ).as_dict()


def capability_text(capabilities: dict[str, Any]) -> str:
    """Human-readable capability summary for the authorization dialog."""
    backend = str(capabilities.get("backend") or "none")
    flags = [
        label
        for key, label in (
            ("directory", "目录"),
            ("network", "网络"),
            ("process", "进程"),
            ("resources", "资源"),
        )
        if capabilities.get(key)
    ]
    if not flags:
        return f"{backend}（未验证隔离能力）"
    return f"{backend}（{'/'.join(flags)}；资源限制未实施）"


def _supported(session: Session, tool: str) -> bool:
    if not is_task_workspace(session):
        return False
    if str(getattr(session, "agent_name", "") or "") == "Plan":
        return False
    if tool not in TASK_GRANT_TOOLS:
        return False
    if tool == "bash":
        caps = probe()
        # A task-wide arbitrary-command grant needs a real directory and
        # network namespace.  A cwd-only fallback is not isolation.
        return bool(caps.directory and caps.network and caps.process)
    return True


def request_for(session: Session, tool: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Build the task-scope dialog data, or ``None`` when unsupported.

    The scope is computed from the real session, workspace mode and current
    backend, not from a model-supplied path string.
    """
    if not _supported(session, tool):
        return None
    try:
        scope = scope_for(session, project_root())
    except (ToolError, OSError, ValueError):
        return None
    capabilities = _capabilities(tool)
    if tool == "bash" and not (
        capabilities.get("directory")
        and capabilities.get("network")
        and capabilities.get("process")
    ):
        return None
    if tool in {"write", "patch", "register_artifact"} and not _path_allowed(
        session, tool, arguments
    ):
        return None
    writable = [scope.writable, scope.outputs, scope.tmp]
    roots = tuple(str(path) for path in writable if path is not None)
    inputs = tuple(str(path) for path in scope.inputs)
    request_id = hashlib.sha256(
        f"{session.id}|{_task_id(session)}|{_attempt(session)}|{_role(session)}|{tool}".encode(
            "utf-8"
        )
    ).hexdigest()[:16]
    return {
        "request_id": request_id,
        "session_id": session.id,
        "root_id": session.family_id,
        "task_id": _task_id(session),
        "attempt": _attempt(session),
        "role": _role(session),
        "tool": tool,
        "operation": _operation(tool),
        "goal": (session.task_state.goal.strip() or session.title),
        "readonly_inputs": list(inputs),
        "writable_roots": list(roots),
        "verified_capabilities": capabilities,
        "capability_text": capability_text(capabilities),
        "network": False,
        "cost": False,
        "arguments": dict(arguments),
    }


@dataclass(frozen=True)
class TaskGrant:
    """A task-scoped approval; never serialized into ``Session``."""

    grant_id: str
    subject: str
    root_id: str
    session_id: str
    task_id: str
    attempt: int
    role: str
    tool: str
    operation: str
    readonly_inputs: tuple[str, ...]
    writable_roots: tuple[str, ...]
    capabilities: dict[str, Any]
    network: bool
    cost: bool
    created_at: float
    expires_at: float
    status: str = STATUS_ACTIVE

    def as_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "subject": self.subject,
            "root_id": self.root_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "attempt": self.attempt,
            "role": self.role,
            "tool": self.tool,
            "operation": self.operation,
            "readonly_inputs": list(self.readonly_inputs),
            "writable_roots": list(self.writable_roots),
            "capabilities": dict(self.capabilities),
            "network": self.network,
            "cost": self.cost,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status,
        }


def create(request: dict[str, Any], *, hours: float = TASK_GRANT_HOURS) -> TaskGrant:
    now = time.time()
    return TaskGrant(
        grant_id=f"task-grant-{request['request_id']}",
        subject=str(request["session_id"]),
        root_id=str(request["root_id"]),
        session_id=str(request["session_id"]),
        task_id=str(request["task_id"]),
        attempt=int(request["attempt"]),
        role=str(request["role"]),
        tool=str(request["tool"]),
        operation=str(request["operation"]),
        readonly_inputs=tuple(str(item) for item in request.get("readonly_inputs") or ()),
        writable_roots=tuple(str(item) for item in request.get("writable_roots") or ()),
        capabilities=dict(request.get("verified_capabilities") or {}),
        network=bool(request.get("network", False)),
        cost=bool(request.get("cost", False)),
        created_at=now,
        expires_at=now + hours * 3600,
    )


def license_text(grant: TaskGrant) -> str:
    return (
        f"当前任务授权 {grant.tool}（{grant.role}，attempt {grant.attempt}，"
        f"{grant.expires_at - time.time():.0f} 秒内有效）"
    )


def _current_capabilities(tool: str) -> dict[str, Any]:
    return _capabilities(tool)


def _path_allowed(session: Session, tool: str, arguments: dict[str, Any]) -> bool:
    raw = arguments.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        scope = scope_for(session, project_root())
        target = scope.write_path(raw)
        permitted, _reason = scope.permitted("write", {"path": str(target)})
        if not permitted or target == scope.workspace:
            return False
        if tool == "register_artifact" and not target.is_file():
            return False
        return True
    except (ToolError, OSError, ValueError):
        return False


def current(
    grant: TaskGrant,
    session: Session,
    tool: str | None = None,
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    """Check identity, task version, expiry and live capabilities.

    This deliberately does not inspect a path argument; :func:`allows` adds
    that check for the file tools.  The dynamic prompt uses this half-check so
    it can say a task grant exists without needing the next call's arguments.
    """
    moment = time.time() if now is None else now
    if grant.status != STATUS_ACTIVE:
        return False, "任务授权已撤销"
    if grant.expires_at <= moment:
        return False, "任务授权已过期"
    if grant.session_id != session.id:
        return False, "任务授权属于另一个会话"
    if grant.root_id != session.family_id:
        return False, "任务授权属于另一个根会话"
    if grant.task_id != _task_id(session):
        return False, "授权是给另一个任务的"
    if grant.attempt != _attempt(session):
        return False, "任务尝试次数已经变化"
    if grant.role != _role(session):
        return False, "任务角色已经变化"
    if tool is not None and grant.tool != tool:
        return False, f"{tool} 不在任务授权范围内"
    check_tool = tool or grant.tool
    live = _current_capabilities(check_tool)
    if grant.capabilities.get("backend") != live.get("backend"):
        return False, "执行后端已经变化"
    if check_tool == "bash":
        if not (
            live.get("directory")
            and live.get("network")
            and live.get("process")
        ):
            return False, "当前后端没有可靠的目录/网络/进程隔离"
    return True, license_text(grant)


def allows(
    grant: TaskGrant,
    session: Session,
    tool: str,
    arguments: dict[str, Any],
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    """Re-check a grant at the moment the tool is about to execute."""
    ok, reason = current(grant, session, tool, now=now)
    if not ok:
        return False, reason
    if tool in {"write", "patch", "register_artifact"}:
        if not _path_allowed(session, tool, arguments):
            return False, "目标不在本次任务可写范围"
    return True, license_text(grant)


__all__ = [
    "STATUS_ACTIVE",
    "TASK_GRANT_HOURS",
    "TaskGrant",
    "allows",
    "current",
    "capability_text",
    "create",
    "key",
    "license_text",
    "request_for",
]
