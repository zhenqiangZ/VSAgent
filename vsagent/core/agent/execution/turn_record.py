from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable

from vsagent.core.text import one_line as _clip


# 事实清单要进提示词，条数与单条长度都要有预算；超出的部分写明还有多少。
FACTS_TOOL_LIMIT = 8
FACTS_DISPATCH_LIMIT = 8
FACTS_ARTIFACT_LIMIT = 8
FACTS_CONFIRMATION_LIMIT = 6
FACTS_TEXT_LIMIT = 160
FACTS_PROBLEM_LIMIT = 240
FACTS_SUBJECT_LIMIT = 80

# 事实清单给模型看，类别用中文；Part 上存的是 FailureKind 的英文值。
FAILURE_LABELS = {
    "argument": "参数",
    "dependency": "依赖",
    "network": "网络",
    "permission": "权限",
    "internal": "内部",
    "tool": "工具",
}


@dataclass(frozen=True)
class ToolOutcome:
    """一次工具调用留下的事实，失败原因保留工具给出的原文。"""

    part_id: str
    tool_name: str
    status: str
    output: str = ""
    permission: str = ""
    failure_kind: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    artifacts: tuple[str, ...] = ()
    # 非敏感输出观测：截断前可观测量、给模型前的估算、原因与可定位性。
    observed_chars: int | None = None
    model_tokens: int | None = None
    truncation_reason: str = ""
    locatable: bool | None = None


@dataclass(frozen=True)
class DispatchOutcome:
    """一个子任务的结局，来源是调度器而不是模型写下的任务状态。"""

    task_id: str
    role: str
    status: str
    session_id: str = ""
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class ArtifactRecord:
    """这一轮新出现的产物：登记项、成功写出的路径或工具给出的引用。"""

    ref: str
    tool_name: str
    path: str = ""
    summary: str = ""


@dataclass(frozen=True)
class ReadRecord:
    """一次历史回读：来源、范围、命中与失效原因。正文不抄。"""

    tool: str
    scope: str
    version: str = ""
    outcome: str = ""
    replay: str = ""
    reason: str = ""


@dataclass(frozen=True)
class LifecycleRecord:
    """一次上下文生命周期动作的事实（只记标识/状态，不抄正文）。"""

    action: str
    source_id: str
    version: str = ""
    kind: str = ""
    status: str = ""
    relevance: str = ""
    recoverable: bool | None = None
    superseded_by: str | None = None
    reason: str = ""
    request_id: str = ""
    outcome: str = ""


@dataclass(frozen=True)
class ConfirmationRecord:
    """用户真正做出的确认；模型传入的 `confirm=true` 不算。"""

    kind: str
    decision: str
    source: str
    subject: str = ""
    detail: str = ""
    message_id: str = ""
    part_id: str = ""


class StepKind(str, Enum):
    """一步的调用级事实分类，按进度优先级解释。"""

    PROGRESS = "progress"
    DENIED = "denied"
    READ_ONLY = "read_only"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass(frozen=True)
class StepOutcome:
    """一步的结果：调用级事实、计数与当时的收束原因。"""

    step: int
    kind: StepKind
    tool_names: tuple[str, ...] = ()
    counts: dict[str, int] = field(default_factory=dict)
    reason: str = ""
    closing_reason: str = ""


