"""统一确定性输入预检：路由编译后与派发预览、确认前共用同一份判定。

返回的每条发现带机器错误码与可执行动作：`missing`、`invalidated`、`stale`、
`needs_prepare`、`incompatible_receptor`。路由阶段把阻塞项写进任务状态，派发
阶段直接拦截不可执行的计划，两边不各自维护一套规则。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from vsagent.core.agent.planning.input_binding import handle_like
from vsagent.core.agent.roles import agents as agent_config
from vsagent.core.agent.roles import catalog
from vsagent.core.agent.state.ledger import (
    STATUS_ACTIVE,
    STATUS_PROVISIONAL,
    LedgerError,
)

MISSING = "missing"
INVALIDATED = "invalidated"
STALE = "stale"
NEEDS_PREPARE = "needs_prepare"
INCOMPATIBLE_RECEPTOR = "incompatible_receptor"


@dataclass(frozen=True)
class Issue:
    code: str
    subject: str
    message: str
    action: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "subject": self.subject,
            "message": self.message,
            "action": self.action,
        }

    def line(self) -> str:
        body = f"{self.code}｜{self.subject}：{self.message}"
        return f"{body}；处理：{self.action}" if self.action else body


@dataclass(frozen=True)
class PrecheckResult:
    issues: tuple[Issue, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.code for item in self.issues))

    def lines(self) -> list[str]:
        return [item.line() for item in self.issues]

    def blockers(self) -> list[str]:
        return [f"预检：{item.line()}" for item in self.issues]

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "issues": [item.as_dict() for item in self.issues]}


def _raw_inputs(task: Any) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for source in (getattr(task, "available_inputs", None) or {},):
        if not isinstance(source, dict):
            continue
        for key, raw in source.items():
            values = raw if isinstance(raw, (list, tuple, set)) else [raw]
            out[str(key)] = [str(item).strip() for item in values if str(item).strip()]
    return out


def _binding_handles(bindings: Any) -> dict[str, list[tuple[str, str]]]:
    found: dict[str, list[tuple[str, str]]] = {}
    if bindings is None:
        return found
    bound = getattr(bindings, "bound", None) or {}
    for key, values in bound.items():
        rows = []
        for item in values:
            handle = str(getattr(item, "handle", "") or "").strip()
            if handle:
                rows.append((handle, str(getattr(item, "fingerprint", "") or "")))
        if rows:
            found[str(key)] = rows
    return found


def _produced_by_plan(key: str, planned: Iterable[str], task: Any = None) -> bool:
    for role in set(planned):
        if task is not None and hasattr(task, "produced_inputs_for"):
            outputs = task.produced_inputs_for(role)
        else:
            outputs = agent_config.capability(role).get("outputs", ())
        if key in outputs:
            return True
    return False


def precheck(
    task: Any,
    ledger: Any,
    *,
    bindings: Any = None,
    role: str = "",
    roles: Iterable[str] | None = None,
    planned_roles: Iterable[str] = (),
    provided: Any = None,
) -> PrecheckResult:
    """核对当前任务引用的输入、角色必需输入与产物适用性。"""
    if task is None or ledger is None:
        return PrecheckResult()
    reconcile = getattr(ledger, "reconcile", None)
    if callable(reconcile):
        reconcile()
    table = {
        str(entry.handle): entry
        for entry in ledger.entries(include_archived=True, include_inactive=True)
    }
    issues: list[Issue] = []

    def add(code: str, subject: str, message: str, action: str = "") -> None:
        item = Issue(code, subject, message, action)
        if item not in issues:
            issues.append(item)

    raw = _raw_inputs(task)
    bound = _binding_handles(bindings)
    for key, values in raw.items():
        for value in values:
            if not handle_like(value):
                continue
            entry = table.get(value)
            if entry is None:
                add(
                    MISSING,
                    f"{key}={value}",
                    "登记表里没有这个句柄",
                    "改用已有 handle 或先运行能产出它的角色",
                )
                continue
            status = str(getattr(entry, "status", STATUS_ACTIVE))
            if status not in (STATUS_ACTIVE, STATUS_PROVISIONAL):
                add(
                    INVALIDATED,
                    f"{key}={value}",
                    f"当前状态是 {status}",
                    "改用有效替代产物，或重新运行对应角色",
                )
                continue
            file_state = str(getattr(entry, "file_state", "ok"))
            if file_state != "ok":
                add(
                    STALE,
                    f"{key}={value}",
                    f"磁盘文件状态是 {file_state}，与登记时不一致",
                    "重新登记或用原工具重算这份产物",
                )
            if key == "prepared_receptor":
                stage = str((entry.meta or {}).get("stage") or "")
                if stage != "prepared":
                    add(
                        NEEDS_PREPARE,
                        f"{key}={value}",
                        "受体还不是 prepared 产物",
                        "先运行 prepare_receptor 并确认写盘",
                    )
            if key == "prepared_ligand_set":
                stage = str((entry.meta or {}).get("stage") or "")
                if stage != "prepared":
                    add(
                        NEEDS_PREPARE,
                        f"{key}={value}",
                        "配体集还没有完成准备",
                        "先运行 prepare_ligands 并确认写盘",
                    )
    for key, values in bound.items():
        for handle, fingerprint in values:
            entry = table.get(handle)
            if entry is None:
                add(
                    MISSING,
                    f"{key}={handle}",
                    "绑定引用的句柄不在登记表里",
                    "重新绑定可用 handle",
                )
                continue
            current = str(getattr(entry, "fingerprint", "") or "")
            if fingerprint and current and fingerprint != current:
                add(
                    STALE,
                    f"{key}={handle}",
                    "句柄指纹与绑定时不同",
                    "重新绑定并刷新输入",
                )

    active_roles = [role] if role else list(roles if roles is not None else getattr(task, "roles", ()))
    planned = set(planned_roles or ())
    supplied = set(raw) | set(bound)
    if provided:
        supplied.update(str(key) for key in (provided or {}))
    for target in active_roles:
        required = (
            task.required_inputs_for(target)
            if hasattr(task, "required_inputs_for")
            else agent_config.capability(target).get("inputs")
            or catalog.ROLE_REQUIRED_INPUTS.get(target, ())
        )
        for key in required:
            if key in supplied or _produced_by_plan(key, planned, task):
                continue
            producers = catalog.INPUT_PRODUCERS.get(key, ())
            add(
                MISSING,
                key,
                f"{target} 缺少必需输入",
                f"先补上 {'/'.join(producers) or '生产者'} 产出的 {key}",
            )

    receptor_handle = next(
        (
            item
            for key in ("prepared_receptor", "receptor")
            for item in raw.get(key, ())
            if handle_like(item)
        ),
        "",
    )
    pocket_handle = next(
        (item for item in raw.get("pocket", ()) if handle_like(item)),
        "",
    )
    if receptor_handle and pocket_handle:
        from vsagent.core.agent.domain.compatibility import check_pocket_receptor

        verdict = check_pocket_receptor(
            ledger,
            pocket_handle,
            receptor_handle,
            require_prepared=False,
            require_box=False,
        )
        if not verdict.ok:
            add(
                INCOMPATIBLE_RECEPTOR,
                f"pocket={pocket_handle}",
                verdict.message,
                f"换用属于 {receptor_handle} 的口袋，或重新对齐结构",
            )

    for key, values in raw.items():
        for value in values:
            entry = table.get(value)
            if entry is None:
                continue
            meta = dict(getattr(entry, "meta", None) or {})
            if key == "prepared_receptor":
                ligand_file = str(meta.get("ligand_file") or "").strip()
                if ligand_file:
                    base = getattr(entry, "path", "")
                    candidate = Path(str(base)) / ligand_file if base else None
                    if candidate is not None and not candidate.is_file():
                        add(
                            STALE,
                            f"{key}={value}",
                            f"登记记录有共晶配体 {ligand_file}，但文件不在",
                            "重新运行 prepare_receptor 并确认写盘",
                        )
                if _requires_cocrystal(task, meta, raw):
                    label = str(meta.get("ligand_label") or "").strip()
                    hint = f"使用 ligand={label} " if label else "保留共晶配体"
                    add(
                        NEEDS_PREPARE,
                        f"{key}={value}",
                        "没有可用的 ligand.pdb（共晶配体缺失）",
                        f"{hint}重新运行 prepare_receptor，或显式提供 pocket",
                    )

    model_handle = ""
    for key in ("affinity_model", "model"):
        for value in raw.get(key, ()):
            if handle_like(value):
                model_handle = value
                break
    if not model_handle:
        for values in raw.values():
            for value in values:
                entry = table.get(value)
                if entry is not None and str((entry.meta or {}).get("kind") or "") == "model":
                    model_handle = value
                    break
    if model_handle and receptor_handle:
        model = table.get(model_handle)
        receptor = table.get(receptor_handle)
        if model is not None and receptor is not None:
            trained = str((model.meta or {}).get("receptor") or "")
            if isinstance((model.meta or {}).get("receptor"), dict):
                trained = str(((model.meta or {}).get("receptor") or {}).get("fingerprint") or "")
            current = str(getattr(receptor, "fingerprint", "") or "")
            if trained and current and trained != current:
                add(
                    INCOMPATIBLE_RECEPTOR,
                    f"model={model_handle}",
                    "亲和力模型的训练受体与当前受体不一致",
                    "换用该受体训练的模型，或先用 fit_affinity 重新训练",
                )
    return PrecheckResult(tuple(issues))


def _requires_cocrystal(task: Any, meta: dict[str, Any], raw: dict[str, list[str]]) -> bool:
    if "pocket" in raw:
        return False
    if str(meta.get("ligand_required") or "").strip().lower() in ("1", "true", "yes"):
        return True
    subgoals = list(getattr(task, "subgoals", ()) or ())
    for row in subgoals:
        if not isinstance(row, dict):
            continue
        if str(row.get("stage") or "") != "affinity_training":
            continue
        role = str(row.get("agent") or "affinity")
        limits = agent_config.capability(role).get("limits", ())
        if "training_needs_cocrystal_or_pocket" in limits:
            return True
    return False
