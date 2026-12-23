"""专业 Agent Profile：每个角色做什么、交回什么样的报告。

Profile 是“角色说明书”，不是运行期对象。数据全部来自 `roles/catalog.py`：

- **工作**：`DUTIES` 说明这个角色能做什么，只用于展示与提示词。
- **权限**：`PERMISSIONS` 说明它允许哪几类动作，派发前核对任务授权。
- **报告底线**：署名一致；completed 必须有正式回答，非 completed 至少要有
  正文、缺口、阻塞原因或交付物之一。字段清单不作为扣分项：任务书不下发这些
  字段，子 agent 补不补由任务需要决定。

空报告由 `AgentReport` 的构造校验管住：既无正式回答又无有效交付不得标
completed。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from vsagent.core.agent.roles import catalog
from vsagent.core.agent.roles.contracts import AgentReport, AgentTask

REPORT_FIELDS: tuple[str, ...] = (
    "produced_refs",
    "deliverables",
    "limitations",
    "unresolved_questions",
)

TITLES: dict[str, str] = catalog.TITLES
REPORT_REQUIREMENTS: dict[str, tuple[str, ...]] = catalog.REPORT_REQUIREMENTS
TIMEOUT_MINUTES: dict[str, float | None] = catalog.TIMEOUT_MINUTES
NOTES: dict[str, str] = catalog.NOTES


@dataclass(frozen=True)
class AgentProfile:
    """一个专业角色的说明书。"""

    role: str
    title: str
    duties: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    report_requirements: tuple[str, ...] = ()
    note: str = ""
    timeout_minutes: float | None = None

    def check_report(self, report: AgentReport) -> list[str]:
        """报告是否满足这个角色的底线。返回问题清单，空列表表示合格。

        只判两件事：署名是否对得上，交付是否说得清。completed 必须有正式回答；
        非 completed 至少有正文、缺口、阻塞原因或交付物之一。产物与证据有就带上，
        没有不扣分：普通回答不被逼成固定模板。
        """
        problems: list[str] = []
        if report.agent_role != self.role:
            problems.append(f"报告署名是 {report.agent_role}，这张说明书是 {self.role} 的")
        answer = report.answer.strip()
        if report.task_status == "completed":
            if not answer:
                problems.append(
                    f"{self.role} 的报告标 completed，却没有正式回答：父会话拿不到可交付正文"
                )
        elif not (
            answer
            or report.unresolved_questions
            or report.blocked_reason.strip()
            or report.deliverables
            or report.produced_refs
        ):
            problems.append(
                f"{self.role} 的报告没有可判断的内容：正文、缺口、阻塞原因与交付物都是空的"
            )
        return problems

    def check_task(self, task: AgentTask) -> list[str]:
        """这份任务有没有超出角色的授权范围。

        动作类（读、分析、执行、写）要在说明书里才能派。工具名由 `agents.toml`
        定死，派发时不再另给一份清单，所以这里不查工具。
        """
        problems: list[str] = []
        if task.role != self.role:
            problems.append(f"任务派给 {task.role}，这张说明书是 {self.role} 的")
        extra_permissions = [item for item in task.permissions if item not in self.permissions]
        if extra_permissions:
            problems.append(
                f"{self.role} 没有授权 {'、'.join(extra_permissions)}："
                f"它能做的只有 {'、'.join(self.permissions) or '无'}"
            )
        return problems


@dataclass(frozen=True)
class CapabilityEntry:
    """Compact, machine-checkable directory row for one configured role."""

    role: str
    title: str
    duties: tuple[str, ...]
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    prerequisites: tuple[str, ...]
    tools: tuple[str, ...]
    limits: tuple[str, ...]
    deliverables: tuple[str, ...]

    def render(self) -> str:
        def listed(value: tuple[str, ...]) -> str:
            return "、".join(value) if value else "无"

        return "；".join(
            (
                f"{self.role}（{self.title}）",
                f"职责：{listed(self.duties)}",
                f"可接受输入：{listed(self.inputs)}",
                f"前置：{listed(self.prerequisites)}",
                f"当前能力：{listed(self.tools)}",
                f"限制：{listed(self.limits)}",
                f"交付：{listed(self.deliverables)}",
            )
        )


def capability_directory(
    root: Path | None = None,
    *,
    available: Iterable[str] | None = None,
) -> tuple[CapabilityEntry, ...]:
    """Build the compact capability directory from the live role configuration.

    ``available`` lets a caller pass the actually registered tool names.  A
    missing optional tool does not make the role itself impossible; it is just
    omitted from the row.  The directory never infers a capability from a role
    name alone.
    """
    from vsagent.core.agent.roles import agents
    from vsagent.core.agent.roles.templates import supported_outputs_for

    allowed = None if available is None else {str(item) for item in available}
    rows: list[CapabilityEntry] = []
    for role in catalog.AGENTS:
        item = profile(role)
        values = agents.capability(role, Path(root) if root is not None else None)
        configured = tuple(
            name for name in agents.role_tools(role, Path(root) if root is not None else None)
            if name != "*"
        )
        tools = configured if allowed is None else tuple(
            name for name in configured if name in allowed
        )
        rows.append(
            CapabilityEntry(
                role=role,
                title=item.title,
                duties=item.duties,
                inputs=tuple(values.get("inputs", ())),
                outputs=tuple(values.get("outputs", ())),
                prerequisites=tuple(values.get("prerequisites", ())),
                tools=tools,
                limits=tuple(values.get("limits", ())),
                deliverables=supported_outputs_for(role),
            )
        )
    return tuple(rows)


def profile(role: str) -> AgentProfile:
    """按角色取说明书。认不出来时列出可用角色。"""
    for item in PROFILES:
        if item.role == role:
            return item
    raise KeyError(f"没有这个角色：{role}。可用：{'、'.join(item.role for item in PROFILES)}")


def role_label(role: str) -> str:
    """角色的中文短名。取不到就退回角色名，不让一条进度把整场战役弄崩。"""
    try:
        return profile(role).title.split("：")[0]
    except KeyError:
        return role


def _build() -> tuple[AgentProfile, ...]:
    out: list[AgentProfile] = []
    for role in catalog.ROLES:
        out.append(
            AgentProfile(
                role=role,
                title=catalog.TITLES[role],
                duties=tuple(catalog.DUTIES.get(role, ())),
                permissions=tuple(catalog.PERMISSIONS.get(role, ())),
                report_requirements=catalog.REPORT_REQUIREMENTS.get(role, ()),
                note=catalog.NOTES[role],
                timeout_minutes=catalog.TIMEOUT_MINUTES.get(role),
            )
        )
    return tuple(out)


PROFILES: tuple[AgentProfile, ...] = _build()


def validate(profiles: tuple[AgentProfile, ...] = PROFILES) -> list[str]:
    """核对说明书与角色目录是否对得上。"""
    problems: list[str] = catalog.validate()
    seen: set[str] = set()
    for item in profiles:
        if item.role in seen:
            problems.append(f"角色重复：{item.role}")
        seen.add(item.role)
        if item.role not in catalog.ROLES:
            problems.append(f"说明书里有不存在的角色：{item.role}")
            continue
        if item.title != catalog.TITLES[item.role]:
            problems.append(f"{item.role} 的标题与目录不一致")
        if item.duties != tuple(catalog.DUTIES.get(item.role, ())):
            problems.append(f"{item.role} 的工作说明与目录不一致")
        if item.permissions != tuple(catalog.PERMISSIONS.get(item.role, ())):
            problems.append(f"{item.role} 的权限与目录不一致")
        if item.role != "principal" and not item.duties:
            problems.append(f"{item.role} 一项工作也没有：它做不了任何事")
        for field in item.report_requirements:
            if field not in REPORT_FIELDS:
                problems.append(f"{item.role} 要求了不认识的报告字段：{field}")
        if item.role != "principal" and not item.timeout_minutes:
            problems.append(f"{item.role} 没有执行时限")
    missing = sorted(set(catalog.ROLES) - {item.role for item in profiles})
    if missing:
        problems.append(f"目录里的角色没有说明书：{'、'.join(missing)}")
    return problems
