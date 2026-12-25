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
import json
import time
from dataclasses import dataclass
from typing import Any

from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.execution.sandbox import SandboxCapabilities, probe
from vsagent.core.agent.execution.workspace import is_task_workspace, workspace_for
from vsagent.core.agent.permission import TASK_GRANT_TOOLS
from vsagent.core.agent.tools import ToolError
from vsagent.core.models import Session
from vsagent.core.paths import project_root

TASK_GRANT_HOURS = 8.0
STATUS_ACTIVE = "active"
OPERATION_LABELS = {
    "bash": "运行命令",
    "write": "写入文件",
    "patch": "修改文件",
    "register_artifact": "登记交付物",
    "register_product": "登记科研产物",
}


def _role(session: Session) -> str:
    role = str(getattr(session, "agent_role", "") or "").strip()
    if role:
        return role
    return "principal" if session.depth <= 0 else ""


def _task_id(session: Session) -> str:
    return str(session.logical_task_id or session.task_id or "task")


def _attempt(session: Session) -> int:
    return max(1, int(getattr(session, "task_attempt", 0) or 1))


def operation_label(tool: str) -> str:
    return OPERATION_LABELS.get(tool, "执行操作")


def _operation(tool: str) -> str:
    if tool == "bash":
        return "execute"
    if tool == "register_artifact":
        return "publish"
    if tool == "register_product":
        # 正式对象登记与普通文件发布分开记操作：目标核验与审计要能区分。
        return "register_product"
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


def _runtime_fields(session: Session | None) -> dict[str, Any]:
    if session is None:
        return {}
    workspace = workspace_for(session)
    if workspace is None:
        return {}
    from vsagent.core.agent.execution import scientific_runtime

    state = scientific_runtime.runtime_state(workspace)
    grant = state.execution_capabilities.get("bash_task_grant") or {}
    supported = bool(grant.get("supported"))
    return {
        "runtime_code": state.code,
        "runtime_verified": bool(
            state.interpreter_ready
            and state.sandbox_state.get("ready")
            and supported
            and state.code in {
                scientific_runtime.OK, scientific_runtime.LIBRARY_UNAVAILABLE
            }
        ),
        "interpreter_ready": bool(
            state.interpreter_state.get("ready", state.interpreter_ready)
        ),
        "bash_supported": supported,
        "bash_reason": str(grant.get("reason") or ""),
        "runtime_scope_revision": str(grant.get("scope_revision") or ""),
        "python": state.interpreter if state.interpreter_ready else "",
        "python_version": state.python_version,
        "verified_packages": sorted(state.verified_packages),
        "runtime_build_id": state.manifest.build_id if state.manifest else "",
    }


def _capabilities(tool: str, session: Session | None = None) -> dict[str, Any]:
    if tool == "bash":
        caps = probe().as_dict()
        if caps.get("directory") and caps.get("network") and caps.get("process"):
            caps.update(_runtime_fields(session))
        return caps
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
    if backend == "task-scope":
        return "task-scope（仅文件工具范围；网络/进程/资源隔离未提供）"
    flags = [
        label
        for key, label in (
            ("directory", "目录"),
            ("network", "网络"),
            ("process", "进程"),
        )
        if capabilities.get(key)
    ]
    notes: list[str] = []
    if not capabilities.get("resources"):
        notes.append("资源限制未实施")
    if backend == "bwrap" and capabilities.get("runtime_verified"):
        notes.append("Python 运行时已验证")
    elif backend == "bwrap" and capabilities.get("interpreter_ready"):
        if capabilities.get("bash_supported") is False:
            notes.append("Python 可用；任务级授权当前不可用（必需输入或隔离验证未满足）")
        else:
            notes.append("Python 可用；任务级授权条件未满足")
    elif backend == "bwrap" and capabilities.get("runtime_code"):
        notes.append(f"运行能力未就绪（{capabilities.get('runtime_code')}）")
    core = "、".join(flags) if flags else "未验证隔离能力"
    return f"{backend}（{core}" + (f"；{'；'.join(notes)}" if notes else "") + "）"


