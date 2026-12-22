"""任务家族预授权：一次确认覆盖同一根会话下的后续调用，但有边界。

与 `permission.py` 的分工：那里按工具与参数判「这次要不要问」；这里记录用户
已经放行过的范围，并回答「这次在不在这份范围里」。记录挂在根会话上，子会话
通过 `root_id` 读到同一份。

四条边界写在记录里，不在说明文字里：

- 只继承同一 `root_id`；
- 工具名单固定，子会话不能追加；
- 任务号或版本变了，旧授权不再适用；
- 有有效期，并且可以撤销。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .budget import FamilyBudget
from .permission import DEFAULT_ASK

DEFAULT_HOURS = 24
DEFAULT_MAX_RETRIES = 2
STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"
STATUS_EXPIRED = "expired"
COUNT_KEYS = ("count", "max_molecules", "max_count", "num_molecules", "n", "limit")

# 工具名里会写盘、且没有总量参数的那些。覆盖开关只对它们有意义；
# 别的工具没有「覆盖已有产物」这一说。
OVERWRITE_TOOLS = frozenset({"write", "patch"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _parse(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def requested_molecules(arguments: dict[str, Any]) -> int | None:
    """这次调用声明了多少个分子；没有声明时返回 None。

    只认显式数量与 `only_ids`。没有声明的调用无法在授权层算规模，
    这一项不拦；工具层仍按自己的清单与预算执行。
    """
    only = arguments.get("only_ids")
    if isinstance(only, (list, tuple)) and only:
        return len(only)
    found: list[int] = []
    for key in COUNT_KEYS:
        raw = arguments.get(key)
        if isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            found.append(int(raw))
        elif isinstance(raw, str) and raw.strip().isdigit():
            found.append(int(raw.strip()))
    return max(found) if found else None


def next_id(session: Any) -> str:
    used = {
        str(item.get("authorization_id") or "")
        for item in getattr(session, "authorizations", ()) or ()
        if isinstance(item, dict)
    }
    index = 1
    while f"auth#{index}" in used:
        index += 1
    return f"auth#{index}"


def family_tools(
    session: Any,
    current: str,
    *,
    root: Path | None = None,
) -> tuple[str, ...]:
    """这份任务里可能触发授权询问的工具。

    取当前工具，加上任务规格里各角色名单中属于默认询问的那些。主控自己的
    `bash` / `write` / `patch` 不在角色名单里，不会因为按过一次家族授权
    就把命令执行也一并放开。
    """
    from vsagent.core.agent.roles.agents import role_tools

    names = {current}
    role = str(getattr(session, "agent_role", "") or "").strip()
    if role:
        for name in role_tools(role, root):
            if name in DEFAULT_ASK:
                names.add(name)
    if role == "pocket":
        if current in {"bash", "write", "patch"}:
            return ()
        if current == "switch_receptor":
            names.difference_update({"bash", "write", "patch", "register_artifact"})
        else:
            names.difference_update({"bash", "write", "patch", "register_artifact", "switch_receptor"})
    return tuple(sorted(name for name in names if name))


def default_scope(
    session: Any,
    tool: str,
    arguments: dict[str, Any],
    *,
    hours: float = DEFAULT_HOURS,
) -> dict[str, Any]:
    """按当前任务与这次调用给出一份可执行的预算。"""
    requested = requested_molecules(arguments)
    limit = requested
    scope = {
        "max_runtime_hours": float(hours),
        "overwrite_existing": False,
        "allow_retry": True,
        "max_retries": DEFAULT_MAX_RETRIES,
        "tool": tool,
    }
    if limit:
        # TOML 没有 null：算不出规模时连这一项都不写。写成 None 会让整份
        # 会话之后再也写不进磁盘，而读的人本来就按「规模未声明」处理。
        scope["max_molecules"] = limit
    return scope


def create(
    session: Any,
    tool: str,
    arguments: dict[str, Any],
    *,
    tools: tuple[str, ...] = (),
    hours: float = DEFAULT_HOURS,
    root: Path | None = None,
) -> dict[str, Any]:
    """为一轮任务造一条家族授权。任务号与版本取自当前根会话的规格。"""
    now = _now()
    allowed = tools or family_tools(session, tool, root=root)
    task_id = str(
        getattr(session, "task_id", "")
        or getattr(session, "campaign_id", "")
        or ""
    )
    try:
        revision = int(getattr(session, "campaign_revision", 0) or 0)
    except (TypeError, ValueError):
        revision = 0
    return {
        "authorization_id": next_id(session),
        "root_id": str(getattr(session, "family_id", "") or getattr(session, "id", "")),
        "task_id": task_id,
        "revision": revision,
        "allowed_tools": list(allowed),
        "scope": default_scope(session, tool, arguments, hours=hours),
        "status": STATUS_ACTIVE,
        "kind": "family",
        "created_at": _stamp(now),
        "expires_at": _stamp(now + timedelta(hours=hours)),
    }


def grant(session: Any, record: dict[str, Any]) -> dict[str, Any]:
    """把记录挂到根会话上；同一编号已存在时覆盖。"""
    rows = list(getattr(session, "authorizations", ()) or ())
    wanted = str(record.get("authorization_id") or "")
    kept = [row for row in rows if str(row.get("authorization_id") or "") != wanted]
    kept.append(dict(record))
    session.authorizations = kept
    scope = record.get("scope")
    if isinstance(scope, dict):
        limit = scope.get("max_molecules")
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            FamilyBudget(session).configure("molecules", limit)
    return record


def revoke(session: Any, authorization_id: str) -> bool:
    wanted = str(authorization_id or "").strip()
    if not wanted:
        return False
    changed = False
    for row in getattr(session, "authorizations", ()) or ():
        if str(row.get("authorization_id") or "") == wanted and row.get("status") != STATUS_REVOKED:
            row["status"] = STATUS_REVOKED
            row["revoked_at"] = _stamp(_now())
            changed = True
    if changed:
        session.touch()
    return changed


def active(session: Any, now: float | None = None) -> list[dict[str, Any]]:
    """当前仍有效的记录。过期的只看状态，不改写文件。"""
    moment = _now() if now is None else datetime.fromtimestamp(now, timezone.utc)
    out: list[dict[str, Any]] = []
    for row in getattr(session, "authorizations", ()) or ():
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "") != STATUS_ACTIVE:
            continue
        expires = _parse(row.get("expires_at"))
        if expires is not None and expires <= moment:
            continue
        out.append(row)
    return out


def allows(
    record: dict[str, Any],
    *,
    root_id: str,
    task_id: str,
    revision: int,
    tool: str,
    arguments: dict[str, Any],
    now: float | None = None,
) -> tuple[bool, str]:
    """这次调用在不在记录范围内。返回（是否允许，依据或原因）。"""
    if str(record.get("status") or "") != STATUS_ACTIVE:
        return False, "授权已撤销"
    if str(record.get("root_id") or "") != str(root_id or ""):
        return False, "不是同一个根会话的授权"
    moment = _now() if now is None else datetime.fromtimestamp(now, timezone.utc)
    expires = _parse(record.get("expires_at"))
    if expires is not None and expires <= moment:
        return False, "授权已过期"
    record_task = str(record.get("task_id") or "")
    if record_task and task_id and record_task != task_id:
        return False, "授权是给另一项任务的"
    if int(record.get("revision") or 0) < int(revision or 0):
        return False, "授权绑定任务版本已经更新，超出原授权的版本"
    tools = {str(item) for item in record.get("allowed_tools") or ()}
    if tool not in tools:
        return False, f"{tool} 不在授权范围内"
    scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
    created = _parse(record.get("created_at"))
    hours = float(scope.get("max_runtime_hours") or DEFAULT_HOURS)
    if created is not None and (moment - created).total_seconds() > hours * 3600:
        return False, "授权已超过允许的运行时长"
    limit = scope.get("max_molecules")
    requested = requested_molecules(arguments)
    if isinstance(limit, int) and limit > 0 and requested is not None and requested > limit:
        return False, f"这次声明 {requested} 个分子，超过授权的 {limit} 个"
    if not scope.get("overwrite_existing", False) and tool in OVERWRITE_TOOLS:
        raw = arguments.get("path")
        if isinstance(raw, str) and raw.strip() and Path(raw).expanduser().exists():
            return False, "授权不允许覆盖已有文件"
    return True, rules_text(record)


def rules_text(record: dict[str, Any]) -> str:
    scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
    limit = scope.get("max_molecules")
    scale = f"{limit} 个分子" if isinstance(limit, int) and limit > 0 else "规模未声明"
    return (
        f"任务家族预授权 {record.get('authorization_id')}（{scale}，"
        f"{scope.get('max_runtime_hours', DEFAULT_HOURS):g} 小时内有效）"
    )


__all__ = [
    "DEFAULT_HOURS",
    "STATUS_ACTIVE",
    "STATUS_EXPIRED",
    "STATUS_REVOKED",
    "active",
    "allows",
    "create",
    "default_scope",
    "family_tools",
    "grant",
    "next_id",
    "requested_molecules",
    "revoke",
    "rules_text",
]
