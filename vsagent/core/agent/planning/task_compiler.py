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
from dataclasses import dataclass

from vsagent.core.agent.planning.notes import Note
from vsagent.core.agent.roles.catalog import OPERATIONS
from vsagent.core.agent.roles.contracts import IntentSpec, TaskSpec
from vsagent.core.agent.roles.templates import APPROVAL_ORDER, TEMPLATES, template_for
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


def default_task_id(intent: IntentSpec) -> str:
    """由意图内容派生任务号，保证同一份意图两次编译得到同一个号。"""
    body = json.dumps(intent.to_dict(), ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha1(body.encode("utf-8")).hexdigest()
    return f"task_{digest[:MINIMAL_TASK_ID_LENGTH]}"


class TaskCompiler:
    """把意图编译成任务合同。无状态，可重复调用。"""

    def compile(
        self,
        intent: IntentSpec,
        *,
        current: TaskSpec | None = None,
        task_id: str = "",
        campaign_id: str = "",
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
        subgoals = self._subgoals(intent, roles, current)
        outputs, approvals = self._assets(roles)
        checks, check_notes = self._checks(intent, outputs, current)
        warnings.extend(check_notes)

        objective = self._objective(intent, current)
        constraints = list(intent.constraints)
        exclusions = list(intent.exclusions)
        available_inputs = dict(intent.inputs)
        scope = {self._object_key(item): item.ref or item.label for item in intent.objects}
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
            scope = {**current.research_scope, **scope}

        task = TaskSpec(
            task_id=identifier,
            campaign_id=campaign,
            objective=objective,
            roles=tuple(roles),
            research_scope=scope,
            subgoals=subgoals,
            constraints=constraints,
            exclusions=exclusions,
            available_inputs=available_inputs,
            required_outputs=outputs,
            evidence_requirements=(EVIDENCE_REQUIREMENT,),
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
    ) -> list[dict[str, object]]:
        """模型写的子目标。延续与恢复任务补上当前规格里的旧步骤。"""
        merge = (
            current is not None
            and intent.task_relation in ("continue", "resume")
        )
        out: list[dict[str, object]] = []
        seen: set[tuple[str, str]] = set()

        def add(row: dict[str, object]) -> None:
            agent = str(row.get("agent") or "").strip()
            goal = str(row.get("goal") or "").strip()
            if agent not in roles or not goal:
                return
            key = (agent, goal)
            if key in seen:
                return
            seen.add(key)
            item: dict[str, object] = {"agent": agent, "goal": goal}
            stage = str(row.get("stage") or "").strip()
            if stage:
                item["stage"] = stage
            out.append(item)

        if merge:
            for row in current.subgoals:
                add(row)
        for row in intent.subgoals:
            add(row)
        return out

    @staticmethod
    def _assets(roles: list[str]) -> tuple[list[str], list[str]]:
        """从模板取交付物与确认点。"""
        outputs: list[str] = []
        approvals: list[str] = []
        for role in roles:
            template = template_for(role)
            for name in template.required_outputs:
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
            out.append({"kind": kind, "target": target, "output": output})

        if merge:
            for row in current.acceptance_criteria:
                add(row)
        for row in intent.acceptance_criteria:
            add(row)
        covered = {str(row.get("output") or "") for row in out}
        for name in outputs:
            if name not in covered:
                out.append(default_criterion(name))
        return out, notes
