"""TaskSpec：把意图编译成一份可执行、可验收的任务合同。

与 `TaskState` 的分工是这一层最容易被搅混的地方，所以固定在这里：

- **TaskSpec 是合同**：目标、范围、子目标、输入输出、验收条件、确认点。
  用户改目标才改它，改一次 `revision` 加一。
- **TaskState 是进度**：做到哪一步、还剩什么、卡在哪。执行过程中一直在变。

验收条件必须**能机器检查**，否则 Phase 8 的交付校验只能再写一段提示词。
所以每一项都带 `kind`（见 `ACCEPTANCE_KINDS`）；需要专业判断的写
`review_required`，明确交给评审，不伪装成布尔条件。批量覆盖与质量另带
`metric` 与阈值，读清单计数判定。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from vsagent.core.agent.roles.catalog import (
    AGENTS,
    INPUT_PRODUCERS,
    PREPARE_DEFAULT_SCOPE,
    PREPARE_SCOPE_INPUTS,
    PREPARE_SCOPE_PRODUCES,
    PREPARE_SCOPES,
    ROLE_REQUIRED_INPUTS,
    STAGES,
    SUBGOAL_INPUT_KEYS,
)
from vsagent.core.agent.roles.contracts.base import (
    SCHEMA_VERSION,
    ContractError,
    check_version,
    choice,
    mapping,
    number,
    records,
    reject_unknown,
    text,
    texts,
)

TASK_STATUSES: tuple[str, ...] = (
    "draft",
    "ready",
    "running",
    "blocked",
    "done",
    "failed",
    "cancelled",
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
"""前五种是原来那套判定；后两种读清单 `counts`，只比数量与比率。

`review_required` 是显式的人工入口，不许拿它冒充「已验收」。
"""

COVERAGE_MODES: tuple[str, ...] = ("pilot", "full_library")
"""试跑按 `expected_docked` 判，全库按源清单减去显式排除判。"""

BATCH_METRICS: tuple[str, ...] = ("ingest", "prepare", "docking", "qualified")
"""`batch_coverage` 能比的计数；`qualified` 比的是可对接集合内的完成率。"""

SCREENING_STRATEGIES: tuple[str, ...] = (
    "structure_based",
    "similarity_based",
    "hypothesis_driven",
    "generative",
)
"""筛选主策略与辅助策略。多标签表达混合策略，不做互斥枚举。"""

LIGAND_SOURCE_KINDS: tuple[str, ...] = (
    "known_ligands",
    "homolog_ligands",
    "commercial_library",
    "fragment_library",
    "custom_library",
    "generated_library",
    "user_supplied",
)
"""配体来源类别。具体库名写在 `label`，类别只用于规则与统计。"""

CANDIDATE_OBJECTIVES: tuple[str, ...] = (
    "hit_discovery",
    "mechanism_probe",
    "negative_control",
    "reference",
)
"""本轮预期产生的候选组。具体分子的用途由 Analysis 在候选表或报告中标注。"""


def acceptance_scope(value: Any, field: str = "acceptance_scope") -> dict[str, Any]:
    """验收规模：以完整源清单为分母，系统不能自行缩小。

    `full_library` 时 `expected_docked` 由 `source_total` 减去显式排除算出；
    写了不一致的数当场报错，避免两个分母各说各话。
    """
    if value is None:
        return {}
    row = mapping(value, field)
    reject_unknown(
        row,
        {
            "source_total",
            "expected_docked",
            "coverage_mode",
            "allow_exclusions",
            "exclusions",
        },
        name=field,
    )
    out: dict[str, Any] = {}
    for key in ("source_total", "expected_docked"):
        if key in row:
            out[key] = int(number(row[key], f"{field}.{key}", low=0))
    mode = str(row.get("coverage_mode") or "").strip()
    if mode:
        out["coverage_mode"] = choice(mode, COVERAGE_MODES, f"{field}.coverage_mode")
    allow = row.get("allow_exclusions", False)
    if not isinstance(allow, bool):
        raise ContractError(f"{field}.allow_exclusions 应当是 true 或 false")
    out["allow_exclusions"] = allow
    excluded = list(texts(row.get("exclusions") or (), f"{field}.exclusions"))
    if excluded and not allow:
        raise ContractError(
            f"{field}.exclusions 非空时必须同时写 allow_exclusions=true；"
            "否则排除项没有用户授权"
        )
    out["exclusions"] = excluded
    if out.get("coverage_mode") == "full_library":
        total = out.get("source_total", 0)
        if total <= 0:
            raise ContractError(f"{field}.coverage_mode=full_library 需要 source_total")
        expected = max(total - len(excluded), 0)
        written = out.get("expected_docked")
        if written is not None and written != expected:
            raise ContractError(
                f"{field}.expected_docked={written} 与全库口径不一致："
                f"source_total {total} 减排除 {len(excluded)} 应为 {expected}"
            )
        out["expected_docked"] = expected
    return out


def _named_rows(rows: Any, field_name: str, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """一组对象，每一项都要有这几个非空文本字段。"""
    out = records(rows, field_name)
    for index, row in enumerate(out):
        for key in keys:
            value = row.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ContractError(f"{field_name}[{index}].{key} 不能为空")
            row[key] = value.strip()
    return out


def stable_goal_id(agent: str, goal: str) -> str:
    """子目标的稳定编号：角色与目标不变时编号不变，目标文字改写由编译器沿用旧号。"""
    body = f"{agent.strip()}\n{goal.strip()}".encode("utf-8")
    return "goal-" + hashlib.sha1(body).hexdigest()[:10]


def prepare_scope(value: Any, field: str, agent: str) -> str:
    """读 Prepare 子目标的范围；其他角色不接受这个字段。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    scope = text(value, field)
    if agent != "prepare":
        raise ContractError(f"{field} 只能写在 prepare 子目标上，{agent} 不接受")
    return choice(scope, PREPARE_SCOPES, field)


