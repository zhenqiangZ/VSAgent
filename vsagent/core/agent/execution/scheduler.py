"""按依赖顺序派发一组任务：能并行的并行，依赖满足再往下。

调度只做四件事，每轮重复：

1. 把"依赖链上已经失败"的任务标成 `blocked`，不再派发；
2. 在并发上限内，按输入顺序把就绪的任务派出去；
3. 等这一批里有会话跑完（`AgentHost.wait`），按它的状态收报告；
4. 没有在跑的、也没有就绪的，收工。

三条刻意的做法：

- **上游的引用直接写进下游的 `input_refs`，不经聊天记录。** 下游要的是
  `receptor#1` 与那条文献链接，不是上游怎么一步步试出来的。这也让下游任务书
  在派发时就是完整的，子 agent 不必先问一句"上游产出了什么"。
- **失败只影响依赖它的节点。** 一个配体任务失败，不应该把并行的结构任务一起停掉；
  但依赖它的筛选任务确实不能跑，标 `blocked` 而不是 `failed`——它自己没做错事。
- **任务状态记在调度结果里，不写回 `AgentTask`。** 任务对象是计划的一部分，
  同一份计划重跑时还要用；把运行状态写进去，第二次跑就带着上一次的痕迹。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Mapping

from vsagent.core.agent.budget import (
    BudgetExceeded,
    FamilyBudget,
    task_run_reservation_id,
)
from vsagent.core.agent.roles.contracts import AgentTask
from vsagent.core.agent.execution.dependency import Graph, blocked, build, ready
from vsagent.core.agent.execution.dispatcher import AgentDispatcher, DispatcherBlocked, DispatcherError
from vsagent.core.agent.execution.reports import Built
from vsagent.core.agent.validators import acceptance

# 调度结果里的状态就是任务状态（`AgentReport.task_status`）。`partial` 表示
# 任务跑完了、报告也交了，但验收没通过：它既不进完成集合，也不能让下游照常
# 开跑——下游拿到的是没验收的输入。
SCHEDULE_STATUSES: tuple[str, ...] = (
    "completed",
    "partial",
    "blocked",
    "failed",
    "cancelled",
)


class SchedulerError(RuntimeError):
    """任务集合本身不成立（重号、缺依赖、有环）。"""


@dataclass(frozen=True)
class Outcome:
    """一个任务的结局。"""

    task_id: str
    status: str
    session_id: str = ""
    problems: tuple[str, ...] = ()
    # 主控侧的交付核对结果。子 agent 看不到验收条件，这些只能作建议，
    # 不能改它的状态。
    advisories: tuple[str, ...] = ()
    # 阻塞验收的发现代码。修复计划按它分流，不再从 problems 的文字里猜。
    codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.status not in SCHEDULE_STATUSES:
            raise SchedulerError(f"不认识的状态：{self.status}")


@dataclass(frozen=True)
class Schedule:
    """一次调度的结果。`outcomes` 与 `reports` 都按任务号索引。"""

    outcomes: dict[str, Outcome]
    reports: dict[str, Built]

    def done(self) -> list[str]:
        """通过验收、可以当作上游的任务。`partial` 不在里面。"""
        return [
            key
            for key, item in self.outcomes.items()
            if item.status == "completed"
        ]

    def partial(self) -> list[str]:
        return [key for key, item in self.outcomes.items() if item.status == "partial"]

    def unfinished(self) -> list[str]:
        """没有通过验收的任务，含 `partial`。"""
        return [
            key for key, item in self.outcomes.items() if item.status != "completed"
        ]


def _feed(task: AgentTask, reports: Mapping[str, Built]) -> AgentTask:
    """把直接上游的产物与证据写进这份任务的输入引用。

    只取**直接**依赖：隔了两层的引用由中间那层负责转交，一次全塞进来会让下游
    分不清哪些是它真正要用的。键名带上游任务号，撞名时不会互相覆盖。
    """
    extra_refs: dict[str, str] = {}
    extra_specs: dict[str, dict[str, Any]] = {}
    background_lines: list[str] = []
    for dep in task.dependencies:
        built = reports.get(dep)
        if built is None:
            continue
        report = built.report
        for index, ref in enumerate(report.produced_refs, start=1):
            if len(report.produced_refs) == 1:
                slot = f"上游产物 {dep}"
            else:
                slot = f"上游产物 {dep} #{index}"
            if slot in task.input_refs or slot in extra_refs:
                continue
            extra_refs[slot] = str(ref)
            extra_specs[slot] = {
                "description": f"直接上游 {dep} 的产物",
                "assets": None,
                "required": True,
                "source": "upstream",
            }
        urls = [
            str(item.get("url") or "").strip()
            for item in report.evidence
            if str(item.get("url") or "").strip()
        ]
        if urls:
            background_lines.append(f"上游证据 {dep}：" + "、".join(urls[:5]))
    if not extra_refs and not background_lines:
        return task
    refs = dict(task.input_refs)
    specs = {str(k): dict(v) for k, v in (task.input_specs or {}).items()}
    for slot, ref in extra_refs.items():
        refs.setdefault(slot, ref)
        specs.setdefault(slot, dict(extra_specs[slot]))
    background = task.background.strip()
    additions = [line for line in background_lines if line not in background]
    if additions:
        background = (background + "\n" if background else "") + "\n".join(additions)
    return replace(task, input_refs=refs, input_specs=specs, background=background)


class AgentScheduler:
    """把一组 `AgentTask` 跑完。

    `allowed` 不再按角色给：工具清单由会话的角色配置决定，调度器只负责启动。
    只有一套族，按任务给反而要抄一遍。
    """

    def __init__(
        self,
        dispatcher: AgentDispatcher,
        *,
        max_parallel: int = 3,
        poll: float = 1.0,
    ) -> None:
        self.dispatcher = dispatcher
        self.max_parallel = max(1, int(max_parallel))
        self.poll = max(0.0, float(poll))

    def _family_budget(self, parent: Any) -> FamilyBudget:
        """调度预占记在父任务家族的同一份账本上，子会话不会各拿一份完整额度。"""
        host = self.dispatcher.host
        root = parent
        if getattr(parent, "parent_id", "") or int(getattr(parent, "depth", 0) or 0) > 0:
            manager = getattr(host, "manager", None)
            getter = getattr(manager, "get_session", None)
            if callable(getter):
                found = getter(parent.family_id)
                if found is not None:
                    root = found
        return FamilyBudget(root)

    @staticmethod
    def _release_task_reservation(
        budget: FamilyBudget,
        reservations: dict[str, str],
        task_id: str,
        outcome: str,
        reason: str = "",
    ) -> None:
        reservation_id = reservations.pop(task_id, None)
        if reservation_id:
            budget.settle(reservation_id, outcome, reason=reason)

    async def run(
        self,
        parent: Any,
        tasks: list[AgentTask] | tuple[AgentTask, ...],
        *,
        timeout: float | None = None,
        role_timeouts: Mapping[str, float] | None = None,
        on_report: Callable[[AgentTask, Built], None] | None = None,
        on_dispatch: Callable[[AgentTask, Any], None] | None = None,
        bindings: Any = None,
        reuse_completed: bool = False,
        ledger: Any = None,
    ) -> Schedule:
        """跑到没有可派的为止。图不成立时抛 `SchedulerError`，一个都不派。

        `timeout` 是**整场**的上限；`role_timeouts` 是每个角色的上限（秒）。
        两者都到点时中断子会话、记失败并写清卡在哪，不静默丢下它继续烧。
        """
        graph: Graph = build(tasks)
        if not graph.ok:
            raise SchedulerError("；".join(graph.problems))

        host = self.dispatcher.host
        budgets = {str(role): float(sec) for role, sec in (role_timeouts or {}).items() if sec}
        done: set[str] = set()
        failed: set[str] = set()
        started: set[str] = set()
        # 会话号 → (任务号, 子会话)。带上会话对象，收报告时不用再回查管理器。
        live: dict[str, tuple[str, Any]] = {}
        outcomes: dict[str, Outcome] = {}
        reports: dict[str, Built] = {}
        deadline = None if timeout is None else time.monotonic() + timeout
        task_deadline: dict[str, float] = {}
        budget = self._family_budget(parent)
        task_reservations: dict[str, str] = {}
        run_token = secrets.token_hex(6)

        while True:
            if (
                str(getattr(parent, "status", "")) == "cancelled"
                or str(getattr(parent, "campaign_state", "")) == "cancelled"
            ):
                for session_id, (task, session) in list(live.items()):
                    live.pop(session_id, None)
                    cancel = getattr(host, "cancel", None)
                    if callable(cancel):
                        cancel(session.id)
                    self._release_task_reservation(
                        budget,
                        task_reservations,
                        task.task_id,
                        "release",
                        "父会话已取消，归还子任务预占",
                    )
                    failed.add(task.task_id)
                    outcomes[task.task_id] = Outcome(
                        task_id=task.task_id,
                        status="cancelled",
                        session_id=session.id,
                        problems=("父会话已取消，子任务被中断",),
                    )
                for task in graph.tasks:
                    if task.task_id in started:
                        continue
                    started.add(task.task_id)
                    failed.add(task.task_id)
                    outcomes[task.task_id] = Outcome(
                        task_id=task.task_id,
                        status="cancelled",
                        problems=("父会话已取消，排队任务没有再启动",),
                    )
                break
            for task_id in blocked(graph, done, failed):
                if task_id in started:
                    continue
                outcomes[task_id] = Outcome(
                    task_id=task_id,
                    status="blocked",
                    problems=("上游失败或中断，这个任务没有再派发",),
                )
                failed.add(task_id)
                started.add(task_id)

            while len(live) < self.max_parallel:
                candidates = ready(graph, done, failed=failed, running=started)
                if not candidates:
                    break
                task = candidates[0]
                reservation_id = task_run_reservation_id(parent, task.task_id, run_token)
                reserved = budget.limit("task_runs") is not None
                if reserved:
                    try:
                        budget.reserve(
                            "task_runs",
                            1,
                            reservation_id,
                            reason=f"调度任务 {task.task_id}（{task.role}）",
                            metadata={"task_id": task.task_id, "role": task.role},
                        )
                    except BudgetExceeded as error:
                        started.add(task.task_id)
                        failed.add(task.task_id)
                        outcomes[task.task_id] = Outcome(
                            task_id=task.task_id,
                            status="failed",
                            problems=(
                                f"{error}\n剩余工作：任务 {task.task_id} 没有派发；"
                                "可以减少任务数量或向用户说明缺口，不能自行扩大额度。",
                            ),
                        )
                        continue
                    task_reservations[task.task_id] = reservation_id
                try:
                    result = self.dispatcher.dispatch(
                        parent,
                        _feed(task, reports),
                        reuse_completed=reuse_completed,
                    )
                except DispatcherBlocked as error:
                    self._release_task_reservation(
                        budget,
                        task_reservations,
                        task.task_id,
                        "release",
                        str(error),
                    )
                    started.add(task.task_id)
                    failed.add(task.task_id)
                    outcomes[task.task_id] = Outcome(
                        task_id=task.task_id,
                        status="blocked",
                        problems=(str(error),),
                        codes=tuple(dict.fromkeys(item.code for item in error.issues)),
                    )
                    continue
                except DispatcherError as error:
                    self._release_task_reservation(
                        budget,
                        task_reservations,
                        task.task_id,
                        "release",
                        str(error),
                    )
                    started.add(task.task_id)
                    failed.add(task.task_id)
                    outcomes[task.task_id] = Outcome(
                        task_id=task.task_id, status="failed", problems=(str(error),)
                    )
                    continue
                started.add(task.task_id)
                session = result.session
                if not result.created:
                    # 复用已有子会话没有发生新的派发，预占当场归还。
                    self._release_task_reservation(
                        budget,
                        task_reservations,
                        task.task_id,
                        "release",
                        "复用已有子会话，没有新派发",
                    )
                # 记下这一场真正派出的会话。同一任务号再次派发会开新的子会话，
                # 收报告时按任务号找会把上一轮的旧会话一起收进来。
                if on_dispatch is not None:
                    on_dispatch(task, session)
                if result.created or session.status == "running":
                    live[session.id] = (task, session)
                    seconds = budgets.get(task.role)
                    if seconds:
                        task_deadline[task.task_id] = time.monotonic() + seconds
                else:
                    # 之前派过的还停在待发：直接收它现在的报告，不再等。
                    self._settle(
                        task, session, outcomes, reports, done, failed, on_report, bindings, ledger,
                        budget, task_reservations,
                    )

            if not live:
                break
            if deadline is not None and time.monotonic() > deadline:
                for session_id, (task, session) in list(live.items()):
                    live.pop(session_id, None)
                    # 不再等它，就把它停掉：留着它在后台继续烧，父会话以为
                    # 这一轮已经结束，产物却还在往同一份登记表里写。
                    host.cancel(session.id)
                    self._release_task_reservation(
                        budget,
                        task_reservations,
                        task.task_id,
                        "release",
                        "调度超时，归还子任务预占",
                    )
                    failed.add(task.task_id)
                    outcomes[task.task_id] = Outcome(
                        task_id=task.task_id,
                        status="failed",
                        session_id=session.id,
                        problems=("调度超时，这一轮不再等它",),
                    )
                break

            try:
                finished = await host.wait(list(live), self.poll)
            except asyncio.CancelledError:
                for session_id, (task, session) in list(live.items()):
                    live.pop(session_id, None)
                    cancel = getattr(host, "cancel", None)
                    if callable(cancel):
                        cancel(session.id)
                    self._release_task_reservation(
                        budget,
                        task_reservations,
                        task.task_id,
                        "release",
                        "调度被取消，归还子任务预占",
                    )
                raise
            # 任务可能在 wait 之前就结束了，或者被删除时移出了任务表：这两种
            # 都不会出现在返回值里。只按返回值结算的话，live 永不减少，这一轮
            # 就再也走不出去。按会话自己的状态补一次，仍在跑的不受影响。
            for session_id, (_task, session) in list(live.items()):
                if session_id in finished:
                    continue
                if str(getattr(session, "status", "")) != "running":
                    finished.append(session_id)
            for session_id in finished:
                entry = live.pop(session_id, None)
                if entry is None:
                    continue
                task, session = entry
                self._settle(
                    task, session, outcomes, reports, done, failed, on_report, bindings, ledger,
                    budget, task_reservations,
                )

            # 角色自己的时限：到点中断，记失败。与整场超时分开：整场超时是
            # 「这一轮不再等」，角色超时是「这一段卡住了，别的分支照跑」。
            now = time.monotonic()
            for session_id, (task, session) in list(live.items()):
                when = task_deadline.get(task.task_id)
                if when is None or now <= when:
                    continue
                live.pop(session_id, None)
                host.cancel(session.id)
                self._release_task_reservation(
                    budget,
                    task_reservations,
                    task.task_id,
                    "release",
                    "角色超时，归还子任务预占",
                )
                failed.add(task.task_id)
                seconds = budgets.get(task.role, 0)
                span = f"{seconds:g} 秒" if seconds < 60 else f"{seconds / 60:g} 分钟"
                outcomes[task.task_id] = Outcome(
                    task_id=task.task_id,
                    status="failed",
                    session_id=session.id,
                    problems=(
                        f"{task.role} 超过时限（{span}），已中断；"
                        "产物可能只写了一半，重派前先看它的运行目录",
                    ),
                )

        return Schedule(outcomes=dict(outcomes), reports=dict(reports))

    def _settle(
        self,
        task: AgentTask,
        session: Any,
        outcomes: dict[str, Outcome],
        reports: dict[str, Built],
        done: set[str],
        failed: set[str],
        on_report: Callable[[AgentTask, Built], None] | None,
        bindings: Any = None,
        ledger: Any = None,
        budget: FamilyBudget | None = None,
        task_reservations: dict[str, str] | None = None,
    ) -> None:
        """一个子会话跑完了：收报告、定状态。"""
        task_id = task.task_id
        problems: list[str] = []
        codes: list[str] = []
        try:
            built = self.dispatcher.collect(session, ledger=ledger)
        except DispatcherError as error:
            built = None
            problems.append(str(error))
        if built is not None:
            reports[task_id] = built
            problems.extend(built.problems)
            # 两个交付状态随会话写盘：重启恢复与界面右栏读同一份。
            session.execution_status = built.report.execution_status
            session.task_status = built.report.task_status
            if (
                built.report.task_status in ("blocked", "partial")
                and not str(getattr(session, "status_note", "") or "").strip()
            ):
                note = built.report.blocked_reason or "部分完成"
                session.status_note = note
                bus = getattr(self.dispatcher.host, "bus", None)
                if bus is not None:
                    bus.publish(
                        "agent.status",
                        {
                            "session_id": session.id,
                            "status": session.status,
                            "note": note,
                        },
                    )
            session.touch()
            if on_report is not None:
                on_report(task, built)

        advisories: list[str] = []
        blocking_messages: list[str] = []
        if task.acceptance_criteria:
            host = self.dispatcher.host
            ledger_for = getattr(host, "ledger_for", None)
            if ledger is None:
                ledger = ledger_for(session) if callable(ledger_for) else None
            checked = acceptance.check(
                task,
                report=built.report if built is not None else None,
                ledger=ledger,
                workspace=getattr(host, "workspace_root", None),
                session=session,
                bindings=bindings,
            )
            # 模板补的验收条件属于合同，不满足要拦住这一段；任务书里父 agent
            # 另写的条件仍只作建议——子 agent 没看见的要求不该改它的状态。
            blocking = checked.blocking
            blocking_messages = list(checked.blocking_problems())
            problems.extend(blocking_messages)
            codes.extend(item.code for item in blocking)
            advisories.extend(checked.advisory_problems())

        session_status = str(session.status or "")
        report_ok = built is not None and bool(getattr(built, "acceptable", False))
        if session_status == "cancelled":
            outcome = "cancelled"
        elif built is not None:
            # 子任务自己的结构化状态优先；报告判据不过只降不升。
            outcome = str(built.report.task_status or "blocked")
            if problems and outcome == "completed":
                outcome = "partial"
        elif session_status in ("failed", "cancelled"):
            outcome = session_status
        else:
            outcome = "blocked"
        if session_status == "failed" and report_ok and outcome == "completed":
            # 报告已经过验收，失败只发生在收尾请求上。整段工作可以复用，
            # 不该按「没做完」算，否则下一轮会把同样的活重派一次。
            advisories.append("会话收尾请求失败，报告已经交付")

        if built is not None and outcome != str(built.report.task_status):
            # 交付核验或取消已经把结论降级：报告与会话持久状态必须同一份，
            # 不能让父会话或重启后的界面仍看到虚假 completed。
            built.report.task_status = outcome
            session.task_status = outcome
            if blocking_messages:
                limitations = list(built.report.limitations)
                unresolved = list(built.report.unresolved_questions)
                for item in blocking_messages:
                    if item not in limitations:
                        limitations.append(item)
                    if item not in unresolved:
                        unresolved.append(item)
                built.report.limitations = tuple(limitations)
                built.report.unresolved_questions = tuple(unresolved)
            if (
                not str(getattr(session, "status_note", "") or "").strip()
                and blocking_messages
            ):
                session.status_note = blocking_messages[0]
            session.touch()

        outcomes[task_id] = Outcome(
            task_id=task_id,
            status=outcome,
            session_id=session.id,
            problems=tuple(problems),
            advisories=tuple(advisories),
            codes=tuple(dict.fromkeys(codes)),
        )
        if budget is not None and task_reservations is not None:
            reservation_id = task_reservations.pop(task_id, None)
            if reservation_id:
                committed = outcome in ("completed", "partial", "blocked", "failed")
                budget.settle(
                    reservation_id,
                    "commit" if committed else "release",
                    reason=f"任务 {task_id} 结束于 {outcome}",
                )
        if outcome == "completed":
            done.add(task_id)
        else:
            failed.add(task_id)
