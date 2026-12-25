"""执行身份与子任务构造。

派发不再经过任务规格或整份计划。这里只做三件必要的事：

- 从**已持久化的工具调用标识**生成运行编号。同一调用恢复时编号不变，
  用户再发一次相同要求会得到新的调用标识，因此不会合并；
- 用内容指纹生成逻辑编号，供审计与跨运行对照；
- 把角色、目标、输入、交付要求与权限装进 `AgentTask`，交给调度器。

`AgentTask` 的权限仍从角色说明书取，不从调用参数取。输入、证据与预算由调用
处分别核验，这一层不替它们放行。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from vsagent.core.agent.roles.contracts import AgentTask
from vsagent.core.agent.roles.profiles import profile


def _hash(*parts: str) -> str:
    body = "\n".join(str(item) for item in parts).encode("utf-8")
    return hashlib.sha1(body).hexdigest()[:12]


def invocation_task_id(invocation_id: str, role: str) -> str:
    """一次工具调用的运行编号。

    只认调用标识与角色，不认任务文本：同一条调用恢复时编号稳定；
    两次独立请求各自有新的 Part 编号，即使文字与角色完全相同也不会撞号。
    """
    return f"task_{_hash(invocation_id, role)}"


def campaign_id_for(invocation_id: str) -> str:
    """一次工具调用对应的战役号。一个调用可以派多个执行项，它们共用它。"""
    return f"campaign_{_hash(invocation_id)}"


def logical_task_id(role: str, fingerprint: str) -> str:
    """逻辑委派编号：内容相同则相同，用来对照两次独立请求的结果。"""
    return f"task_{str(fingerprint)[:12]}:{role}"


def environment_fingerprint() -> str:
    """当前执行后端能力指纹；环境变化时同条件重派的判据随之变化。"""
    try:
        from vsagent.core.agent.execution.sandbox import probe

        caps = probe().as_dict()
    except Exception:
        caps = {"backend": "unknown"}
    raw = json.dumps(caps, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def task_fingerprint(
    role: str,
    objective: str,
    *,
    input_refs: Mapping[str, Any] | None = None,
    input_specs: Mapping[str, Any] | None = None,
    input_versions: Mapping[str, Any] | None = None,
    environment: str = "",
    required_outputs: Iterable[str] = (),
    constraints: Iterable[str] = (),
    background: str = "",
    dependencies: Iterable[str] = (),
    goals: Iterable[str] = (),
    acceptance_criteria: Iterable[Mapping[str, Any]] = (),
) -> str:
    """一次委派内容指纹：角色、问题、输入、交付要求与依赖相同才相同。"""
    payload = {
        "role": str(role).strip(),
        "objective": str(objective).strip(),
        "input_refs": {
            str(key): str(value)
            for key, value in sorted((input_refs or {}).items())
        },
        "input_specs": {
            str(key): {
                "assets": list(row.get("assets") or []) if row.get("assets") is not None else None,
                "required": bool(row.get("required", True)),
            }
            for key, row in sorted((input_specs or {}).items())
            if isinstance(row, Mapping)
        },
        "input_versions": {
            str(key): str(value)
            for key, value in sorted((input_versions or {}).items())
        },
        "environment": str(environment or ""),
        "required_outputs": [str(item) for item in required_outputs],
        "constraints": [str(item) for item in constraints],
        "background": str(background).strip(),
        "dependencies": sorted(str(item) for item in dependencies),
        "goals": [str(item) for item in goals],
        "acceptance_criteria": [
            {
                str(key): row[key]
                for key in sorted(row)
                if key in {
                    "kind",
                    "target",
                    "output",
                    "metric",
                    "expected",
                    "min_rate",
                    "source",
                }
            }
            for row in acceptance_criteria
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def split_task_attempt(task_id: str) -> tuple[str, int]:
    """拆出基础任务号与运行尝试号；无后缀表示首次运行（尝试号 0）。"""
    text = str(task_id or "").strip()
    head, sep, tail = text.rpartition("#")
    if sep and head and tail.isdigit() and int(tail) > 0:
        return head, int(tail)
    return text, 0


def task_fingerprint_for(
    task: Any,
    *,
    input_versions: Mapping[str, Any] | None = None,
    environment: str = "",
) -> str:
    """从 AgentTask 计算内容指纹。"""
    return task_fingerprint(
        str(getattr(task, "role", "") or ""),
        str(getattr(task, "objective", "") or ""),
        input_refs=getattr(task, "input_refs", None),
        input_specs=getattr(task, "input_specs", None),
        input_versions=input_versions,
        environment=environment,
        required_outputs=getattr(task, "required_outputs", ()) or (),
        constraints=getattr(task, "constraints", ()) or (),
        background=str(getattr(task, "background", "") or ""),
        dependencies=getattr(task, "dependencies", ()) or (),
        goals=getattr(task, "goals", ()) or (),
        acceptance_criteria=getattr(task, "acceptance_criteria", ()) or (),
    )


def _unique(items: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    for item in items:
        value = str(item).strip()
        if value and value not in out:
            out.append(value)
    return tuple(out)


_OUTPUT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*$")
EXPECTATION_PREFIX = "期望交付："


def classify_requested_outputs(
    role: str, outputs: Iterable[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """区分正式交付物、登记句柄与自然语言期望说明。

    角色支持的正式交付名和已登记句柄保留在必交输出里；其余纯英文标识符
    视为拼错的交付物名并报错；其他文字作为期望说明，由调用方写入任务约束。
    """
    from vsagent.core.agent.roles.templates import supported_outputs_for
    from vsagent.core.agent.validators import inputs as input_checks

    supported = tuple(supported_outputs_for(role))
    supported_set = set(supported)
    required: list[str] = []
    expectations: list[str] = []
    unknown: list[str] = []
    for raw in outputs:
        text = str(raw).strip()
        if not text:
            continue
        if text in supported_set:
            if text not in required:
                required.append(text)
        elif input_checks.handle_like(text):
            token = input_checks.parse_ref(text)
            if token not in required:
                required.append(token)
        elif _OUTPUT_NAME.fullmatch(text):
            if text not in unknown:
                unknown.append(text)
        elif text not in expectations:
            expectations.append(text)
    if unknown:
        raise ValueError(
            f"{role} 不支持的交付物：{'、'.join(unknown)}；"
            f"它支持的只有：{'、'.join(supported) or '无'}"
        )
    return tuple(required), tuple(expectations)


def expectation_constraints(
    constraints: Iterable[str], expectations: Iterable[str]
) -> tuple[str, ...]:
    """把自然语言期望说明并入任务约束，避免被当成正式交付物核对。"""
    items = [str(item).strip() for item in constraints if str(item).strip()]
    for expectation in expectations:
        text = f"{EXPECTATION_PREFIX}{str(expectation).strip()}"
        if text not in items:
            items.append(text)
    return tuple(items)


@dataclass(frozen=True)
class Delegation:
    """本次调用要派给一个角色的一段工作。不是计划，只是参数集合。"""

    role: str
    objective: str
    input_refs: dict[str, str]
    input_specs: dict[str, dict[str, Any]] = field(default_factory=dict)
    required_outputs: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    parent_task_id: str = ""
    background: str = ""
    fingerprint: str = ""

    def build(self, *, invocation_id: str, session_id: str) -> AgentTask:
        """生成可调度的任务；编号与调用标识绑定，内容只进逻辑编号。"""
        role = self.role.strip()
        # 未知交付名在组装任务前就报错，不静默丢掉（roles/templates.py 同口径）。
        required_outputs, expectations = classify_requested_outputs(
            role, self.required_outputs
        )
        constraints = expectation_constraints(self.constraints, expectations)
        fingerprint = self.fingerprint or task_fingerprint(
            role,
            self.objective,
            input_refs=self.input_refs,
            input_specs=self.input_specs,
            required_outputs=required_outputs,
            constraints=constraints,
            goals=(self.objective,),
        )
        logical = logical_task_id(role, fingerprint)
        return AgentTask(
            task_id=invocation_task_id(invocation_id, role),
            logical_task_id=logical,
            invocation_id=invocation_id,
            campaign_id=campaign_id_for(invocation_id),
            role=role,
            objective=self.objective.strip(),
            background=self.background,
            parent_task_id=self.parent_task_id,
            input_refs=dict(self.input_refs),
            input_specs={str(key): dict(value) for key, value in self.input_specs.items()},
            constraints=_unique(constraints),
            required_outputs=_unique(required_outputs),
            # 权限只从角色说明书来，调用参数不能补也不能减。
            permissions=profile(role).permissions,
        )


__all__ = [
    "Delegation",
    "EXPECTATION_PREFIX",
    "campaign_id_for",
    "classify_requested_outputs",
    "expectation_constraints",
    "invocation_task_id",
    "logical_task_id",
    "split_task_attempt",
    "task_fingerprint",
    "task_fingerprint_for",
]
