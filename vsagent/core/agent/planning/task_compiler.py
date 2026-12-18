"""Task Specification Compiler：把 `IntentSpec` 编译成 `TaskSpec`。

子目标与验收条件可以由意图模型写；编译器只做四件事：

1. 按操作取角色，排除项只按原话保留；
2. 从角色模板取交付物与确认点；
3. 过滤、合并并去重模型写的子目标与验收条件；
4. 给没有验收条件的交付物按合同补默认条件。

模板只保留不随用户改口变化的资产清单。模型没写子目标时不报错：任务规格仍带着
角色，派发前由 `dispatch_campaign` 要求每个角色补一句任务书。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Any

from vsagent.core.agent.planning.input_binding import handle_like
from vsagent.core.agent.planning.notes import Note
from vsagent.core.agent.roles.catalog import (
    AGENTS,
    INPUT_KINDS,
    OPERATIONS,
    PREPARE_DEFAULT_SCOPE,
    ROLE_STAGES,
)
from vsagent.core.agent.roles.contracts import IntentSpec, TaskSpec
from vsagent.core.agent.roles.contracts.task import (
    prepare_scope,
    screening_plan,
    stable_goal_id,
    subgoal_inputs,
)
from vsagent.core.agent.roles.contracts.base import (
    ContractError,
    choice,
    mapping,
    records,
    reject_unknown,
    text,
    texts,
)
from vsagent.core.agent.roles.templates import (
    APPROVAL_ORDER,
    PREPARE_SCOPE_OUTPUTS,
    TEMPLATES,
    outputs_for,
    template_for,
)
from vsagent.core.agent.validators.output_contract import default_criterion

EVIDENCE_REQUIREMENT = "每条结论都要能追溯到结构、文献或计算产物（handle、编号或路径）"

MINIMAL_TASK_ID_LENGTH = 8


class CompileError(RuntimeError):
    """这份意图不该被编译成任务。"""


@dataclass(frozen=True)
class Compilation:
    """编译结果：任务本身，加上过程信息。"""

    task: TaskSpec
    warnings: tuple[Note, ...] = ()
    covered: tuple[str, ...] = ()
    uncovered: tuple[str, ...] = ()
    affected_roles: tuple[str, ...] = ()
    """这次修订新增了子目标的角色；派发时让它们的旧完成不再复用。"""
    affected_goals: tuple[str, ...] = ()
    """这次修订涉及的具体子目标编号；只剔除这些工作项的旧完成记录。"""


@dataclass(frozen=True)
class TaskPatch:
    """主控在派发时对当前任务规格提出的一组增量。

    子目标、约束、排除项与输入只增不减；`set_screening_plan` 例外，它替换
    当前筛选策略。它解决的是「策略要等研究结果出来才定」这一情形：主控在派发
    前把当前策略写进任务规格，策略变化时用 `revision_note` 说明原因。修改目标、
    删除子目标不在这里，前者仍走 `modify`。
    """

    add_subgoals: tuple[dict[str, Any], ...] = ()
    add_constraints: tuple[str, ...] = ()
    add_exclusions: tuple[str, ...] = ()
    add_inputs: dict[str, Any] = field(default_factory=dict)
    set_screening_plan: dict[str, Any] | None = None

    def is_empty(self) -> bool:
        return not (
            self.add_subgoals
            or self.add_constraints
            or self.add_exclusions
            or self.add_inputs
            or self.set_screening_plan is not None
        )

    @classmethod
    def from_dict(cls, data: Any) -> "TaskPatch":
        """读工具参数。字段名或取值不认识时当场报出来。"""
        row = mapping(data, "task_patch")
        reject_unknown(
            row,
            {
                "add_subgoals",
                "add_constraints",
                "add_exclusions",
                "add_inputs",
                "set_screening_plan",
            },
            name="task_patch",
        )
        subgoals: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for index, item in enumerate(
            records(row.get("add_subgoals"), "task_patch.add_subgoals")
        ):
            where = f"task_patch.add_subgoals[{index}]"
            extra = set(item) - {"agent", "goal", "stage", "scope", "inputs"}
            if extra:
                raise ContractError(f"{where} 里有不认识的字段：{'、'.join(sorted(extra))}")
            agent = choice(item.get("agent"), AGENTS, f"{where}.agent")
            goal = text(item.get("goal"), f"{where}.goal")
            keys = subgoal_inputs(item.get("inputs"), f"{where}.inputs")
            stage = item.get("stage")
            if stage is None or (isinstance(stage, str) and not stage.strip()):
                stage = ""
            else:
                stage = text(stage, f"{where}.stage")
                allowed = ROLE_STAGES.get(agent, ())
                if stage not in allowed:
                    raise ContractError(
                        f"{where}.stage={stage!r} 对 {agent} 不可用。"
                        f"可用：{'、'.join(allowed) or '不挂阶段'}"
                    )
            scope = prepare_scope(item.get("scope"), f"{where}.scope", agent)
            key = (agent, goal)
            if key in seen:
                continue
            seen.add(key)
            entry: dict[str, Any] = {"agent": agent, "goal": goal}
            if stage:
                entry["stage"] = stage
            if scope:
                entry["scope"] = scope
            if keys:
                entry["inputs"] = list(keys)
            subgoals.append(entry)

        raw_plan = row.get("set_screening_plan")
        patch = cls(
            add_subgoals=tuple(subgoals),
            add_constraints=texts(row.get("add_constraints"), "task_patch.add_constraints"),
            add_exclusions=texts(row.get("add_exclusions"), "task_patch.add_exclusions"),
            add_inputs=mapping(row.get("add_inputs"), "task_patch.add_inputs"),
            set_screening_plan=(
                screening_plan(raw_plan, "task_patch.set_screening_plan")
                if raw_plan is not None
                else None
            ),
        )
        if patch.is_empty():
            raise ContractError(
                "task_patch 是空的：至少写 add_subgoals、add_constraints、"
                "add_exclusions、add_inputs 或 set_screening_plan 之一"
            )
        return patch


def default_task_id(intent: IntentSpec) -> str:
    """由意图内容派生任务号，保证同一份意图两次编译得到同一个号。"""
    body = json.dumps(intent.to_dict(), ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha1(body.encode("utf-8")).hexdigest()
    return f"task_{digest[:MINIMAL_TASK_ID_LENGTH]}"


def _separate_descriptive_inputs(
    available_inputs: dict[str, Any],
    constraints: list[str],
    warnings: list[Note],
) -> dict[str, Any]:
    """描述性文字留在任务书里，`available_inputs` 只放句柄。

    前置检查按「键在不在」判定输入齐没齐；描述性文字留在表里，会让一个还没
    取到的口袋看起来已经给出。文字挪进限制，模型照样读得到，但不参与绑定。
    """
    cleaned = dict(available_inputs)
    for key in sorted(INPUT_KINDS):
        if key not in cleaned:
            continue
        raw = cleaned[key]
        values = list(raw) if isinstance(raw, (list, tuple, set)) else [raw]
        dropped = [value for value in values if not handle_like(value)]
        if not dropped:
            continue
        kept = [value for value in values if handle_like(value)]
        if kept:
            cleaned[key] = kept if isinstance(raw, (list, tuple, set)) else kept[0]
        else:
            cleaned.pop(key)
        body = "、".join(_short(value) for value in dropped)
        constraints.append(f"用户给出的 {key} 说明：{body}")
        warnings.append(
            Note(
                "input_not_handle",
                "available_inputs",
                f"{key} 的描述不算已提供：{body}",
            )
        )
    return cleaned


def _short(value: Any) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= 80 else text[:79] + "…"


class TaskCompiler:
    """把意图编译成任务合同。无状态，可重复调用。"""

    def compile(
        self,
        intent: IntentSpec,
        *,
        current: TaskSpec | None = None,
        task_id: str = "",
        campaign_id: str = "",
        additive: bool = False,
    ) -> Compilation:
        if intent.needs_clarification:
            raise CompileError("意图还没解析完（需要澄清），先问用户再编译")
        if intent.conversation_action != "execute":
            raise CompileError(f"{intent.conversation_action} 这一轮不编译任务")
        if intent.task_relation == "none":
            raise CompileError("与任务无关的这一轮不编译")
        if intent.task_relation == "continue" and not intent.operations:
            raise CompileError("只补约束不需要重新编译：沿用当前任务规格即可")

        kinds = self._kinds(intent)
        warnings: list[Note] = []
        if not kinds:
            raise CompileError("没有可执行的角色：意图里没有写出操作")

        covered = [agent for agent in kinds if agent in TEMPLATES]
        uncovered = [agent for agent in kinds if agent not in TEMPLATES]
        if uncovered:
            warnings.append(
                Note(
                    "role_without_template",
                    "operations",
                    f"这些角色没有专用模板，未纳入计划：{'、'.join(uncovered)}",
                )
            )

        # 延续与恢复保留完整角色范围：这一轮只跑没完成的部分，范围本身不能被
        # 这一句的操作冲掉。任务规格留下历史，活动角色由路由另算。
        roles = list(covered)
        if current is not None and intent.task_relation in ("continue", "resume"):
            roles = list(dict.fromkeys([*current.roles, *roles]))
        subgoals = self._subgoals(intent, roles, current, additive=additive)
        outputs, approvals = self._assets(roles, subgoals)
        checks, check_notes = self._checks(intent, outputs, current)
        warnings.extend(check_notes)

        objective = self._objective(intent, current)
        constraints = list(intent.constraints)
        exclusions = list(intent.exclusions)
        available_inputs = dict(intent.inputs)
        acceptance_scope_row = dict(intent.acceptance_scope)
        scope = {self._object_key(item): item.ref or item.label for item in intent.objects}
        plan: dict[str, Any] = {}
        revision = 0
        status = "ready"
        identifier = task_id or default_task_id(intent)
        campaign = campaign_id

        if current is not None and intent.task_relation != "new":
            identifier = current.task_id
            campaign = current.campaign_id or campaign
            revision = current.revision + 1
            status = current.status if current.status in ("running", "blocked") else "ready"
            constraints = list(current.constraints) + constraints
            exclusions = list(current.exclusions) + exclusions
            available_inputs = {**current.available_inputs, **available_inputs}
            acceptance_scope_row = {**current.acceptance_scope, **acceptance_scope_row}
            scope = {**current.research_scope, **scope}
            if intent.task_relation in ("continue", "resume"):
                plan = current.screening_plan

        available_inputs = _separate_descriptive_inputs(
            available_inputs, constraints, warnings
        )

        task = TaskSpec(
            task_id=identifier,
            campaign_id=campaign,
            objective=objective,
            roles=tuple(roles),
            research_scope=scope,
            screening_plan=plan,
            subgoals=subgoals,
            constraints=constraints,
            exclusions=exclusions,
            available_inputs=available_inputs,
            required_outputs=outputs,
            evidence_requirements=(EVIDENCE_REQUIREMENT,),
            acceptance_scope=acceptance_scope_row,
            acceptance_criteria=checks,
            approval_points=approvals,
            status=status,
            revision=revision,
        )
        return Compilation(
            task=task,
            warnings=tuple(warnings),
            covered=tuple(covered),
            uncovered=tuple(uncovered),
        )

    def apply_patch(self, current: TaskSpec | None, patch: TaskPatch) -> Compilation:
        """把主控提出的一组增量并进当前任务规格。

        新增子目标复用 `compile`：角色范围、交付物与验收条件仍由模板生成，
        避免派发工具另写一份资产推导。同一子目标、同一句要求或同一个输入值
        重复写入时任务规格不变，版本也不涨。
        """
        if current is None:
            raise CompileError("没有当前任务规格，不能修订")

        base_rows = [dict(row) for row in current.subgoals]
        existing = {
            (str(row.get("agent") or ""), str(row.get("goal") or "")): row
            for row in base_rows
        }
        fresh: list[dict[str, Any]] = []
        merged: list[str] = []
        affected_goals: list[str] = []
        for row in patch.add_subgoals:
            key = (str(row["agent"]), str(row["goal"]))
            if key in existing:
                target = existing[key]
                old = list(target.get("inputs") or ())
                keys = list(dict.fromkeys([*old, *(row.get("inputs") or ())]))
                if keys != old:
                    target["inputs"] = keys
                    if key[0] not in merged:
                        merged.append(key[0])
                    goal_id = str(target.get("goal_id") or "").strip()
                    if not goal_id:
                        goal_id = stable_goal_id(key[0], key[1])
                        target["goal_id"] = goal_id
                    if goal_id not in affected_goals:
                        affected_goals.append(goal_id)
                continue
            entry = dict(row)
            entry["goal_id"] = stable_goal_id(key[0], key[1])
            existing[key] = entry
            fresh.append(entry)
            if entry["goal_id"] not in affected_goals:
                affected_goals.append(str(entry["goal_id"]))
        constraints = tuple(
            item for item in patch.add_constraints if item not in current.constraints
        )
        exclusions = tuple(
            item for item in patch.add_exclusions if item not in current.exclusions
        )
        inputs = {
            key: value
            for key, value in patch.add_inputs.items()
            if current.available_inputs.get(key) != value
        }
        plan = (
            screening_plan(patch.set_screening_plan, "task_patch.set_screening_plan")
            if patch.set_screening_plan is not None
            else None
        )
        plan_changed = plan is not None and plan != current.screening_plan
        if (
            plan_changed
            and current.screening_plan
            and not str(plan.get("revision_note") or "").strip()
        ):
            raise ContractError(
                "筛选策略变化时要在 set_screening_plan.revision_note 写清原因"
            )
        if not (fresh or constraints or exclusions or inputs or merged or plan_changed):
            return Compilation(task=current)

        affected = tuple(
            dict.fromkeys([str(row["agent"]) for row in fresh] + merged)
        )
        if not fresh:
            merged_constraints = list(current.constraints) + list(constraints)
            notes: list[Note] = []
            merged_inputs = _separate_descriptive_inputs(
                {**current.available_inputs, **inputs}, merged_constraints, notes
            )
            changes: dict[str, Any] = {
                "subgoals": base_rows,
                "constraints": tuple(merged_constraints),
                "exclusions": tuple(current.exclusions) + exclusions,
                "available_inputs": merged_inputs,
                "status": current.status if current.status in ("running", "blocked") else "ready",
                "revision": current.revision + 1,
            }
            if plan_changed:
                changes["screening_plan"] = plan
            updated = current.with_updates(**changes)
            return Compilation(
                task=updated,
                warnings=tuple(notes),
                affected_roles=affected,
                affected_goals=tuple(affected_goals),
            )

        intent = IntentSpec(
            goal=current.objective,
            task_relation="continue",
            conversation_action="execute",
            operations=affected,
            subgoals=tuple(fresh),
            constraints=constraints,
            exclusions=exclusions,
            inputs=inputs,
        )
        base = replace(current, subgoals=base_rows) if merged else current
        compiled = self.compile(intent, current=base, additive=True)
        if plan_changed:
            # compile 已经加过这一版；策略在编译后写入，不再加第二次版本。
            compiled = replace(
                compiled, task=compiled.task.with_updates(screening_plan=plan)
            )
        return replace(
            compiled,
            affected_roles=affected,
            affected_goals=tuple(affected_goals),
        )

    @staticmethod
    def _objective(intent: IntentSpec, current: TaskSpec | None) -> str:
        if current is not None and intent.task_relation in ("continue", "resume"):
            return current.objective
        return intent.goal

    @staticmethod
    def _object_key(item: object) -> str:
        kind = str(getattr(item, "type", "object"))
        label = str(getattr(item, "label", ""))
        return f"{kind}:{label}"

    @staticmethod
    def _kinds(intent: IntentSpec) -> list[str]:
        """按角色顺序取操作。排除项不参与取舍，哪些操作入选由 operations 决定。"""
        return [agent for agent in OPERATIONS if agent in intent.operations]

    @staticmethod
    def _subgoals(
        intent: IntentSpec,
        roles: list[str],
        current: TaskSpec | None,
        *,
        additive: bool = False,
    ) -> list[dict[str, object]]:
        """模型写的子目标。延续与恢复任务补上当前规格里的旧步骤。

        这一轮给某个角色重写了子目标，就只保留新的：旧步骤多半已经做过，
        并进来会让它在重派时再跑一遍，任务书里也会同时出现两条不同目标。
        主控按增量修订任务时（`additive`）例外：那一批只是追加，旧步骤要留着。
        """
        merge = (
            current is not None
            and intent.task_relation in ("continue", "resume")
        )
        out: list[dict[str, object]] = []
        by_key: dict[tuple[str, str], dict[str, object]] = {}

        def pick_goal_id(
            agent: str, goal: str, keys: list[str], stage: str, scope: str
        ) -> str:
            if current is None:
                return stable_goal_id(agent, goal)
            for row in current.subgoals:
                if str(row.get("agent") or "") != agent:
                    continue
                if str(row.get("goal") or "") == goal:
                    existing = str(row.get("goal_id") or "").strip()
                    return existing or stable_goal_id(agent, goal)
            if not merge:
                # 修改任务重写目标文字时，同一角色同一阶段与输入的子目标被视为同一工作项。
                candidates = [
                    row
                    for row in current.subgoals
                    if str(row.get("agent") or "") == agent
                    and str(row.get("stage") or "").strip() == stage
                    and str(row.get("scope") or "").strip() == scope
                    and sorted(
                        str(item).strip()
                        for item in row.get("inputs") or ()
                        if str(item).strip()
                    )
                    == sorted(keys)
                ]
                if len(candidates) == 1:
                    existing = str(candidates[0].get("goal_id") or "").strip()
                    if existing:
                        return existing
            return stable_goal_id(agent, goal)

        def add(row: dict[str, object]) -> None:
            agent = str(row.get("agent") or "").strip()
            goal = str(row.get("goal") or "").strip()
            if agent not in roles or not goal:
                return
            keys = [
                str(item).strip()
                for item in row.get("inputs") or ()
                if str(item).strip()
            ]
            stage = str(row.get("stage") or "").strip()
            scope = str(row.get("scope") or "").strip()
            key = (agent, goal)
            if key in by_key:
                item = by_key[key]
                old = list(item.get("inputs") or ())
                merged = list(dict.fromkeys([*old, *keys]))
                if merged:
                    item["inputs"] = merged
                return
            goal_id = str(row.get("goal_id") or "").strip()
            if not goal_id:
                goal_id = pick_goal_id(agent, goal, keys, stage, scope)
            item: dict[str, object] = {
                "agent": agent,
                "goal": goal,
                "goal_id": goal_id,
            }
            if stage:
                item["stage"] = stage
            if scope:
                item["scope"] = scope
            if keys:
                item["inputs"] = list(dict.fromkeys(keys))
            by_key[key] = item
            out.append(item)

        old_rows = list(current.subgoals) if merge and current is not None else []
        if merge and not additive:
            rewritten = {
                str(row.get("agent") or "").strip() for row in intent.subgoals
            }
            old_rows = [
                row
                for row in old_rows
                if str(row.get("agent") or "").strip() not in rewritten
            ]
        for row in old_rows:
            add(row)
        for row in intent.subgoals:
            add(row)
        return out

    @staticmethod
    def _assets(
        roles: list[str], subgoals: list[dict[str, object]]
    ) -> tuple[list[str], list[str]]:
        """取交付物与确认点；Pocket 按阶段收窄，Prepare 按子目标范围只取要交的那几件。"""
        outputs: list[str] = []
        approvals: list[str] = []
        scopes = [
            str(row.get("scope") or PREPARE_DEFAULT_SCOPE)
            for row in subgoals
            if str(row.get("agent") or "") == "prepare"
        ] or [PREPARE_DEFAULT_SCOPE]
        for role in roles:
            template = template_for(role)
            names = (
                tuple(
                    name
                    for scope in dict.fromkeys(scopes)
                    for name in PREPARE_SCOPE_OUTPUTS[scope]
                )
                if role == "prepare"
                else outputs_for(role, subgoals)
            )
            for name in names:
                if name not in outputs:
                    outputs.append(name)
            for name in template.approval_points:
                if name not in approvals:
                    approvals.append(name)
        approvals.sort(
            key=lambda name: APPROVAL_ORDER.index(name)
            if name in APPROVAL_ORDER
            else 99
        )
        return outputs, approvals

    @staticmethod
    def _checks(
        intent: IntentSpec,
        outputs: list[str],
        current: TaskSpec | None,
    ) -> tuple[list[dict[str, object]], list[Note]]:
        """模型写的验收条件。延续与恢复任务补上当前规格里的旧条件。"""
        merge = (
            current is not None
            and intent.task_relation in ("continue", "resume")
        )
        out: list[dict[str, object]] = []
        notes: list[Note] = []
        seen: set[tuple[str, str]] = set()

        def add(row: dict[str, object]) -> None:
            kind = str(row.get("kind") or "").strip()
            target = str(row.get("target") or "").strip()
            output = str(row.get("output") or "").strip()
            if not kind or not target:
                return
            if not output and len(outputs) == 1:
                output = outputs[0]
            if output not in outputs:
                notes.append(
                    Note(
                        "acceptance_output_unknown",
                        "acceptance_criteria",
                        f"验收条件 {kind}：{target} 指向的交付物 {output or '（空）'} 不在本次清单里，已丢弃",
                    )
                )
                return
            key = (kind, target)
            if key in seen:
                return
            seen.add(key)
            entry = {"kind": kind, "target": target, "output": output}
            for key in ("metric", "expected", "min_rate"):
                if key in row:
                    entry[key] = row[key]
            if row.get("source"):
                entry["source"] = str(row["source"])
            elif kind in ("batch_coverage", "batch_quality"):
                # 用户在意图里写下的规模与阈值就是合同；不写来源时按合同算。
                entry["source"] = "contract"
            out.append(entry)

        if merge:
            for row in current.acceptance_criteria:
                add(row)
        for row in intent.acceptance_criteria:
            add(row)
        covered = {str(row.get("output") or "") for row in out}
        for name in outputs:
            if name not in covered:
                # 模板补的这一条是合同要求，验收不通过时调度器要拦下这一段。
                out.append({**default_criterion(name), "source": "contract"})
        return out, notes
