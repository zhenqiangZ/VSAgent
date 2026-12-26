"""按 `AgentTask` 派发子会话：没跑完的同一条任务只派一次，报告按角色判。

与 `host.spawn` 的分工：

- `host.spawn` 只负责「起一条子会话」：复制历史、建循环、挂到会话树上；
- 这里是**结构化**入口：任务来自当次委派，带着角色、运行号、输入引用与交付物。
  模型调用 `dispatch_campaign` 时走的就是这一条。

派发前多一道判断——这份任务有没有超出这个角色的授权（`AgentProfile.check_task`），
以及这个任务号下还有没有一场没跑完。

**为什么按任务号幂等**：标题可以重名，目标可以改一个字；任务号绑定调用身份，
恢复时靠它找回同一份执行，独立请求则有新的调用标识。

**幂等只管没跑完的会话**：已经结束的子会话（done / failed / cancelled）再派一次
不会捡回来沿用，而是带一代代号（`…:ligand#2`）开新的。

**为什么默认不复制父会话历史**：结构化任务的输入已经写在 `input_refs` 里
（上游的 `artifact_refs` / `evidence_refs` 与用户给定的事实）。再把父会话的
聊天记录搬过去，既花额度，又让子 agent 把父会话的思路当成自己的前提。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from vsagent.core.models import INTERRUPTED_STATUS_NOTE, Session
from vsagent.core.agent.roles.contracts import AgentTask
from vsagent.core.agent.execution.host import MAX_DEPTH
from vsagent.core.agent.execution.projection import (
    task_fingerprint_for,
    split_task_attempt,
)
from vsagent.core.agent.roles.profiles import AgentProfile, profile
from vsagent.core.agent.roles.templates import delegation_prompt
from vsagent.core.agent.roles.delegation_scope import (
    combine_fingerprint,
    has_declared_scope,
    scope_of,
    validate_scope,
)
from vsagent.core.agent.execution.dependency import role_gaps
from vsagent.core.agent.execution.reports import Built, build, failed_calls
from vsagent.core.agent.validators import inputs as input_checks


class DispatcherError(RuntimeError):
    """派发被拒绝：深度、角色、授权或任务号冲突。"""


class DispatcherBlocked(DispatcherError):
    """必要输入资源不可用：该任务在启动子模型前按 blocked 返回。"""

    def __init__(
        self,
        message: str,
        *,
        issues: tuple[Any, ...] = (),
        next_action: str = "",
    ) -> None:
        super().__init__(message)
        self.issues = tuple(issues)
        self.next_action = next_action


@dataclass(frozen=True)
class Dispatch:
    """一次派发的结果。`created=False` 表示同一条任务还有一场没跑完，返回那个子会话。"""

    task: AgentTask
    session: Session
    created: bool
    reused: bool = False


PRIOR_FAILURE_SESSIONS = 3
PRIOR_FAILURE_CALLS = 3

# 每次派发都附在任务书末尾：限制任务范围，不限制实现方法。
# 与角色规则里的执行纪律互补，避免子 agent 把“工具可用”当成“应该继续做”。
EXECUTION_BOUNDARY_PROMPT = """执行边界（必须遵守）

本次只完成本任务书列出的目标与必交输出。用户明确要求与必要前提是硬要求；
可推断要求只用于指导方法，不作为完成门槛；可选扩展不是必做项，
仅在不影响主任务时自行判断是否处理，未处理不需要额外补偿。

执行时遵守：
1. 只做完成当前任务所必需的操作。不要因为工具、数据、算力或下游方法可用，
   就追加分析、计算、筛选、绘图、文件或新的工作阶段。
2. 在当前任务范围内可以自主选择方法、编写程序、组合已有工具；
   但不要改动与任务无关的文件、配置、工具或数据，也不要替换用户指定的对象、方法或限制。
3. 已有结果、产物和已成功的操作直接复用；条件未变时，
   不重复检索、不重复计算、不重复同一个失败调用。
4. 发现值得继续的问题、潜在优化或后续研究阶段时，只写进最终答复的“后续建议”，
   不要自动执行，不要自行转交其他角色或另开任务。
5. 满足本任务书列出的必交输出和交付要求后立即停止并交付，
   不要为了“更完整”继续追加工作。剩余步数和工具额度是上限，不是必须用完的额度。
6. 如果完成原任务确实需要扩大范围、明显增加资源消耗或改动任务外内容，
   先停下，说明需要什么、为什么需要以及影响；未获授权前不要执行。
