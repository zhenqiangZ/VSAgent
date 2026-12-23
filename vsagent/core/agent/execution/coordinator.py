"""协调器：把当次获准的任务交给调度器，跑完再收成一份战役结果。

这里不再接受整份计划或任务规格。调用方给出的是这一场真正要派的任务列表，
调度器负责执行编号、依赖、预算与取消；本模块只补角色时限并收拢结果。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from vsagent.core.agent.execution.scheduler import AgentScheduler, Schedule
from vsagent.core.agent.planning.notes import Note
from vsagent.core.agent.roles.contracts import AgentTask
from vsagent.core.agent.roles.profiles import profile, role_label

__all__ = ["Campaign", "Coordinator"]


@dataclass(frozen=True)
class Campaign:
    """一次执行的完整结果。`schedule` 为 None 表示一个任务都没派。"""

    tasks: tuple[AgentTask, ...]
    schedule: Schedule | None = None
    warnings: tuple[Note, ...] = ()
    pending: tuple[str, ...] = ()

    @property
    def campaign_id(self) -> str:
        """这一场的战役号；任务来自同一次调用时共用一个。"""
        for task in self.tasks:
            if task.campaign_id:
                return task.campaign_id
        return ""

    def dispatched(self) -> int:
        return 0 if self.schedule is None else len(self.schedule.outcomes)

    def done(self) -> list[str]:
        return [] if self.schedule is None else self.schedule.done()

    def partial(self) -> list[str]:
        """跑完但没通过验收的任务。它们不并入完成，归入待修复。"""
        return [] if self.schedule is None else self.schedule.partial()

    def unfinished(self) -> list[str]:
        return [] if self.schedule is None else self.schedule.unfinished()

    def progress(self) -> tuple[list[str], list[str], list[str]]:
        """（已完成, 没来得及跑, 卡住）。写成能直接进任务状态的短句。"""
        if self.schedule is None:
            return [], [], []
        roles = {task.task_id: task.role for task in self.tasks}
        done: list[str] = []
        todo: list[str] = []
        blocked: list[str] = []
        for task_id, outcome in self.schedule.outcomes.items():
            line = f"{role_label(roles.get(task_id, task_id))}：{STATUS_WORDS.get(outcome.status, outcome.status)}"
            if outcome.status == "completed":
                done.append(line)
            else:
                blocked.append(line)
        for task in self.tasks:
            if task.task_id not in self.schedule.outcomes:
                todo.append(f"{role_label(task.role)}：没来得及跑")
        return done, todo, blocked


STATUS_WORDS: dict[str, str] = {
    "completed": "完成",
    "partial": "部分完成",
    "failed": "失败",
    "cancelled": "中断",
    "blocked": "受阻",
}


class Coordinator:
    """一组任务跑成一次战役。"""

    def __init__(self, scheduler: AgentScheduler) -> None:
        self.scheduler = scheduler

    async def run(
        self,
        parent: Any,
        tasks: Iterable[AgentTask],
        *,
        timeout: float | None = None,
        role_timeouts: Mapping[str, float] | None = None,
        on_dispatch: Callable[[AgentTask, Any], None] | None = None,
        bindings: Any = None,
        reuse_completed: bool = False,
        ledger: Any = None,
    ) -> Campaign:
        """调度并收拢。任务集合不成立时由调度器抛错，这里不吞。"""
        items = tuple(tasks)
        if not items:
            return Campaign(tasks=())
        budgets = dict(role_timeouts or {})
        if not budgets:
            # 按角色说明书给安全网：卡住的子会话到点中断，父会话能接着决定重派。
            for item in items:
                minutes = profile(item.role).timeout_minutes
                if minutes:
                    budgets[item.role] = float(minutes) * 60
        schedule = await self.scheduler.run(
            parent,
            list(items),
            timeout=timeout,
            role_timeouts=budgets,
            on_dispatch=on_dispatch,
            bindings=bindings,
            reuse_completed=reuse_completed,
            ledger=ledger,
        )
        return Campaign(tasks=items, schedule=schedule)
