"""这一轮怎么走：意图、任务关系与最终计划放在同一个对象里。

以前有两个几乎一样的对象：`TurnContext`（意图接到哪个任务上）和 `RouteDecision`
（这一轮要不要执行、算出了什么计划）。字段重合八成，调用方要在两个之间来回抄。
现在合成一个：`TaskContextResolver` 只填前一半，`RouteAdapter` 再补上模式、验证
结论与计划，中间全程用 `dataclasses.replace()`。

`Verdict` 只在类型检查时导入：`intent_validator → context_resolver → task_context
→ decision → intent_validator` 会成环。运行时这个字段只存对象，不解析注解。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from vsagent.core.agent.planning.notes import Note
from vsagent.core.agent.roles.contracts import AgentPlan, IntentSpec, TaskSpec

if TYPE_CHECKING:  # pragma: no cover - 只为类型检查
    from vsagent.core.agent.planning.intent_validator import Verdict

RECOMPILE_RELATIONS: frozenset[str] = frozenset({"new", "modify", "compare"})
"""这些关系一定要重新编译任务规格。"""

RESET_RELATIONS: frozenset[str] = frozenset({"new", "modify"})
"""这些关系下，旧任务的完成记录不能继续当有效完成。"""

COMPARE_RELATIONS: frozenset[str] = frozenset({"compare"})
"""比较要重新产出结论，不能按完成记录跳过角色。"""


def completed_roles(records: object) -> list[str]:
    """从完成记录里取仍然有效的角色，按首次出现顺序。

    `status=done` 只说明跑完过；带 `stale_reason` 的说明产物或上游已经换过，
    这一条不再算完成。同一角色有多条记录时，任意一条有效就算完成，具体工作项
    的区分留给路由与派发判断。
    """
    if not isinstance(records, (list, tuple)):
        return []
    out: list[str] = []
    for row in records:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "").strip()
        if not role or role in out:
            continue
        if str(row.get("status") or "") != "done":
            continue
        if str(row.get("stale_reason") or "").strip():
            continue
        out.append(role)
    return out


def active_roles(
    roles: "tuple[str, ...] | list[str]",
    records: object,
    relation: str = "",
) -> list[str]:
    """这一轮真正要派的角色：完整范围减去仍然有效的完成角色。

    新任务与修改任务不看旧记录；比较任务要重新产出结论，也不按记录跳过。
    完成的角色仍然留在 `TaskSpec.roles` 里，路由再把它当作已有上游。
    """
    full: list[str] = []
    for name in roles:
        text = str(name).strip()
        if text and text not in full:
            full.append(text)
    if relation in RESET_RELATIONS or relation in COMPARE_RELATIONS:
        return full
    done = set(completed_roles(records))
    return [name for name in full if name not in done]


@dataclass(frozen=True)
class RouteDecision:
    """一轮路由的全部结果。前半段由 `TaskContextResolver` 填，后半段由路由补。"""

    mode: str = ""
    relation: str = ""
    action: str = ""
    intent: IntentSpec | None = None
    task: TaskSpec | None = None
    plan: AgentPlan | None = None
    verdict: "Verdict | None" = None
    clarification: tuple[str, ...] = ()
    warnings: tuple[Note, ...] = ()
    error: str = ""
    source_refs: tuple[str, ...] = ()
    force_recompile: bool = False
    # 这份任务规格的完整角色里，这一轮实际要派哪些、哪些按完成记录复用。
    active_roles: tuple[str, ...] = ()
    reused_roles: tuple[str, ...] = ()

    @property
    def usable(self) -> bool:
        """有没有解析出可用的意图。"""
        return not self.error and self.intent is not None

    @property
    def recompile(self) -> bool:
        """要不要让编译器重新生成任务规格。"""
        if self.action != "execute":
            return False
        return self.relation in RECOMPILE_RELATIONS or self.force_recompile
