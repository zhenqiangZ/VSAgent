"""任务之间的先后关系：谁可以先跑、谁要等、谁已经不可能再跑。

这一层只做纯计算，不碰会话、不碰事件，输入是一组 `AgentTask`，输出是分层结果
与"现在能派谁"。把它单独拿出来，是因为下面三件事都容易被写进调度循环里，
写进去之后就没法单独验：

- **图本身成不成立**：重号、指向不存在的任务、自己依赖自己、有环。有环意味着
  调度器永远启动不了任何节点，必须当场拒绝，而不是等到"什么都没跑"再回头查。
- **就绪的判定**：依赖全部 `done` 才算就绪。上游 `failed` 或 `cancelled` 时，
  下游不是"还没轮到你"，而是"永远不会轮到你"，这两件事要分开，否则界面会一直
  显示等待。
- **分层**：同一层的任务互不依赖，可以并行。分层的顺序按输入顺序稳定，
  同样的任务集合两次计算得到同样的结果——否则判据没法比对。

这里的依赖边来自已派发的 `AgentTask`；调度器只判断运行期的先后与就绪。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from vsagent.core.agent.roles.contracts import AgentTask
from vsagent.core.agent.roles.delegation_scope import DelegationScope, scope_of


@dataclass(frozen=True)
class Graph:
    """一份任务集合的图。`problems` 非空时不要拿它去调度。"""

    tasks: tuple[AgentTask, ...]
    levels: tuple[tuple[str, ...], ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems

    def by_id(self, task_id: str) -> AgentTask | None:
        for task in self.tasks:
            if task.task_id == task_id:
                return task
        return None

    def dependents(self, task_id: str) -> list[str]:
        """直接依赖这个任务的那些任务号。"""
        return [
            task.task_id
            for task in self.tasks
            if task_id in task.dependencies
        ]


def build(tasks: list[AgentTask] | tuple[AgentTask, ...]) -> Graph:
    """检查图并分层。有问题时 `levels` 只包含能排出来的那部分。"""
    problems: list[str] = []
    seen: dict[str, AgentTask] = {}
    for task in tasks:
        if task.task_id in seen:
            problems.append(f"任务号重复：{task.task_id}")
            continue
        seen[task.task_id] = task

    for task in seen.values():
        for dep in task.dependencies:
            if dep == task.task_id:
                problems.append(f"{task.task_id} 依赖自己")
            elif dep not in seen:
                problems.append(f"{task.task_id} 依赖不存在的任务：{dep}")

    levels = _levels(list(seen.values()), problems)
    return Graph(tasks=tuple(seen.values()), levels=levels, problems=tuple(problems))


def _levels(tasks: list[AgentTask], problems: list[str]) -> tuple[tuple[str, ...], ...]:
    """Kahn 分层。剩下的节点说明有环，把它们写进问题清单。"""
    known = {task.task_id for task in tasks}
    # 只把存在的依赖算进边，否则"依赖不存在的任务"会顺带变成"有环"，
    # 同一个毛病报两条，读的人会以为是两个问题。
    waiting = {
        task.task_id: {dep for dep in task.dependencies if dep in known and dep != task.task_id}
        for task in tasks
    }
    order = [task.task_id for task in tasks]
    levels: list[tuple[str, ...]] = []
    placed: set[str] = set()
    while waiting:
        level = [task_id for task_id in order if task_id in waiting and not waiting[task_id]]
        if not level:
            problems.append(f"依赖成环：{'、'.join(order_of for order_of in order if order_of in waiting)}")
            break
        levels.append(tuple(level))
        for task_id in level:
            waiting.pop(task_id, None)
            placed.add(task_id)
        for deps in waiting.values():
            deps.difference_update(level)
    return tuple(levels)


def ready(
    graph: Graph,
    done: set[str] | frozenset[str] = frozenset(),
    *,
    failed: set[str] | frozenset[str] = frozenset(),
    running: set[str] | frozenset[str] = frozenset(),
    optional_failed: set[str] | frozenset[str] = frozenset(),
) -> list[AgentTask]:
    """现在可以派发的任务，按输入顺序。

    三个集合之外还有一件事：依赖已经失败的任务不算就绪，也不算"还在等"，
    它由 `blocked()` 报出来。可选扩展对应的上游失败不阻塞下游。
    """
    optional = set(optional_failed)
    out: list[AgentTask] = []
    for task in graph.tasks:
        if task.task_id in done or task.task_id in failed or task.task_id in running:
            continue
        if any(dep in failed and dep not in optional for dep in task.dependencies):
            continue
        if all(
            dep in done or dep in optional
            for dep in task.dependencies
        ):
            out.append(task)
    return out


@dataclass(frozen=True)
class Gap:
    """一条实际缺少的依赖：缺哪个键、谁需要它、为什么。"""

    key: str
    role: str
    reason: str

    def render(self) -> str:
        return f"{self.key}（{self.role} 需要）：{self.reason}"


def _produced_key(entry: Any) -> str:
    """登记条目代表的正式输入键；只有明确的正式键才参与满足性判断。"""
    meta = getattr(entry, "meta", None)
    if not isinstance(meta, Mapping):
        return ""
    for name in ("input_key", "output_key", "key"):
        value = str(meta.get(name) or "").strip()
        if value:
            return value
    return ""


def _entry_usable(entry: Any) -> bool:
    status = str(getattr(entry, "status", "active") or "active")
    if status not in ("active", "provisional"):
        return False
    return str(getattr(entry, "file_state", "ok") or "ok") == "ok"


def _available_keys(
    input_refs: Mapping[str, Any],
    ledger: Any,
    *,
    satisfied: Iterable[str] = (),
    slots: Iterable[str] = (),
) -> set[str]:
    """已经可用的输入键：显式传入的槽位、上游已交付的键、以及登记表里有效的对象。"""
    keys: set[str] = set(str(item) for item in slots if str(item))
    keys |= {str(item) for item in satisfied if str(item)}
    for slot in input_refs or {}:
        keys.add(str(slot))
    table: dict[str, Any] = {}
    entries = getattr(ledger, "entries", None) if ledger is not None else None
    if callable(entries):
        try:
            rows = entries(include_archived=True, include_inactive=True)
        except TypeError:
            rows = entries()
        for entry in rows:
            handle = str(getattr(entry, "handle", "") or "")
            if handle:
                table[handle] = entry
    for value in (input_refs or {}).values():
        entry = table.get(str(value))
        if entry is None or not _entry_usable(entry):
            continue
        key = _produced_key(entry)
        if key:
            keys.add(key)
    return keys


def role_gaps(
    role: str,
    *,
    input_refs: Mapping[str, Any] | None = None,
    ledger: Any = None,
    satisfied: Iterable[str] = (),
    declared: Iterable[str] = (),
) -> tuple[Gap, ...]:
    """这个角色开工前真正还缺的依赖（不按角色关键词猜，只看输入契约）。

    - `prepare` 没有固定前置：只认调用方显式 `declared` 的输入键；
    - 其它角色按 `catalog.ROLE_REQUIRED_INPUTS` 的必需输入判断；
    - 已有可用输入（槽位、上游已交付、登记表里的正式对象）不算缺；
    - `prerequisites` 里的角色名只表示「谁通常产出这些键」，不强制派发。
    """
    from vsagent.core.agent.roles import catalog

    keys: tuple[str, ...]
    if role == "prepare":
        keys = tuple(dict.fromkeys(str(item) for item in declared if str(item).strip()))
    else:
        keys = tuple(catalog.ROLE_REQUIRED_INPUTS.get(role, ()))
    available = _available_keys(input_refs or {}, ledger, satisfied=satisfied)
    gaps: list[Gap] = []
    for key in keys:
        if key in available:
            continue
        producers = catalog.INPUT_PRODUCERS.get(key, ())
        names = [name for name in producers if name != role]
        hint = "、".join(names) if names else "、".join(producers) or "无正式提供者"
        gaps.append(Gap(key=key, role=role, reason=f"缺少可用输入（可由 {hint} 提供）"))
    return tuple(gaps)


def missing_dependencies(
    role: str,
    *,
    input_refs: Mapping[str, Any] | None = None,
    ledger: Any = None,
    satisfied: Iterable[str] = (),
    declared: Iterable[str] = (),
) -> tuple[str, ...]:
    """`role_gaps` 的键名版本，便于调用方直接放进报告/状态。"""
    return tuple(gap.key for gap in role_gaps(
        role,
        input_refs=input_refs,
        ledger=ledger,
        satisfied=satisfied,
        declared=declared,
    ))


def _as_scope(value: DelegationScope | AgentTask) -> DelegationScope:
    return value if isinstance(value, DelegationScope) else scope_of(value)


def required_conditions(value: DelegationScope | AgentTask) -> tuple[str, ...]:
    """必须满足的条件：可追溯的必交输出与必要前提。"""
    scope = _as_scope(value)
    return tuple(dict.fromkeys((*scope.required_outputs, *scope.necessary_preconditions)))


def scope_gaps(
    value: DelegationScope | AgentTask,
    *,
    delivered_outputs: Iterable[str] = (),
    satisfied_preconditions: Iterable[str] = (),
    role: str = "",
) -> tuple[Gap, ...]:
    """按委派范围判断还缺什么；推断与可选扩展不进入缺口清单。"""
    scope = _as_scope(value)
    delivered = {str(item).strip() for item in delivered_outputs if str(item).strip()}
    satisfied = {
        str(item).strip() for item in satisfied_preconditions if str(item).strip()
    }
    owner = role or str(getattr(value, "role", "") or "task")
    gaps: list[Gap] = []
    for output in scope.required_outputs:
        if output not in delivered:
            gaps.append(Gap(output, owner, "必交输出尚未交付"))
    for item in scope.necessary_preconditions:
        if item not in satisfied and item not in delivered:
            gaps.append(Gap(item, owner, "必要前提尚未满足"))
    return tuple(gaps)


def optional_notes(
    value: DelegationScope | AgentTask,
    *,
    attempted: Iterable[str] = (),
    failed: Iterable[str] = (),
) -> tuple[str, ...]:
    """可选扩展的状态提示；它们不进入阻塞或完成门槛。"""
    scope = _as_scope(value)
    known = {str(item).strip() for item in attempted if str(item).strip()}
    known |= {str(item).strip() for item in failed if str(item).strip()}
    return tuple(
        f"{item}（仅在影响主问题时考虑）"
        for item in scope.optional_extensions
        if item not in known
    )


def blocked(
    graph: Graph,
    done: set[str] | frozenset[str] = frozenset(),
    failed: set[str] | frozenset[str] = frozenset(),
    *,
    optional_failed: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """永远不会再跑的任务号：依赖链上有一个失败了。

    按层往外传：第一轮找出直接依赖失败节点的，第二轮找出依赖这些的，直到不再增加。
    不能只判直接依赖——A 失败时 B 被卡住，C 只依赖 B，C 也不会再跑。
    可选扩展对应的上游失败不进入阻塞链。
    """
    optional = set(optional_failed)
    dead = {item for item in failed if item not in optional}
    out: list[str] = []
    changed = True
    while changed:
        changed = False
        for task in graph.tasks:
            if task.task_id in done or task.task_id in dead or task.task_id in out:
                continue
            if any(dep in dead for dep in task.dependencies):
                out.append(task.task_id)
                dead.add(task.task_id)
                changed = True
    return out