def subgoal_inputs(value: Any, field: str) -> tuple[str, ...]:
    """子目标声明这一步需要的输入键；未知键当场报出来。

    这些键决定路由补哪些上游：写 `docking_result` 会补对接，写 `pocket` 会补
    口袋。键没有生产角色时，写了也无人可补，所以只收 `INPUT_PRODUCERS` 的键。
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return ()
    keys = _unique_texts(value, field)
    unknown = [key for key in keys if key not in SUBGOAL_INPUT_KEYS]
    if unknown:
        raise ContractError(
            f"{field} 里有不认识的输入键：{'、'.join(unknown)}；"
            f"可用：{'、'.join(SUBGOAL_INPUT_KEYS)}"
        )
    return keys


def _unique_texts(value: Any, field_name: str) -> tuple[str, ...]:
    """一组不重复的文本。重复项直接报错，不静默去重。

    `texts()` 会去重；交付物与确认点是合同里的清单，重复说明写入方算错了，
    静默合并会让「为什么只派了一份」变得难以追查。
    """
    raw = value
    if raw is None:
        raw = ()
    elif isinstance(raw, str):
        raw = (raw,)
    if not isinstance(raw, (list, tuple)):
        raise ContractError(f"{field_name} 应当是字符串数组，收到 {type(raw).__name__}")
    out = texts(raw, field_name)
    if len(out) != len(raw):
        raise ContractError(f"{field_name} 里有重复项：{'、'.join(out)}")
    return out


def screening_plan(value: Any, field: str = "TaskSpec.screening_plan") -> dict[str, Any]:
    """归一化当前筛选策略。空对象表示本轮没有声明策略。

    策略只在 Research 给出配体空间之后才可靠，所以所有字段都可省略；
    一旦写了主策略或配体来源，就必须说明理由，免得变成没有依据的标签。
    """
    row = mapping(value, field)
    reject_unknown(
        row,
        {
            "primary_strategy",
            "supporting_strategies",
            "ligand_sources",
            "candidate_objectives",
            "strategy_rationale",
            "revision_note",
        },
        name=field,
    )
    out: dict[str, Any] = {}
    primary = text(
        row.get("primary_strategy"), f"{field}.primary_strategy", allow_empty=True
    )
    if primary:
        out["primary_strategy"] = choice(
            primary, SCREENING_STRATEGIES, f"{field}.primary_strategy"
        )

    raw_support = row.get("supporting_strategies")
    supporting = (
        _unique_texts(raw_support, f"{field}.supporting_strategies")
        if raw_support
        else ()
    )
    for index, item in enumerate(supporting):
        choice(item, SCREENING_STRATEGIES, f"{field}.supporting_strategies[{index}]")
    if primary and primary in supporting:
        raise ContractError(f"{field}.supporting_strategies 不能重复主策略 {primary}")
    if supporting:
        out["supporting_strategies"] = list(supporting)

    raw_sources = records(row.get("ligand_sources"), f"{field}.ligand_sources")
    sources: list[dict[str, Any]] = []
    for index, source in enumerate(raw_sources):
        where = f"{field}.ligand_sources[{index}]"
        reject_unknown(
            source,
            {"source", "label", "rationale", "evidence_refs"},
            name=where,
        )
        kind = choice(source.get("source"), LIGAND_SOURCE_KINDS, f"{where}.source")
        label = text(source.get("label"), f"{where}.label", allow_empty=True)
        rationale = text(source.get("rationale"), f"{where}.rationale")
        raw_refs = source.get("evidence_refs")
        refs = _unique_texts(raw_refs, f"{where}.evidence_refs") if raw_refs else ()
        entry: dict[str, Any] = {"source": kind, "rationale": rationale}
        if label:
            entry["label"] = label
        if refs:
            entry["evidence_refs"] = list(refs)
        sources.append(entry)
    if sources:
        out["ligand_sources"] = sources

    raw_objectives = row.get("candidate_objectives")
    objectives = (
        _unique_texts(raw_objectives, f"{field}.candidate_objectives")
        if raw_objectives
        else ()
    )
    for index, item in enumerate(objectives):
        choice(item, CANDIDATE_OBJECTIVES, f"{field}.candidate_objectives[{index}]")
    if objectives:
        out["candidate_objectives"] = list(objectives)

    rationale = text(
        row.get("strategy_rationale"), f"{field}.strategy_rationale", allow_empty=True
    )
    if (primary or sources) and not rationale:
        raise ContractError(f"{field}.strategy_rationale 不能为空：写了策略或来源就要说明依据")
    if rationale:
        out["strategy_rationale"] = rationale

    note = text(row.get("revision_note"), f"{field}.revision_note", allow_empty=True)
    if note:
        out["revision_note"] = note
    return out


def screening_plan_line(plan: Any, limit: int = 160) -> str:
    """把当前策略压成一行，给上下文与派发预览用。"""
    row = mapping(plan, "screening_plan")
    strategies = [
        str(row.get("primary_strategy") or "").strip(),
        *[str(item).strip() for item in row.get("supporting_strategies") or ()],
    ]
    strategies = [item for item in strategies if item]
    source_labels = []
    for item in row.get("ligand_sources") or ():
        if not isinstance(item, dict):
            continue
        source = str(item.get("label") or item.get("source") or "").strip()
        if source and source not in source_labels:
            source_labels.append(source)
    objectives = [
        str(item).strip()
        for item in row.get("candidate_objectives") or ()
        if str(item).strip()
    ]
    parts = []
    if strategies:
        parts.append(" + ".join(strategies))
    if source_labels:
        parts.append("来源：" + "、".join(source_labels[:4]))
    if objectives:
        parts.append("目的：" + "、".join(objectives))
    rationale = str(row.get("strategy_rationale") or "").strip()
    if rationale:
        parts.append("理由：" + rationale)
    return "；".join(parts)[:limit]


@dataclass
class TaskSpec:
    """一次科研任务的合同。"""

    task_id: str
    objective: str
    campaign_id: str = ""
    roles: tuple[str, ...] = ()
    research_scope: dict[str, Any] = field(default_factory=dict)
    screening_plan: dict[str, Any] = field(default_factory=dict)
    subgoals: list[dict[str, Any]] = field(default_factory=list)
    constraints: tuple[str, ...] = ()
    exclusions: tuple[str, ...] = ()
    required_inputs: list[dict[str, Any]] = field(default_factory=list)
    available_inputs: dict[str, Any] = field(default_factory=dict)
    required_outputs: tuple[str, ...] = ()
    evidence_requirements: tuple[str, ...] = ()
    acceptance_scope: dict[str, Any] = field(default_factory=dict)
    acceptance_criteria: list[dict[str, Any]] = field(default_factory=list)
    approval_points: tuple[str, ...] = ()
    status: str = "draft"
    revision: int = 0
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        self.task_id = text(self.task_id, "TaskSpec.task_id")
        self.objective = text(self.objective, "TaskSpec.objective")
        self.campaign_id = text(self.campaign_id, "TaskSpec.campaign_id", allow_empty=True)
        self.status = choice(self.status, TASK_STATUSES, "TaskSpec.status")
        self.revision = int(number(self.revision, "TaskSpec.revision", low=0))
        self.research_scope = mapping(self.research_scope, "TaskSpec.research_scope")
        self.screening_plan = screening_plan(
            self.screening_plan, "TaskSpec.screening_plan"
        )
        self.available_inputs = mapping(self.available_inputs, "TaskSpec.available_inputs")
        self.constraints = texts(self.constraints, "TaskSpec.constraints")
        self.exclusions = texts(self.exclusions, "TaskSpec.exclusions")
        self.subgoals = _named_rows(self.subgoals, "TaskSpec.subgoals", ("goal",))
        for index, row in enumerate(self.subgoals):
            agent = row.get("agent")
            if not isinstance(agent, str) or not agent.strip():
                raise ContractError(
                    f"TaskSpec.subgoals[{index}].agent 不能为空：每个子目标都要有负责角色"
                )
            if agent.strip() not in AGENTS:
                raise ContractError(
                    f"TaskSpec.subgoals[{index}].agent 不认识：{agent!r}。"
                    f"可用：{'、'.join(AGENTS)}"
                )
            row["agent"] = agent.strip()
            stage = row.get("stage")
            if stage is None or (isinstance(stage, str) and not stage.strip()):
                row.pop("stage", None)
            else:
                if not isinstance(stage, str) or stage.strip() not in STAGES:
                    raise ContractError(
                        f"TaskSpec.subgoals[{index}].stage 不认识：{stage!r}。"
                        f"可用：{'、'.join(STAGES)}"
                    )
                row["stage"] = stage.strip()
            scope = prepare_scope(
                row.get("scope"),
                f"TaskSpec.subgoals[{index}].scope",
                row["agent"],
            )
            if scope:
                row["scope"] = scope
            else:
                row.pop("scope", None)
            keys = subgoal_inputs(
                row.get("inputs"), f"TaskSpec.subgoals[{index}].inputs"
            )
            if keys:
                row["inputs"] = list(keys)
            else:
                row.pop("inputs", None)
            goal_id = str(row.get("goal_id") or "").strip()
            row["goal_id"] = goal_id or stable_goal_id(agent.strip(), str(row.get("goal") or ""))
        raw_roles = self.roles
        if not raw_roles and self.subgoals:
            raw_roles = tuple(str(row.get("agent") or "") for row in self.subgoals)
        roles: list[str] = []
        for name in texts(raw_roles, "TaskSpec.roles"):
            if name not in AGENTS:
                raise ContractError(
                    f"TaskSpec.roles 里有不存在的角色：{name}。"
                    f"可用：{'、'.join(AGENTS)}"
                )
            if name not in roles:
                roles.append(name)
        self.roles = tuple(roles)
        extra = sorted({row["agent"] for row in self.subgoals} - set(self.roles))
        if extra:
            raise ContractError(
                f"TaskSpec.subgoals 里的角色不在 roles 里：{'、'.join(extra)}"
            )
        self.required_inputs = _named_rows(
            self.required_inputs, "TaskSpec.required_inputs", ("name",)
        )
        self.required_outputs = _unique_texts(
            self.required_outputs, "TaskSpec.required_outputs"
        )
        self.evidence_requirements = _unique_texts(
            self.evidence_requirements, "TaskSpec.evidence_requirements"
        )
        self.acceptance_scope = acceptance_scope(
            self.acceptance_scope, "TaskSpec.acceptance_scope"
        )
        self.approval_points = _unique_texts(
            self.approval_points, "TaskSpec.approval_points"
        )
        self.acceptance_criteria = _named_rows(
            self.acceptance_criteria, "TaskSpec.acceptance_criteria", ("kind", "target")
        )
        for index, row in enumerate(self.acceptance_criteria):
            self.acceptance_criteria[index]["kind"] = choice(
                row["kind"], ACCEPTANCE_KINDS, f"TaskSpec.acceptance_criteria[{index}].kind"
            )

    def _requested_inputs(self, role: str) -> tuple[str, ...]:
        """这个角色在当前子目标里声明的输入；没声明时退回角色默认。

        声明即覆盖：验证类对接只写 `prepared_receptor` 与 `docking_result`
        时，不再顺带要求准备后的配体集。
        """
        declared: list[str] = []
        for row in self.subgoals:
            if str(row.get("agent") or "") != role:
                continue
            for key in row.get("inputs") or ():
                key = str(key)
                if key not in declared:
                    declared.append(key)
        if declared:
            return tuple(declared)
        return ROLE_REQUIRED_INPUTS.get(role, ())

    def prepare_scopes(self) -> tuple[str, ...]:
        """这份任务要求 Prepare 做哪几段。

        写了 Prepare 子目标就按子目标的范围；路由自动补出来的 Prepare 没有
        子目标，按下游角色实际需要的产物推范围：只要准备受体就不准备配体。
        """
        scopes = [
            str(row.get("scope") or PREPARE_DEFAULT_SCOPE)
            for row in self.subgoals
            if str(row.get("agent") or "") == "prepare"
        ]
        if scopes:
            return tuple(dict.fromkeys(scopes))
        keys = {
            key
            for role in self.roles
            if role != "prepare"
            for key in self._requested_inputs(role)
        }
        needs_receptor = "prepared_receptor" in keys
        needs_ligands = "prepared_ligand_set" in keys
        if needs_receptor and needs_ligands:
            return ("both",)
        if needs_ligands:
            return ("ligands",)
        if needs_receptor:
            return ("receptor",)
        return (PREPARE_DEFAULT_SCOPE,)

    def required_inputs_for(self, role: str) -> tuple[str, ...]:
        """某个角色开工前实际需要的输入键。

        Mechanism 没有角色级默认，由每个子目标自己写 `inputs`；Docking 与
        Affinity 有默认，子目标声明了就按声明的来。Prepare 仍按子目标范围取，
        声明额外的输入再并进去。
        """
        out: list[str] = []
        if role == "prepare":
            for scope in self.prepare_scopes():
                for key in PREPARE_SCOPE_INPUTS[scope]:
                    if key not in out:
                        out.append(key)
        else:
            out.extend(self._requested_inputs(role))
        for row in self.subgoals:
            if str(row.get("agent") or "") != role:
                continue
            for key in row.get("inputs") or ():
                if key not in out:
                    out.append(key)
        return tuple(out)

    def produced_inputs_for(self, role: str) -> tuple[str, ...]:
        """某个角色实际能产出哪些输入键；Prepare 只算这次范围里的产物。"""
        if role != "prepare":
            from vsagent.core.agent.roles import agents

            declared = agents.capability(role).get("outputs", ())
            if declared:
                return tuple(
                    key
                    for key in declared
                    if key in INPUT_PRODUCERS and role in INPUT_PRODUCERS[key]
                )
            return tuple(
                key for key, producers in INPUT_PRODUCERS.items() if role in producers
            )
        out: list[str] = []
        for scope in self.prepare_scopes():
            for key in PREPARE_SCOPE_PRODUCES[scope]:
                if key not in out:
                    out.append(key)
        return tuple(out)

    @property
    def machine_checks(self) -> list[dict[str, Any]]:
        """能机器判定的那几条。交付校验只认这一份。"""
        return [row for row in self.acceptance_criteria if row["kind"] != "review_required"]

    @property
    def review_checks(self) -> list[dict[str, Any]]:
        return [row for row in self.acceptance_criteria if row["kind"] == "review_required"]

    def uncovered_outputs(self) -> list[str]:
        """没有验收条件的交付物。空列表才说明每个交付物都有人管。"""
        covered = {row.get("output") or row.get("target") for row in self.acceptance_criteria}
        return [name for name in self.required_outputs if name not in covered]

    def with_updates(self, **changes: Any) -> "TaskSpec":
        """改一份副本并重新校验。改目标时 `revision` 由调用方显式加一。"""
        data = self.to_dict()
        data.update(changes)
        return TaskSpec.from_dict(data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "campaign_id": self.campaign_id,
            "objective": self.objective,
            "roles": list(self.roles),
            "research_scope": dict(self.research_scope),
            "screening_plan": dict(self.screening_plan),
            "subgoals": [dict(row) for row in self.subgoals],
            "constraints": list(self.constraints),
            "exclusions": list(self.exclusions),
            "required_inputs": [dict(row) for row in self.required_inputs],
            "available_inputs": dict(self.available_inputs),
            "required_outputs": list(self.required_outputs),
            "evidence_requirements": list(self.evidence_requirements),
            "acceptance_scope": dict(self.acceptance_scope),
            "acceptance_criteria": [dict(row) for row in self.acceptance_criteria],
            "approval_points": list(self.approval_points),
            "status": self.status,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "TaskSpec":
        reject_unknown(
            mapping(data, "TaskSpec"),
            {
                "schema_version",
                "task_id",
                "campaign_id",
                "objective",
                "roles",
                "research_scope",
                "screening_plan",
                "subgoals",
                "constraints",
                "exclusions",
                "required_inputs",
                "available_inputs",
                "required_outputs",
                "evidence_requirements",
                "acceptance_scope",
                "acceptance_criteria",
                "approval_points",
                "status",
                "revision",
            },
            name="TaskSpec",
        )
        return cls(
            task_id=data.get("task_id"),
            objective=data.get("objective"),
            campaign_id=data.get("campaign_id", ""),
            roles=tuple(data.get("roles") or ()),
            research_scope=data.get("research_scope") or {},
            screening_plan=data.get("screening_plan") or {},
            subgoals=data.get("subgoals") or [],
            constraints=tuple(data.get("constraints") or ()),
            exclusions=tuple(data.get("exclusions") or ()),
            required_inputs=data.get("required_inputs") or [],
            available_inputs=data.get("available_inputs") or {},
            required_outputs=tuple(data.get("required_outputs") or ()),
            evidence_requirements=tuple(data.get("evidence_requirements") or ()),
            acceptance_scope=data.get("acceptance_scope") or {},
            acceptance_criteria=data.get("acceptance_criteria") or [],
            approval_points=tuple(data.get("approval_points") or ()),
            status=data.get("status", "draft"),
            revision=data.get("revision", 0),
            schema_version=check_version(data.get("schema_version"), name="TaskSpec"),
        )