7. 结束时逐项核对必交输出，使用 finish_task 如实登记
   completed / partial / blocked / failed，写清缺口、原因和影响；
   不要用文件生成或程序退出代替完成判断。

以上限制的是任务范围，不限制你选择方法、编写程序和做必要的失败恢复；
是否继续只取决于是否直接服务于当前必交输出。"""


def _title_for(spec: AgentProfile) -> str:
    """子会话默认标题：说明书标题里冒号前那一段（"结构与口袋：…" → "结构与口袋"）。"""
    return spec.title.split("：")[0]


def _next_task_id(task_id: str, children: Iterable[Session]) -> str:
    """同一条任务再派一次时用的新任务号：在原号后面加一代。

    已结束的子会话要留在会话树里，又不能被下一次 `find` 当成"这条任务已经派过"，
    所以新的一轮必须换一个号。按已有的最大代号加一，同一份会话树里重跑两次
    得到的号一致。
    """
    top = 1
    prefix = f"{task_id}#"
    for child in children:
        if child.task_id == task_id:
            top = max(top, 1)
        elif child.task_id.startswith(prefix) and child.task_id[len(prefix):].isdigit():
            top = max(top, int(child.task_id[len(prefix):]))
    return f"{task_id}#{top + 1}"


def _prior_failures(
    parent: Session, role: str, host: Any
) -> list[str]:
    """同角色此前没跑完的子会话，把失败的工具调用写成这次的约束。

    只取最近几场：更早的失败可能来自已经换掉的接口或输入，列进来只会让
    子 agent 绕开与当前任务无关的路。原因截成一行，完整记录留在那些子报告里。
    """
    failed = [
        child
        for child in host.children_of(parent.id)
        if child.agent_role == role and child.status == "failed"
    ]
    if not failed:
        return []
    lines: list[str] = []
    for child in failed[-PRIOR_FAILURE_SESSIONS:]:
        reason = child.status_note or child.last_exit_reason or "failed"
        calls = failed_calls(child, limit=PRIOR_FAILURE_CALLS)
        detail = "；".join(
            f"{item['tool']}（{item['failure_kind']}）：{item['reason']}"
            for item in calls
        )
        lines.append(
            f"- {child.task_id or child.id}，停在 {reason}"
            + (f"；{detail}" if detail else "")
        )
    return lines


def _context_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _requirement_lines(items: Iterable[str]) -> str:
    return "\n".join(str(item).strip() for item in items if str(item).strip())


def _task_book(
    task: AgentTask, spec: AgentProfile, *, prior: Iterable[str] = ()
) -> str:
    """Render the current delegation template; blank optional sections disappear.

    The task book carries the goal, user request/context, input references,
    requirement sources, constraints and the required delivery targets.
    Acceptance criteria stay with the principal: a worker cannot be asked to
    stop on fields it never sees.
    """
    lines: list[str] = []
    for key, value in task.input_refs.items():
        row = task.input_specs.get(key) if isinstance(task.input_specs, dict) else None
        meta = row if isinstance(row, dict) else {}
        lines.append(f"- {key}：{value}")
        description = str(meta.get("description") or "").strip()
        if description:
            lines.append(f"  说明：{description}")
        assets = meta.get("assets")
        if assets is not None:
            listed = "、".join(str(item) for item in assets) if assets else "仅登记元数据"
            lines.append(f"  需要资源：{listed}")
        if "required" in meta:
            lines.append(f"  必要性：{'必需' if meta.get('required') else '可选'}")
    for key, value in task.confirmed_context.items():
        if key in task.input_refs:
            continue
        lines.append(f"- {key}：{_context_text(value)}")
    inputs = "\n".join(lines)
    constraints = list(task.constraints)
    if prior:
        constraints.append("同角色此前的失败（当作约束，先避开同样的调用方式）：")
        constraints.extend(prior)
    book = delegation_prompt(
        goal=task.objective,
        user_request=task.user_request,
        background=task.background,
        confirmed_context=inputs,
        explicit_requirements=_requirement_lines(task.explicit_requirements),
        necessary_preconditions=_requirement_lines(task.necessary_preconditions),
        inferred_requirements=_requirement_lines(task.inferred_requirements),
        optional_extensions=_requirement_lines(task.optional_extensions),
        constraints="\n".join(constraints),
        required_outputs=_requirement_lines(task.required_outputs),
    )
    return book + "\n" + EXECUTION_BOUNDARY_PROMPT


class AgentDispatcher:
    """任务号 → 子会话的派发器。

    `host` 只用到三件东西：`spawn`、`children_of`。这样判据里可以用一个假的 host
    验派发规则，不必起整个应用。
    """

    def __init__(self, host: Any) -> None:
        self.host = host

    def find(self, parent: Session, task_id: str) -> Session | None:
        """这个任务号在本会话下最新派出去的子会话。没派过返回 None。

        按子会话上的字段找，不另存一份映射：状态文件里已经有这一份，另存一份
        会在重启后与它不一致——尤其是"派了但还没写完状态"的那一瞬间。

        同一条任务重派会换代号（`#2`、`#3`），这里要连代号一起认。只认基础号
        的话，上一代还在跑时重试会再开一代，几代同时跑同一件事。
        """
        if not task_id:
            return None
        requested_base, requested_attempt = split_task_attempt(task_id)
        prefix = f"{task_id}#"
        newest: Session | None = None
        newest_generation = 0
        newest_index = -1
        children = list(self.host.children_of(parent.id))
        for index, child in enumerate(children):
            child_base, child_attempt = split_task_attempt(child.task_id)
            generation = 0
            if child.task_id == task_id:
                generation = child_attempt or child.task_attempt or 1
            elif child.task_id.startswith(prefix) and child.task_id[len(prefix):].isdigit():
                generation = int(child.task_id[len(prefix):])
            elif requested_attempt == 0 and child_base == requested_base:
                # 只认同一条运行号（含 #N 代）。逻辑编号相同但调用标识不同的
                # 子会话属于另一份派发，不能拿来当作本次的执行恢复。
                generation = child_attempt or child.task_attempt or 1
            if generation <= 0:
                continue
            if generation > newest_generation or (
                generation == newest_generation and index > newest_index
            ):
                newest = child
                newest_generation = generation
                newest_index = index
        return newest

    def _ledger_for(self, session: Session) -> Any:
        lookup = getattr(self.host, "ledger_for", None)
        if callable(lookup):
            return lookup(session)
        return None

    def _can_reuse_completed(
        self, existing: Session, task: AgentTask, fingerprint: str, *, ledger: Any = None
    ) -> bool:
        """已完成旧运行只有内容与输入版本一致且报告合格时才复用。"""
        if existing.status != "done":
            return False
        # 旧会话没有指纹，无法证明输入、交付与约束未变，一律不复用。
        if not existing.input_fingerprint or existing.input_fingerprint != fingerprint:
            return False
        built = self.collect(existing, ledger=ledger)
        return built is not None and built.acceptable

    def dispatch(
        self,
        parent: Session,
        task: AgentTask,
        *,
        title: str = "",
        run: bool = True,
        reuse_completed: bool = False,
    ) -> Dispatch:
        """派发一份结构化任务。被拒绝时抛 `DispatcherError`，不建空会话。"""
        if (
            str(getattr(parent, "status", "")) == "cancelled"
            or str(getattr(parent, "campaign_state", "")) == "cancelled"
        ):
            raise DispatcherError("父会话已取消，不能再派发新任务")
        if parent.depth >= MAX_DEPTH:
            raise DispatcherError("子 agent 内不能再派发：把建议写进结论交回父会话")
        if task.role == "principal":
            raise DispatcherError("主 Agent 不向自己派发：它负责拆解与汇总")
        scope = scope_of(task)
        if has_declared_scope(task):
            scope_problems = validate_scope(scope)
            if scope_problems:
                raise DispatcherError("；".join(scope_problems))

        ledger = self._ledger_for(parent)
        declared = input_checks.specs_from_session(task.input_refs, task.input_specs)
        if declared.issues:
            invalid = tuple(issue for issue in declared.issues)
            raise DispatcherError("输入引用无效（invalid_ref）：" + input_checks.issue_message(invalid))
        bad = input_checks.validate_specs(declared.specs, ledger)
        fatal = tuple(
            issue for issue in bad
            if issue.code != input_checks.MISSING_ASSET
        )
        if fatal:
            raise DispatcherError("输入引用不可用：" + input_checks.issue_message(fatal))
        from vsagent.core.agent.execution import workspace as workspace_module

        plans = workspace_module.plan_specs(declared.specs, ledger)
        blocking = [
            plan for plan in plans
            if plan.required and plan.state not in (
                input_checks.READY, input_checks.METADATA_ONLY,
            )
        ]
        available_required = [
            plan for plan in plans
            if plan.required and plan.state in (
                input_checks.READY, input_checks.METADATA_ONLY,
            )
        ]
        gaps = role_gaps(
            task.role,
            input_refs=task.input_refs,
            ledger=ledger,
        )
        if (blocking and not available_required) or gaps:
            issues_block = tuple(
                input_checks.InputIssue(
                    plan.slot, plan.ref, plan.state, plan.reason,
                    plan.required, asset=plan.asset,
                )
                for plan in blocking
            ) + tuple(
                input_checks.InputIssue(
                    gap.key, "", input_checks.MISSING_ASSET, gap.reason, True,
                )
                for gap in gaps
            )
            change = input_checks.required_change(issues_block)
            message = input_checks.blocked_message(
                affected_goal=task.objective,
                issues=issues_block,
                completed_scope=(),
                required_change_text=change,
            )
            raise DispatcherBlocked(
                message, issues=issues_block, next_action=change,
            )
        from vsagent.core.agent.execution.projection import environment_fingerprint

        fingerprint = task_fingerprint_for(
            task,
            input_versions=input_checks.versions(task.input_refs.values(), ledger),
            environment=environment_fingerprint(),
        )
        if has_declared_scope(task):
            fingerprint = combine_fingerprint(fingerprint, scope)
        base_task_id, _ = split_task_attempt(task.task_id)
        existing = self.find(parent, task.task_id)
        run_task_id = task.task_id
        if existing is not None:
            if existing.agent_role != task.role:
                raise DispatcherError(
                    f"任务号 {task.task_id} 已经派给 {existing.agent_role}，"
                    f"不能再派给 {task.role}：先给这次改动作换一个新任务号"
                )
            # 还在待发或在跑的会话直接沿用：这一轮已经派过一次了。跑完的会话
            # 不复用——用户再次派发要的是新的结果，把上一轮的结论端回来等于没跑。
            # 上次退出时中断留下的 idle 没有执行者，不能当成待发会话再次复用。
            if existing.status == "running" or (
                existing.status == "idle"
                and existing.status_note != INTERRUPTED_STATUS_NOTE
            ):
                return Dispatch(task=task, session=existing, created=False)
            if reuse_completed and self._can_reuse_completed(
                existing, task, fingerprint, ledger=ledger
            ):
                return Dispatch(task=task, session=existing, created=False, reused=True)
            run_task_id = _next_task_id(
                base_task_id or task.task_id, self.host.children_of(parent.id)
            )

        try:
            spec = profile(task.role)
        except KeyError as error:
            raise DispatcherError(str(error)) from error
        problems = spec.check_task(task)
        if problems:
            raise DispatcherError("；".join(problems))

        # 不复制历史：终点与起点都在末尾，`fork_messages` 拿到的区间是空的。
        end = len(parent.messages)
        logical_id = task.logical_task_id or base_task_id or task.task_id
        attempt = split_task_attempt(run_task_id)[1] or 1
        # 父任务号只从已登记的运行记录取：根会话没有运行号就留空，
        # 不拿父会话号冒充一次派发的编号。
        parent_task_id = (
            task.parent_task_id
            or str(getattr(parent, "task_id", "") or "")
        )
        child = self.host.spawn(
            parent,
            title=title.strip() or _title_for(spec),
            task=_task_book(
                task, spec, prior=_prior_failures(parent, task.role, self.host)
            ),
            start=end,
            end=end,
            origin="agent",
            run=run,
            agent_role=task.role,
            task_id=run_task_id,
            campaign_id=task.campaign_id,
            task_dependencies=task.dependencies,
            parent_task_id=parent_task_id,
            logical_task_id=logical_id,
            invocation_id=task.invocation_id,
            task_attempt=attempt,
            input_fingerprint=fingerprint,
            # 子会话的任务状态只写它自己那几条约束与自己的目标，不再整份复制
            # 父会话的任务状态。任务书与状态两层看到的是同一份东西。
            constraints=task.constraints,
            goal=task.objective,
            input_refs=dict(task.input_refs),
            input_specs={str(k): dict(v) for k, v in (task.input_specs or {}).items()},
            required_outputs=task.required_outputs,
        )
        return Dispatch(task=task, session=child, created=True)

    def collect(self, session: Session, *, ledger: Any = None) -> Built | None:
        """把跑完的子会话转成报告，按它的角色判一遍。

        没有角色（自由文本派发）时返回 None：那种子会话没有说明书可依，
        硬判一遍只会用错标准。
        """
        if not session.agent_role:
            return None
        try:
            spec = profile(session.agent_role)
        except KeyError as error:
            raise DispatcherError(str(error)) from error
        return build(
            session,
            spec,
            task_id=session.task_id,
            campaign_id=session.campaign_id,
            ledger=ledger,
        )