@dataclass
class TurnRecord:
    """一轮之内可以核对的事实，收尾答复与事后排错都读这一份。"""

    turn_id: str
    message_id: str
    started_at: float
    user_text: str
    task_id: str = ""
    task_revision: int = 0
    clarifications: tuple[str, ...] = ()
    tools: list[ToolOutcome] = field(default_factory=list)
    dispatches: list[DispatchOutcome] = field(default_factory=list)
    pending_roles: list[str] = field(default_factory=list)
    artifacts: list[ArtifactRecord] = field(default_factory=list)
    confirmations: list[ConfirmationRecord] = field(default_factory=list)
    reads: list[ReadRecord] = field(default_factory=list)
    context_events: list[LifecycleRecord] = field(default_factory=list)
    steps: list[StepOutcome] = field(default_factory=list)
    closing_reason: str = ""
    denied_streak: int = 0
    exit_reason: str = ""
    finished_at: float = 0.0

    def render_facts(self) -> str:
        """把本轮事实压成一份清单，供收尾答复照抄。

        模型看不到登记表，也记不全每一步工具的结局；路径、任务号与失败原因
        从这份清单里取，清单没有列出的不补。
        """
        lines = ["[本轮事实]"]
        if self.task_id:
            lines.append(f"任务：{self.task_id} rev {self.task_revision}")
        else:
            lines.append("任务：未建立")
        if self.clarifications:
            lines.append(
                "本轮提出的问题："
                + "；".join(
                    _clip(item, FACTS_SUBJECT_LIMIT)
                    for item in self.clarifications[:4]
                )
            )

        if self.tools:
            lines.append("工具调用：")
            for item in self.tools[:FACTS_TOOL_LIMIT]:
                line = f"{item.tool_name}：{item.status or '未知'}"
                if item.failure_kind:
                    label = FAILURE_LABELS.get(item.failure_kind, item.failure_kind)
                    line += f"（失败类别：{label}）"
                if item.output.strip():
                    label = "原因" if item.status == "failed" else "结果"
                    line += f"；{label}：{_clip(item.output, FACTS_TEXT_LIMIT)}"
                lines.append(line)
            if len(self.tools) > FACTS_TOOL_LIMIT:
                lines.append(
                    f"另有 {len(self.tools) - FACTS_TOOL_LIMIT} 次调用未列出"
                )
        else:
            lines.append("工具调用：无")

        if self.dispatches or self.pending_roles:
            lines.append("派发：")
            for item in self.dispatches[:FACTS_DISPATCH_LIMIT]:
                line = (
                    f"{item.task_id}（{item.role or '未知角色'}）："
                    f"{item.status or '未知'}"
                )
                if item.problems:
                    line += "；问题：" + _clip(
                        "；".join(str(problem) for problem in item.problems),
                        FACTS_PROBLEM_LIMIT,
                    )
                lines.append(line)
            if len(self.dispatches) > FACTS_DISPATCH_LIMIT:
                lines.append(
                    f"另有 {len(self.dispatches) - FACTS_DISPATCH_LIMIT} 个子任务未列出"
                )
            if self.pending_roles:
                lines.append(
                    "未派发："
                    + "、".join(
                        _clip(role, FACTS_SUBJECT_LIMIT)
                        for role in self.pending_roles[:FACTS_DISPATCH_LIMIT]
                    )
                )
        else:
            lines.append("派发：无")

        if self.artifacts:
            lines.append("本轮产物：")
            for item in self.artifacts[:FACTS_ARTIFACT_LIMIT]:
                name = item.ref or item.path
                detail: list[str] = []
                if item.ref and item.path:
                    detail.append(_clip(item.path, FACTS_TEXT_LIMIT))
                if item.summary:
                    detail.append(_clip(item.summary, FACTS_SUBJECT_LIMIT))
                line = name
                if detail:
                    line += "（" + "；".join(detail) + "）"
                lines.append(line)
            if len(self.artifacts) > FACTS_ARTIFACT_LIMIT:
                lines.append(
                    f"另有 {len(self.artifacts) - FACTS_ARTIFACT_LIMIT} 项未列出"
                )
        else:
            lines.append("本轮产物：无")

        if self.reads:
            hits = sum(1 for item in self.reads if item.outcome == "hit")
            replays = sum(1 for item in self.reads if item.replay == "locator")
            lines.append(
                f"回读：{len(self.reads)} 次，命中 {hits} 次，定位 {replays} 次"
            )

        if self.context_events:
            folded = sum(1 for item in self.context_events if item.action == "fold")
            superseded = sum(
                1
                for item in self.context_events
                if item.action == "fold" and item.status == "superseded"
            )
            recovered = sum(1 for item in self.context_events if item.action == "recover")
            revoked = sum(
                1
                for item in self.context_events
                if item.action in ("revoke", "revoked")
                or item.status == "invalidated" and "permission" in item.reason
            )
            conflicts = sum(1 for item in self.context_events if item.action == "conflict")
            lines.append(
                f"上下文生命周期：折叠 {folded} 项，替代 {superseded} 项，"
                f"恢复 {recovered} 次，撤权 {revoked} 项，冲突 {conflicts} 项"
            )

        if self.confirmations:
            lines.append("用户确认：")
            for item in self.confirmations[:FACTS_CONFIRMATION_LIMIT]:
                line = f"{item.kind}：{item.decision}"
                if item.subject:
                    line += "；对象：" + _clip(item.subject, FACTS_SUBJECT_LIMIT)
                if item.detail:
                    line += "；说明：" + _clip(item.detail, FACTS_TEXT_LIMIT)
                lines.append(line)
            if len(self.confirmations) > FACTS_CONFIRMATION_LIMIT:
                lines.append(
                    f"另有 {len(self.confirmations) - FACTS_CONFIRMATION_LIMIT} 条未列出"
                )
        else:
            lines.append("用户确认：无")
        return "\n".join(lines)

    def add_tool(self, outcome: ToolOutcome) -> None:
        self.tools.append(outcome)

    def add_step(self, outcome: StepOutcome) -> None:
        self.steps.append(outcome)
        if outcome.closing_reason:
            self.closing_reason = outcome.closing_reason

    def step_counts(self) -> dict[str, int]:
        totals = {kind.value: 0 for kind in StepKind}
        for step in self.steps:
            for key, value in step.counts.items():
                totals[key] = totals.get(key, 0) + int(value)
        return totals

    def add_dispatch(self, outcome: DispatchOutcome) -> None:
        self.dispatches.append(outcome)

    def add_pending(self, roles: Iterable[str]) -> None:
        for role in roles:
            text = str(role).strip()
            if text and text not in self.pending_roles:
                self.pending_roles.append(text)

    def add_artifact(self, record: ArtifactRecord) -> None:
        if not record.ref and not record.path:
            return
        for known in self.artifacts:
            if record.ref and known.ref == record.ref:
                return
            if record.path and known.path == record.path:
                return
        self.artifacts.append(record)

    def add_confirmation(self, record: ConfirmationRecord) -> None:
        self.confirmations.append(record)

    def add_read(self, record: ReadRecord) -> None:
        if len(self.reads) < 32:
            self.reads.append(record)

    def add_context_event(self, record: LifecycleRecord) -> None:
        """写入上下文生命周期事实；同一 action/来源/版本/请求只留一条。"""
        if len(self.context_events) >= 64:
            return
        for known in self.context_events:
            if (
                known.action == record.action
                and known.source_id == record.source_id
                and known.version == record.version
                and known.request_id == record.request_id
            ):
                return
        self.context_events.append(record)

    def lifecycle_summary(self) -> dict[str, int]:
        folded = sum(1 for item in self.context_events if item.action == "fold")
        superseded = sum(
            1
            for item in self.context_events
            if item.action == "fold" and item.status == "superseded"
        )
        recovered = sum(1 for item in self.context_events if item.action == "recover")
        revoked = sum(1 for item in self.context_events if item.action == "revoke")
        conflicts = sum(1 for item in self.context_events if item.action == "conflict")
        return {
            "folded": folded,
            "superseded": superseded,
            "recovered": recovered,
            "revoked": revoked,
            "conflicts": conflicts,
        }
