"""AgentTask 与 AgentReport：专业 Agent 的输入合同与交付格式。

Phase 1 只定义、不调度。定义在这里的原因与其它协议相同：形状先定，后面加
Agent 时不用反复改主流程。

两条硬规定：

- **报告只回传摘要与引用**：`artifact_refs` / `evidence_refs` 指向产物与证据，
  不把子会话的聊天记录塞进父上下文。否则多开几个 Agent，父上下文会线性膨胀。
- **报告必须能说"没做成"**：`status` 与 `limitations` 是一等字段。一份只说
  结论不说局限的报告，到汇总时没有办法与另一份区分可信程度。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from vsagent.core.agent.roles.contracts.base import (
    SCHEMA_VERSION,
    ContractError,
    check_version,
    choice,
    mapping,
    records,
    reject_unknown,
    text,
    texts,
)
ACCEPTANCE_KINDS: tuple[str, ...] = (
    "artifact_exists",      # 某个产物/文件在磁盘上
    "handle_registered",    # 登记表里有这个 handle
    "evidence_ref",         # 结论带了证据引用
    "approval_recorded",    # 某个确认点已被用户确认
    "review_required",      # 需要评审 Agent 或人工判断，不做布尔判定
    "batch_coverage",       # 某一阶段的完成量达到要求（读清单计数）
    "batch_quality",        # 某一阶段的可用率达到要求（读清单计数）
)

AGENT_TASK_STATUSES: tuple[str, ...] = (
    "pending",
    "running",
    "blocked",
    "done",
    "failed",
    "cancelled",
)

EXECUTION_STATUSES: tuple[str, ...] = ("finished", "failed", "cancelled", "interrupted")
# 任务做到哪一步。与运行状态分开：正常退出可以只做到 partial，中途停下也可以
# 已经交出全部成果。
TASK_STATUSES: tuple[str, ...] = ("completed", "partial", "blocked", "failed", "cancelled")


def _acceptance(rows: Any) -> list[dict[str, Any]]:
    out = records(rows, "acceptance_criteria")
    for index, row in enumerate(out):
        kind = text(row.get("kind"), f"acceptance_criteria[{index}].kind")
        row["kind"] = choice(kind, ACCEPTANCE_KINDS, f"acceptance_criteria[{index}].kind")
        row["target"] = text(row.get("target"), f"acceptance_criteria[{index}].target")
    return out


@dataclass
class AgentTask:
    """派给一个专业 Agent 的一份任务。"""

    task_id: str
    role: str
    objective: str
    # 父任务的目标。只作背景：子 agent 不该把它当成自己的交付物再完成一遍。
    background: str = ""
    # 需求来源：用户原话、已确认事实、明确要求、必要前提、可推断要求与可选扩展。
    # 只有 explicit_requirements 与 necessary_preconditions 能支撑必交输出。
    user_request: str = ""
    confirmed_context: dict[str, Any] = field(default_factory=dict)
    explicit_requirements: tuple[str, ...] = ()
    necessary_preconditions: tuple[str, ...] = ()
    inferred_requirements: tuple[str, ...] = ()
    optional_extensions: tuple[str, ...] = ()
    campaign_id: str = ""
    parent_task_id: str = ""
    # 逻辑委派编号与本次调用标识分开：前者按内容稳定，后者按持久化的
    # 工具调用 Part 生成，同一调用恢复不变，两次独立请求一定不同。
    logical_task_id: str = ""
    invocation_id: str = ""
    input_refs: dict[str, str] = field(default_factory=dict)
    # 槽位到结构化元数据的映射：说明、逻辑资源需求与必要性；不进入授权键。
    input_specs: dict[str, dict[str, Any]] = field(default_factory=dict)
    constraints: tuple[str, ...] = ()
    required_outputs: tuple[str, ...] = ()
    acceptance_criteria: list[dict[str, Any]] = field(default_factory=list)
    dependencies: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    # 计划里的字段表没有它，但 Phase 10 的「同一 task_id 只派一次」要靠它。
    status: str = "pending"
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        self.task_id = text(self.task_id, "AgentTask.task_id")
        self.role = text(self.role, "AgentTask.role")
        self.objective = text(self.objective, "AgentTask.objective")
        self.background = text(
            self.background, "AgentTask.background", allow_empty=True
        )
        self.user_request = text(
            self.user_request, "AgentTask.user_request", allow_empty=True
        )
        self.confirmed_context = mapping(
            self.confirmed_context, "AgentTask.confirmed_context"
        )
        self.explicit_requirements = texts(
            self.explicit_requirements, "AgentTask.explicit_requirements"
        )
        self.necessary_preconditions = texts(
            self.necessary_preconditions, "AgentTask.necessary_preconditions"
        )
        self.inferred_requirements = texts(
            self.inferred_requirements, "AgentTask.inferred_requirements"
        )
        self.optional_extensions = texts(
            self.optional_extensions, "AgentTask.optional_extensions"
        )
        self.campaign_id = text(self.campaign_id, "AgentTask.campaign_id", allow_empty=True)
        self.parent_task_id = text(
            self.parent_task_id, "AgentTask.parent_task_id", allow_empty=True
        )
        self.logical_task_id = text(
            self.logical_task_id, "AgentTask.logical_task_id", allow_empty=True
        )
        self.invocation_id = text(
            self.invocation_id, "AgentTask.invocation_id", allow_empty=True
        )
        if self.parent_task_id and self.parent_task_id == self.task_id:
            raise ContractError("AgentTask.parent_task_id 不能指向自己")
        self.status = choice(self.status, AGENT_TASK_STATUSES, "AgentTask.status")
        self.input_refs = self._input_refs(self.input_refs)
        self.input_specs = self._input_specs(self.input_specs)
        self.constraints = texts(self.constraints, "AgentTask.constraints")
        self.required_outputs = texts(self.required_outputs, "AgentTask.required_outputs")
        self.dependencies = texts(self.dependencies, "AgentTask.dependencies")
        if self.task_id in self.dependencies:
            raise ContractError("AgentTask.dependencies 不能包含自己")
        self.permissions = texts(self.permissions, "AgentTask.permissions")
        self.acceptance_criteria = _acceptance(self.acceptance_criteria)

    @staticmethod
    def _input_refs(value: Any) -> dict[str, str]:
        raw = mapping(value, "AgentTask.input_refs")
        out: dict[str, str] = {}
        for slot, ref in raw.items():
            name = text(slot, "AgentTask.input_refs 的槽位")
            if not isinstance(ref, str):
                raise ContractError(
                    f"AgentTask.input_refs[{name}] 应当是字符串句柄，"
                    f"收到 {type(ref).__name__}；不要把对象或字典当引用"
                )
            out[name] = text(ref, f"AgentTask.input_refs[{name}]")
        return out

    @staticmethod
    def _input_specs(value: Any) -> dict[str, dict[str, Any]]:
        raw = mapping(value, "AgentTask.input_specs")
        out: dict[str, dict[str, Any]] = {}
        for slot, item in raw.items():
            name = text(slot, "AgentTask.input_specs 的槽位")
            row = mapping(item, f"AgentTask.input_specs[{name}]")
            reject_unknown(
                row,
                {"description", "assets", "required", "source"},
                name=f"AgentTask.input_specs[{name}]",
            )
            clean: dict[str, Any] = {}
            if "description" in row:
                clean["description"] = text(
                    row.get("description") or "",
                    f"AgentTask.input_specs[{name}].description",
                    allow_empty=True,
                )
            if "assets" in row:
                raw_assets = row.get("assets")
                if raw_assets is None:
                    clean["assets"] = None
                elif not isinstance(raw_assets, (list, tuple)) or not all(
                    isinstance(asset, str) and asset.strip() for asset in raw_assets
                ):
                    raise ContractError(
                        f"AgentTask.input_specs[{name}].assets 应当是受控资源名数组"
                    )
                else:
                    clean["assets"] = [str(asset).strip() for asset in raw_assets]
            if "required" in row:
                required = row.get("required")
                if not isinstance(required, bool):
                    raise ContractError(
                        f"AgentTask.input_specs[{name}].required 应当是布尔值"
                    )
                clean["required"] = required
            if "source" in row:
                clean["source"] = text(
                    row.get("source") or "delegation",
                    f"AgentTask.input_specs[{name}].source",
                )
            out[name] = clean
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "campaign_id": self.campaign_id,
            "parent_task_id": self.parent_task_id,
            "logical_task_id": self.logical_task_id,
            "invocation_id": self.invocation_id,
            "role": self.role,
            "objective": self.objective,
            "background": self.background,
            "user_request": self.user_request,
            "confirmed_context": dict(self.confirmed_context),
            "explicit_requirements": list(self.explicit_requirements),
            "necessary_preconditions": list(self.necessary_preconditions),
            "inferred_requirements": list(self.inferred_requirements),
            "optional_extensions": list(self.optional_extensions),
            "input_refs": dict(self.input_refs),
            "input_specs": {
                str(key): dict(value) for key, value in self.input_specs.items()
            },
            "constraints": list(self.constraints),
            "required_outputs": list(self.required_outputs),
            "acceptance_criteria": [dict(row) for row in self.acceptance_criteria],
            "dependencies": list(self.dependencies),
            "permissions": list(self.permissions),
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "AgentTask":
        reject_unknown(
            mapping(data, "AgentTask"),
            {
                "schema_version",
                "task_id",
                "campaign_id",
                "parent_task_id",
                "logical_task_id",
                "invocation_id",
                "role",
                "objective",
                "background",
                "user_request",
                "confirmed_context",
                "explicit_requirements",
                "necessary_preconditions",
                "inferred_requirements",
                "optional_extensions",
                "input_refs",
                "input_specs",
                "constraints",
                "required_outputs",
                "acceptance_criteria",
                "dependencies",
                "permissions",
                "status",
            },
            name="AgentTask",
        )
        return cls(
            task_id=data.get("task_id"),
            role=data.get("role"),
            objective=data.get("objective"),
            background=data.get("background", ""),
            user_request=data.get("user_request", ""),
            confirmed_context=data.get("confirmed_context") or {},
            explicit_requirements=tuple(data.get("explicit_requirements") or ()),
            necessary_preconditions=tuple(data.get("necessary_preconditions") or ()),
            inferred_requirements=tuple(data.get("inferred_requirements") or ()),
            optional_extensions=tuple(data.get("optional_extensions") or ()),
            campaign_id=data.get("campaign_id", ""),
            parent_task_id=data.get("parent_task_id", ""),
            logical_task_id=data.get("logical_task_id", ""),
            invocation_id=data.get("invocation_id", ""),
            input_refs=data.get("input_refs") or {},
            input_specs=data.get("input_specs") or {},
            constraints=tuple(data.get("constraints") or ()),
            required_outputs=tuple(data.get("required_outputs") or ()),
            acceptance_criteria=data.get("acceptance_criteria") or [],
            dependencies=tuple(data.get("dependencies") or ()),
            permissions=tuple(data.get("permissions") or ()),
            status=data.get("status", "pending"),
            schema_version=check_version(data.get("schema_version"), name="AgentTask"),
        )

    def scope(self):
        """按 C6 字段读出本次委派的范围；空项在渲染时省略。"""
        from vsagent.core.agent.roles.delegation_scope import scope_of

        return scope_of(self)


@dataclass
class AgentReport:
    """一个专业 Agent 交回来的结构化报告。

    运行状态（怎么结束）与任务状态（做到哪一步）分开：正常退出不等于完成，
    中途停下也不等于没交付。`answer` 是本次确认的正式正文，`produced_refs`
    是本次真正交出的引用；父会话按这两个字段判断，不再从最后一段文字里猜。
    """

    task_id: str
    agent_role: str
    execution_status: str = "finished"
    task_status: str = "completed"
    campaign_id: str = ""
    session_id: str = ""
    # 报告文件的绝对路径；报告还没归档时为空。
    report_ref: str = ""
    # 本次确认的正式回答。多段按出现顺序拼接，已经去掉过程草稿与文件通知。
    answer: str = ""
    # 子任务自己给的可交付概要；回答超长时摘要优先用它，不另发模型请求。
    summary: str = ""
    key_findings: list[str] = field(default_factory=list)
    # 子会话查回来的证据对象（编号、正文、来源、类别、时间）。
    evidence: list[dict[str, Any]] = field(default_factory=list)
    # 本次用到的引用（输入、只读查询里提到的对象）与本次产出的引用，分开记。
    used_refs: tuple[str, ...] = ()
    produced_refs: tuple[str, ...] = ()
    # 交付物：{ref, path, kind, readable}。文件任务按它核对真实存在与可读。
    deliverables: list[dict[str, Any]] = field(default_factory=list)
    limitations: tuple[str, ...] = ()
    unresolved_questions: tuple[str, ...] = ()
    blocked_reason: str = ""
    next_action: str = ""
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        self.task_id = text(self.task_id, "AgentReport.task_id")
        self.agent_role = text(self.agent_role, "AgentReport.agent_role")
        self.campaign_id = text(self.campaign_id, "AgentReport.campaign_id", allow_empty=True)
        self.session_id = text(self.session_id, "AgentReport.session_id", allow_empty=True)
        self.report_ref = text(self.report_ref, "AgentReport.report_ref", allow_empty=True)
        self.execution_status = choice(
            self.execution_status, EXECUTION_STATUSES, "AgentReport.execution_status"
        )
        self.task_status = choice(
            self.task_status, TASK_STATUSES, "AgentReport.task_status"
        )
        self.answer = text(self.answer, "AgentReport.answer", allow_empty=True)
        self.summary = text(self.summary, "AgentReport.summary", allow_empty=True)
        self.key_findings = texts(self.key_findings, "AgentReport.key_findings")
        self.evidence = self._evidence(self.evidence, "AgentReport.evidence")
        self.used_refs = texts(self.used_refs, "AgentReport.used_refs")
        self.produced_refs = texts(self.produced_refs, "AgentReport.produced_refs")
        self.deliverables = self._deliverables(self.deliverables, "AgentReport.deliverables")
        self.limitations = texts(self.limitations, "AgentReport.limitations")
        self.unresolved_questions = texts(
            self.unresolved_questions, "AgentReport.unresolved_questions"
        )
        self.blocked_reason = text(
            self.blocked_reason, "AgentReport.blocked_reason", allow_empty=True
        )
        self.next_action = text(self.next_action, "AgentReport.next_action", allow_empty=True)
        if self.task_status == "completed" and not (
            self.answer.strip() or self.produced_refs or self.deliverables
        ):
            raise ContractError(
                "AgentReport.task_status=completed 却没有正式回答与有效交付："
                "空报告应当标 partial 或 blocked，否则汇总时会被当成已完成"
            )

    @staticmethod
    def _evidence(rows: Any, field_name: str) -> list[dict[str, Any]]:
        """校验证据对象：编号、正文、来源、类别四项必填。

        这里不按 `SearchEvidence` 的全套字段判：报告是跨进程交付的，
        调用方可能只给这四项；缺的字段由读取方补默认值。
        """
        out = records(rows, field_name)
        for index, row in enumerate(out):
            for key in ("id", "content", "source", "source_type"):
                row[key] = text(row.get(key), f"{field_name}[{index}].{key}")
            row.setdefault("title", "")
            row.setdefault("url", "")
        return out

    @staticmethod
    def _deliverables(rows: Any, field_name: str) -> list[dict[str, Any]]:
        """交付物至少要有引用或路径；可读性由框架核对后写回。"""
        out = records(rows, field_name)
        for index, row in enumerate(out):
            ref = text(row.get("ref"), f"{field_name}[{index}].ref", allow_empty=True)
            path = text(row.get("path"), f"{field_name}[{index}].path", allow_empty=True)
            if not ref and not path:
                raise ContractError(f"{field_name}[{index}] 至少要给 ref 或 path")
            row["ref"] = ref
            row["path"] = path
            row["kind"] = text(row.get("kind"), f"{field_name}[{index}].kind", allow_empty=True)
            row["readable"] = bool(row.get("readable", False))
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "campaign_id": self.campaign_id,
            "agent_role": self.agent_role,
            "session_id": self.session_id,
            "report_ref": self.report_ref,
            "execution_status": self.execution_status,
            "task_status": self.task_status,
            "answer": self.answer,
            "summary": self.summary,
            "key_findings": list(self.key_findings),
            "evidence": [dict(row) for row in self.evidence],
            "used_refs": list(self.used_refs),
            "produced_refs": list(self.produced_refs),
            "deliverables": [dict(row) for row in self.deliverables],
            "limitations": list(self.limitations),
            "unresolved_questions": list(self.unresolved_questions),
            "blocked_reason": self.blocked_reason,
            "next_action": self.next_action,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "AgentReport":
        reject_unknown(
            mapping(data, "AgentReport"),
            {
                "schema_version",
                "task_id",
                "campaign_id",
                "agent_role",
                "session_id",
                "report_ref",
                "execution_status",
                "task_status",
                "answer",
                "summary",
                "key_findings",
                "evidence",
                "used_refs",
                "produced_refs",
                "deliverables",
                "limitations",
                "unresolved_questions",
                "blocked_reason",
                "next_action",
            },
            name="AgentReport",
        )
        return cls(
            task_id=data.get("task_id"),
            agent_role=data.get("agent_role"),
            execution_status=data.get("execution_status", "finished"),
            task_status=data.get("task_status", "completed"),
            campaign_id=data.get("campaign_id", ""),
            session_id=data.get("session_id", ""),
            report_ref=data.get("report_ref", ""),
            answer=data.get("answer", ""),
            summary=data.get("summary", ""),
            key_findings=data.get("key_findings") or [],
            evidence=data.get("evidence") or [],
            used_refs=tuple(data.get("used_refs") or ()),
            produced_refs=tuple(data.get("produced_refs") or ()),
            deliverables=data.get("deliverables") or [],
            limitations=tuple(data.get("limitations") or ()),
            unresolved_questions=tuple(data.get("unresolved_questions") or ()),
            blocked_reason=data.get("blocked_reason", ""),
            next_action=data.get("next_action", ""),
            schema_version=check_version(data.get("schema_version"), name="AgentReport"),
        )