def _supported(session: Session, tool: str) -> bool:
    if not is_task_workspace(session):
        return False
    if str(getattr(session, "agent_name", "") or "") == "Plan":
        return False
    if tool not in TASK_GRANT_TOOLS:
        return False
    if tool == "bash":
        caps = probe()
        if not (caps.directory and caps.network and caps.process):
            return False
        workspace = workspace_for(session)
        if workspace is None:
            return False
        from vsagent.core.agent.execution import scientific_runtime

        state = scientific_runtime.runtime_state(workspace)
        grant = state.execution_capabilities.get("bash_task_grant") or {}
        # 只消费按层推导的能力；不把 input_unreadable 直接放宽为可授权。
        return bool(
            state.interpreter_ready
            and state.code in {scientific_runtime.OK, scientific_runtime.LIBRARY_UNAVAILABLE}
            and grant.get("supported")
        )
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
    capabilities = _capabilities(tool, session)
    if tool == "bash" and not (
        capabilities.get("directory")
        and capabilities.get("network")
        and capabilities.get("process")
        and capabilities.get("runtime_verified")
    ):
        return None
    if tool in {"write", "patch", "register_artifact", "register_product"} and not _path_allowed(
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
    operation = _operation(tool)
    label = OPERATION_LABELS.get(tool, "执行操作")
    scope_seed = json.dumps(
        {
            "session": session.id,
            "root": session.family_id,
            "task": _task_id(session),
            "attempt": _attempt(session),
            "role": _role(session),
            "tool": tool,
            "operation": operation,
            "readonly_inputs": list(inputs),
            "writable_roots": list(roots),
            "inputs_revision": _inputs_revision(session),
            "capabilities": {
                key: capabilities.get(key)
                for key in ("backend", "directory", "network", "process", "resources",
                            "runtime_verified", "runtime_build_id", "python",
                            "runtime_scope_revision", "interpreter_ready",
                            "bash_supported")
            },
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    scope_digest = hashlib.sha256(scope_seed.encode("utf-8")).hexdigest()[:12]
    return {
        "request_id": request_id,
        "session_id": session.id,
        "root_id": session.family_id,
        "task_id": _task_id(session),
        "attempt": _attempt(session),
        "role": _role(session),
        "tool": tool,
        "operation": operation,
        "operation_text": label,
        "operations": f"{label}（{tool}/{operation}）",
        "scope_digest": scope_digest,
        "goal": (session.task_state.goal.strip() or session.title),
        "readonly_inputs": list(inputs),
        "writable_roots": list(roots),
        "inputs": list(inputs),
        "verified_capabilities": capabilities,
        "capability_text": capability_text(capabilities),
        "network": False,
        "cost": False,
        "arguments": dict(arguments),
        # 登记类请求的核验值：只有框架实际核验过的真实值才填入；
        # 未核验时为空，界面按空值展示，不从模型参数推断。
        "validated_target": _validated_target(session, tool, arguments),
        "purpose": _validated_purpose(tool, arguments),
        "kind": _validated_kind(tool, arguments),
        "verified_parents": _verified_parents(session, arguments),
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
    scope_digest: str = ""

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
            "scope_digest": self.scope_digest,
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
        scope_digest=str(request.get("scope_digest") or ""),
    )


def license_text(grant: TaskGrant) -> str:
    return (
        f"当前任务授权 {grant.tool}（{grant.role}，attempt {grant.attempt}，"
        f"{grant.expires_at - time.time():.0f} 秒内有效）"
    )


def _current_capabilities(tool: str, session: Session | None = None) -> dict[str, Any]:
    return _capabilities(tool, session)


def _inputs_revision(session: Session) -> int:
    """当前任务输入清单的修订号：来源版本变化后旧授权不再沿用。"""
    workspace = workspace_for(session)
    if workspace is None:
        return 0
    try:
        return int(workspace.manifest_revision())
    except (ToolError, OSError, ValueError):
        return 0


def _validated_target(session: Session, tool: str, arguments: dict[str, Any]) -> str:
    """经路径校验后的登记对象范围；未通过校验时为空串。"""
    if tool not in {"register_artifact", "register_product"}:
        return ""
    raw = arguments.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    if not _path_allowed(session, tool, arguments):
        return ""
    try:
        scope = scope_for(session, project_root())
        target = scope.write_path(raw)
        return target.relative_to(scope.workspace).as_posix()
    except (ToolError, OSError, ValueError):
        return ""


def _validated_purpose(tool: str, arguments: dict[str, Any]) -> str:
    if tool not in {"register_artifact", "register_product"}:
        return ""
    for key in ("purpose", "summary"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:400]
    return ""


def _validated_kind(tool: str, arguments: dict[str, Any]) -> str:
    if tool not in {"register_artifact", "register_product"}:
        return ""
    raw = arguments.get("kind")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()[:80]
    if tool == "register_artifact":
        return "artifact"
    return ""


def _verified_parents(session: Session, arguments: dict[str, Any]) -> list[str]:
    raw = arguments.get("parents")
    if not isinstance(raw, (list, tuple)):
        return []
    ledger = getattr(session, "ledger", None)
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        if ledger is not None and hasattr(ledger, "get"):
            try:
                entry = ledger.get(item)
            except Exception:
                entry = None
            if entry is None:
                continue
        out.append(item)
    return out[:20]


def _path_allowed(session: Session, tool: str, arguments: dict[str, Any]) -> bool:
    """目标是否在本次任务范围内，并按操作区分文件 / 目录。

    写与修改只接受普通文件目标；`register_artifact` 只接受单个文件；
    `register_product` 允许文件或目录（目录登记逐项核验由 03A 的登记服务
    负责，这里只判它在当前任务的可写范围里、不是链接、不是整个工作区根）。
    """
    raw = arguments.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return False
    if tool == "register_product":
        try:
            from vsagent.core.agent.domain import registration

            checker = getattr(registration, "check_registration_path", None)
        except Exception:
            checker = None
        if callable(checker):
            allowed, _reason = checker(
                session, arguments, root=project_root(),
                ledger=getattr(session, "ledger", None),
            )
            if not allowed:
                return False
            return True
    try:
        scope = scope_for(session, project_root())
        target = scope.write_path(raw)
        permitted, _reason = scope.permitted("write", {"path": str(target)})
        if not permitted or target == scope.workspace:
            return False
        if target.is_symlink():
            return False
        roots = [scope.writable, scope.outputs, scope.tmp]
        inside = any(
            root is not None and target.is_relative_to(root.resolve())
            for root in roots
        )
        if not inside:
            return False
        if tool == "register_artifact":
            return target.is_file()
        if tool == "register_product":
            return target.is_file() or target.is_dir()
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
    live = _current_capabilities(check_tool, session)
    if grant.capabilities.get("backend") != live.get("backend"):
        return False, "执行后端已经变化"
    for flag in ("directory", "network", "process", "resources"):
        if bool(grant.capabilities.get(flag)) != bool(live.get(flag)):
            return False, "执行能力已经变化"
    if check_tool == "bash":
        if not (
            live.get("directory")
            and live.get("network")
            and live.get("process")
        ):
            return False, "当前后端没有可靠的目录/网络/进程隔离"
        if not live.get("runtime_verified"):
            return False, "当前后端没有已验证的 Python 运行时"
    if grant.capabilities.get("runtime_scope_revision") != live.get("runtime_scope_revision"):
        return False, "任务执行范围已经变化"
    for field in ("python", "runtime_build_id", "bash_supported"):
        if grant.capabilities.get(field) != live.get(field):
            return False, "执行环境已经变化"
    return True, license_text(grant)


def miss_category(reason: str) -> str:
    """归类任务授权未命中的可复核原因。"""
    text = str(reason or "")
    if "撤销" in text:
        return "revoked"
    if "过期" in text:
        return "expired"
    if any(word in text for word in ("会话", "根会话", "另一个任务", "尝试", "角色")):
        return "identity_changed"
    if any(word in text for word in ("后端", "隔离", "运行时", "环境")):
        return "backend_changed"
    if any(word in text for word in ("目标", "范围", "不在", "允许")):
        return "scope_expanded"
    return "scope_changed"


def allows(
    grant: TaskGrant,
    session: Session,
    tool: str,
    arguments: dict[str, Any],
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    """Re-check a grant at the moment the tool is about to execute.

    授权建立时记下的范围摘要在每次执行前重算一次：任务身份、可写根
    或真实隔离能力变了，旧授权就不再生效，避免沿用过期范围。
    """
    ok, reason = current(grant, session, tool, now=now)
    if not ok:
        return False, reason
    if grant.scope_digest:
        request = request_for(session, tool, arguments)
        if request is None:
            return False, "当前任务范围已经变化，需要重新确认"
        if str(request.get("scope_digest") or "") != grant.scope_digest:
            return False, "授权范围已经变化，需要重新确认"
    if tool in {"write", "patch", "register_artifact", "register_product"}:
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
    "miss_category",
    "operation_label",
    "request_for",
]
