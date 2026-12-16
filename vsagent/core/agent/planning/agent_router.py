"""Agent Router：把任务规格切成角色与依赖。

输入是 `TaskSpec`，它的每个子目标上带着 `agent`（编译器写的角色名）。
**不做文字匹配**：模板生成子目标时就知道它归谁，让它顺手记下来，比事后拿中文
去猜可靠。

三条规则值得单独说：

- **角色定工具。** 路由只回答「这一步归谁」，不决定装哪些工具：
  每个角色的清单在会话建立时由 `agents.toml` 定稿，运行当中不变。
- **前置分两类。** `analysis` 读已有结果，没有硬前置；`prepare` 按子目标的
  `scope` 取输入（`receptor` 要口袋、`ligands` 要配体集、`both` 两者都要），
  缺了就把上游补成计划里的节点。需要 `ligand_set` 的角色，如果计划里没有任何
  生产者，再按 `INPUT_PRODUCERS` 把 `research` 补进来。
- **依赖必须无环。** 环意味着调度器永远启动不了任何节点，这里当场拒绝。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from vsagent.core.agent.planning.notes import Note
from vsagent.core.agent.roles import agents, catalog
from vsagent.core.agent.roles.contracts import AgentPlan, TaskSpec
from vsagent.core.agent.roles.templates import APPROVAL_ORDER, TEMPLATES, template_for

PREREQUISITES: dict[str, tuple[str, ...]] = {
    "research": (),
    # `pocket` 自己就会取结构，结构发现与口袋画像在同一个会话里先后做。
    "pocket": (),
    "prepare": ("pocket",),
    "docking": ("prepare",),
    "affinity": ("prepare",),
    # `analysis` 读已有结果；至少有一份上游产物由验证器的完整性检查负责。
    "analysis": (),
    # 机制没有固定前置：只做假设或构效关系时不需要口袋与对接。它需要什么由
    # 子目标的 `inputs` 决定，再由 `INPUT_PRODUCERS` 补生产角色。
    "mechanism": (),
    "visualization": (),
}
"""角色之间的前置关系。

**只写真正缺产物的情况**：下游角色没有能产出上游产物的工具，才算前置。
`pocket` 不依赖 `research`——它的名单里就有取结构的工具。机制的前置不写在这里：
`pose` 需要的是对接产物，做构效关系时则不需要，所以由子目标声明的输入决定，
见 `INPUT_PRODUCERS` 与 `missing_prerequisites`。配体集的来源同样不写在这里：
`ligand_set` 由 `research` 或用户提供；`prepare` 消费它，产出
`prepared_ligand_set`。一个输入有多个生产者时，路由只选一个，不把数据来源
写成相互依赖。
"""

SINK_ROLES: tuple[str, ...] = ("visualization",)
"""必须排在同计划其他角色之后的展示角色。"""

AUTO_PREREQUISITES: dict[str, tuple[str, ...]] = {
    # Prepare 的输入由子目标范围决定，走 `ROLE_REQUIRED_INPUTS` 与
    # `INPUT_PRODUCERS`；这里只写角色之间有产物依赖、输入键表达不了的部分。
    "docking": ("prepare",),
    "affinity": ("prepare",),
}
"""硬前置角色：下游确实缺它产出的输入时，补成计划里的节点，不留成告警。"""


def _capability(role: str) -> dict[str, tuple[str, ...]]:
    """路由读配置里的能力声明，目录表只在配置缺字段时兜底。"""
    return agents.capability(role)


def _prerequisites_for(
    role: str,
    required_inputs: Iterable[str] | None = None,
    supplied_inputs: Iterable[str] = (),
) -> tuple[str, ...]:
    """角色的硬前置，只保留这次真正缺的那几个。

    前置之所以是前置，是因为它产出下游要的输入键；输入已经由用户给出，或者这次
    任务根本不要那些键时，硬前置就没有补的理由。只做亲和力训练的任务不需要准备
    配体，就是这个判断的结果。
    """
    needs = _capability(role).get("prerequisites") or PREREQUISITES.get(role, ())
    if required_inputs is None:
        return needs
    supplied = {str(key) for key in supplied_inputs}
    missing = {str(key) for key in required_inputs if str(key) not in supplied}
    return tuple(
        item
        for item in needs
        if any(item in catalog.INPUT_PRODUCERS.get(key, ()) for key in missing)
    )


class RouterError(RuntimeError):
    """计划自身不成立（环、角色不认识等）。"""


def _provided_roles(inputs: Any) -> set[str]:
    """用户已经给出的输入足以让哪些角色整段不必再跑。"""
    given = {str(key) for key in (inputs or {})}
    out: set[str] = set()
    for role, keys in catalog.ROLE_PROVIDED_INPUTS.items():
        if keys and all(key in given for key in keys):
            out.add(role)
    return out


def _produces(
    role: str,
    key: str,
    produced_inputs: Mapping[str, tuple[str, ...]] | None,
) -> bool:
    """这个角色在当前任务里能否产出这个键。"""
    if produced_inputs is None:
        return role in catalog.INPUT_PRODUCERS.get(key, ())
    return key in produced_inputs.get(role, ())


def _producer_candidates(
    role: str,
    key: str,
    produced_inputs: Mapping[str, tuple[str, ...]] | None,
) -> list[str]:
    """能产出这个键、且不是消费角色自己的角色，保持目录顺序。"""
    names = list(catalog.INPUT_PRODUCERS.get(key, ()))
    if produced_inputs is not None:
        names.extend(
            item
            for item in produced_inputs
            if key in produced_inputs.get(item, ()) and item not in names
        )
    return [
        item for item in names if item != role and _produces(item, key, produced_inputs)
    ]


def _reaches(out: Mapping[str, Iterable[str]], start: str, target: str) -> bool:
    """沿着已有边从 start 能否走到 target。"""
    seen: set[str] = set()
    todo = [start]
    while todo:
        node = todo.pop()
        if node == target:
            return True
        if node in seen:
            continue
        seen.add(node)
        todo.extend(out.get(node, ()))
    return False


def missing_prerequisites(
    plan: AgentPlan,
    roles: Iterable[str] | None = None,
    *,
    task: TaskSpec | None = None,
    bindings: Any = None,
) -> list[str]:
    """这些角色缺哪些前置角色。

    `roles` 给定时只看这些角色：只派上游角色（例如只做配体盘点）时，计划里另一个
    分支缺前置不该拦这一次。`task` 给定时按它的 Prepare 范围与子目标输入判断：
    子目标写了 `docking_result`，计划里没有对接角色就算缺；只做构效关系时写了
    `ligand_set`，则只要调研或准备其中一个在计划里就算齐。
    **这是「限制执行」的判据**——`dispatch_campaign` 在这里判，不靠
    `unresolved_inputs` 那句告警。
    """
    chosen = {str(role) for role in roles} if roles is not None else set(plan.selected_agents)
    available = set(plan.selected_agents) | set(plan.provided_agents)
    out: list[str] = []
    for role in plan.selected_agents:
        if role not in chosen:
            continue
        keys = task.required_inputs_for(role) if task is not None else ()
        if bindings is not None:
            given = set(bindings.supplied_keys())
        else:
            given = set(task.available_inputs) if task is not None else set()
        produced = (
            {item: task.produced_inputs_for(item) for item in catalog.AGENTS}
            if task is not None
            else None
        )
        needed = (
            list(_prerequisites_for(role, keys, given))
            if task is not None
            else list(_capability(role).get("prerequisites") or PREREQUISITES.get(role, ()))
        )
        lack = [item for item in needed if item not in available]
        missing_inputs: list[str] = []
        for key in keys:
            if key in given or _produces(role, key, produced):
                continue
            producers = _producer_candidates(role, key, produced)
            if producers and not any(item in available for item in producers):
                missing_inputs.append(key)
        if lack:
            out.append(f"{role} 需要 {'、'.join(lack)} 的产物")
        if missing_inputs:
            out.append(f"{role} 还缺输入：{'、'.join(missing_inputs)}")
    return out


def validate_prerequisites() -> list[str]:
    """核对角色前置表与模板。返回问题清单，空列表表示通过。"""
    problems: list[str] = list(catalog.validate())
    known = set(catalog.AGENTS)

    for role in known - set(PREREQUISITES):
        if not _capability(role).get("prerequisites"):
            problems.append(f"{role} 没有前置条目：空也要写一行")
    for role in sorted(set(PREREQUISITES) - known):
        problems.append(f"前置表里有不存在的角色：{role}")
    for role, needs in PREREQUISITES.items():
        for needed in needs:
            if needed not in known:
                problems.append(f"{role} 的前置不存在：{needed}")
            elif needed == role:
                problems.append(f"{role} 依赖自己")
    for role, needs in AUTO_PREREQUISITES.items():
        if role not in known:
            problems.append(f"自动补前置里有不存在的角色：{role}")
        extra = set(needs) - set(PREREQUISITES.get(role, ()))
        if extra:
            problems.append(
                f"{role} 自动补的前置不在前置表里：{'、'.join(sorted(extra))}"
            )
    for role in known:
        if role not in TEMPLATES:
            problems.append(f"{role} 没有编译模板")
            continue
        if not template_for(role).required_outputs:
            problems.append(f"{role} 的模板没有交付物")
    for role in catalog.ROLE_PROVIDED_INPUTS:
        if role not in known:
            problems.append(f"自带输入表里有不存在的角色：{role}")

    problems.extend(_prerequisite_cycles(known))
    return problems


def _prerequisite_cycles(known: set[str]) -> list[str]:
    """Kahn 拓扑：剩下的节点就是环里的。"""
    waiting = {
        name: {item for item in PREREQUISITES.get(name, ()) if item in known}
        for name in known
    }
    seen = 0
    while True:
        layer = [name for name, items in waiting.items() if not items]
        if not layer:
            break
        for name in layer:
            waiting.pop(name, None)
            seen += 1
        for items in waiting.values():
            items.difference_update(layer)
    if seen == len(known):
        return []
    return [f"前置成环：{'、'.join(sorted(waiting))}"]


@dataclass(frozen=True)
class Routing:
    """路由结果：计划本身，加上过程里的提示。"""

    plan: AgentPlan
    warnings: tuple[Note, ...] = ()


class AgentRouter:
    """无状态；同一份任务规格两次路由结果一致。"""

    def route(
        self,
        task: TaskSpec,
        provided: Mapping[str, str] | None = None,
        *,
        active_roles: Iterable[str] | None = None,
        satisfied_roles: Iterable[str] = (),
        bindings: Any = None,
    ) -> Routing:
        """路由一份任务规格。

        `provided` 是登记表里已经齐了的输入（例如当前受体上已有的口袋、准备好的
        受体与配体集）。它按与任务规格里 `available_inputs` 相同的方式参与判断：
        这些输入对应的角色不必再补，缺输入与未决输入的检查也把它们算作已有。
        用户自带的输入优先，同一个键不覆盖。

        `active_roles` 是这一轮真正要跑的角色，按 `TaskSpec.roles` 的顺序收窄；
        不传时整份任务规格都参与路由。`satisfied_roles` 是已经完成、产物可复用
        的角色：它们不派发，但算作已有上游，前置检查与输入生产都按已给出处理。
        """
        warnings: list[Note] = []
        if bindings is None:
            inputs = {**dict(provided or {}), **dict(task.available_inputs)}
            supplied = {str(key) for key in inputs}
        else:
            inputs = {
                key: [item.handle for item in values]
                for key, values in bindings.bound.items()
            }
            supplied = set(bindings.supplied_keys())
            warnings.extend(
                Note(
                    "input_unbound",
                    "available_inputs",
                    f"未绑定的输入：{item.key}（{item.reason}）",
                )
                for item in bindings.unbound
            )
        agents, unknown = self._agents(task, active_roles)
        if unknown:
            warnings.append(
                Note(
                    "unknown_agent",
                    "subgoals",
                    f"这些子目标的角色不认识，已跳过：{'、'.join(unknown)}",
                )
            )
        if not agents:
            warnings.append(
                Note("no_agents", "subgoals", "任务里没有可路由的角色，计划为空")
            )

        given = _provided_roles(inputs)
        ready = set(given) | {str(item) for item in satisfied_roles}
        required = {
            role: task.required_inputs_for(role) for role in catalog.AGENTS
        }
        produced = {
            role: task.produced_inputs_for(role) for role in catalog.AGENTS
        }
        agents, auto, skipped = self._close(
            agents, ready, supplied, required, produced
        )
        if auto:
            warnings.append(
                Note(
                    "prerequisite_added",
                    "selected_agents",
                    f"补上了缺的前置角色：{'、'.join(auto)}（不补这一步，下游没有输入）",
                )
            )
        warnings.extend(
            Note("provided_input_skipped", "available_inputs", item)
            for item in skipped
        )

        plan, unresolved = self._build(
            task.task_id,
            task.revision,
            agents,
            ready,
            supplied,
            required,
            produced,
        )
        warnings.extend(
            Note("missing_prerequisite", "dependencies", item)
            for item in unresolved
        )
        return Routing(plan=plan, warnings=tuple(warnings))

    def _build(
        self,
        task_id: str,
        revision: int,
        agents: list[str],
        provided: Iterable[str],
        available_inputs: set[str],
        required_inputs: Mapping[str, tuple[str, ...]],
        produced_inputs: Mapping[str, tuple[str, ...]],
    ) -> tuple[AgentPlan, list[str]]:
        dependencies, unresolved = self._dependencies(
            agents, provided, available_inputs, required_inputs, produced_inputs
        )
        groups = self._parallel(agents, dependencies)
        rationale = tuple(
            f"{agent}：{'、'.join(catalog.DUTIES.get(agent, ()))}" for agent in agents
        )
        plan = AgentPlan(
            task_id=task_id,
            revision=revision,
            selected_agents=tuple(agents),
            provided_agents=tuple(role for role in provided if role not in agents),
            dependencies=dependencies,
            parallel_groups=groups,
            unresolved_inputs=tuple(unresolved),
            approval_points=tuple(self._approvals(agents)),
            rationale=rationale,
        )
        return plan, unresolved

    @staticmethod
    def _agents(
        task: TaskSpec,
        active_roles: Iterable[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        picked: list[str] = []
        unknown: list[str] = []
        full = list(task.roles) or [
            str(row.get("agent") or "").strip() for row in task.subgoals
        ]
        if active_roles is None:
            raw = full
        else:
            # 活动角色只能从完整范围里收窄：计划外的名字不在这里生效，避免
            # 路由绕过任务规格加角色。
            wanted = {str(item).strip() for item in active_roles if str(item).strip()}
            raw = [name for name in full if name in wanted]
        for name in raw:
            if not name:
                continue
            if name not in catalog.AGENTS:
                if name not in unknown:
                    unknown.append(name)
                continue
            if name not in picked:
                picked.append(name)
        return picked, unknown

    @staticmethod
    def _close(
        roles: list[str],
        provided_roles: Iterable[str] = (),
        available_inputs: Iterable[str] = (),
        required_inputs: Mapping[str, tuple[str, ...]] | None = None,
        produced_inputs: Mapping[str, tuple[str, ...]] | None = None,
    ) -> tuple[list[str], list[str], list[str]]:
        """补齐前置角色：硬前置按 `AUTO_PREREQUISITES`，输入按 `INPUT_PRODUCERS`。"""
        out: list[str] = []
        added: list[str] = []
        skipped: list[str] = []
        ready = {str(item) for item in provided_roles}
        inputs = {str(item) for item in available_inputs}
        downstream: dict[str, set[str]] = {}

        def link(upstream: str, role: str) -> None:
            downstream.setdefault(upstream, set()).add(role)

        def visit(role: str, visiting: frozenset[str] = frozenset()) -> None:
            if role in out or role in visiting:
                return
            visiting = visiting | {role}
            keys = (
                required_inputs.get(role, ())
                if required_inputs is not None
                else catalog.ROLE_REQUIRED_INPUTS.get(role, ())
            )
            missing = [key for key in keys if key not in inputs]
            for needed in AUTO_PREREQUISITES.get(role, ()):
                if needed in ready:
                    note = f"{needed} 的产物已给出，不再补 {needed}"
                    if note not in skipped:
                        skipped.append(note)
                    continue
                # 硬前置也是输入的生产者；这次不要它产的那个键，就不补。
                if not any(
                    needed in catalog.INPUT_PRODUCERS.get(key, ())
                    for key in missing
                ):
                    continue
                if needed in visiting:
                    continue
                fresh = needed not in roles and needed not in added
                visit(needed, visiting)
                link(needed, role)
                if fresh and needed not in added:
                    added.append(needed)
            for key in keys:
                if key in inputs:
                    if key in catalog.AGENTS and key not in roles and key not in added:
                        note = f"{key} 的产物已给出，不再补 {key}"
                        if note not in skipped:
                            skipped.append(note)
                    continue
                # 自己也能产这个输入时，这个输入对本角色是「可自行获得」的：
                # 再补一个外部生产者，可能把数据来源写成相互依赖。
                if _produces(role, key, produced_inputs):
                    continue
                producers = _producer_candidates(role, key, produced_inputs)
                if not producers:
                    continue
                chosen = next(
                    (
                        item
                        for item in producers
                        if item in ready or item in roles or item in out
                    ),
                    None,
                )
                if chosen is not None:
                    if chosen not in visiting and not _reaches(downstream, role, chosen):
                        link(chosen, role)
                    continue
                for producer in producers:
                    if producer in visiting or _reaches(downstream, role, producer):
                        continue
                    fresh = producer not in roles and producer not in added
                    visit(producer, visiting)
                    link(producer, role)
                    if fresh and producer not in added:
                        added.append(producer)
                    break
            out.append(role)

        for role in roles:
            visit(role)
        return out, added, skipped

    @staticmethod
    def _approvals(agents: list[str]) -> list[str]:
        """这次计划里各阶段的确认点，按流水线顺序。

        计划可能补上了任务规格里没有的角色（例如自动补的 pocket），这些角色的
        确认点也要出现在计划里；所以它不能直接抄 `TaskSpec.approval_points`。
        """
        out: list[str] = []
        for agent in agents:
            for name in template_for(agent).approval_points:
                if name not in out:
                    out.append(name)
        order = {name: index for index, name in enumerate(APPROVAL_ORDER)}
        return sorted(out, key=lambda name: order.get(name, len(order)))

    def _dependencies(
        self,
        agents: list[str],
        provided_roles: Iterable[str] = (),
        available_inputs: Iterable[str] = (),
        required_inputs: Mapping[str, tuple[str, ...]] | None = None,
        produced_inputs: Mapping[str, tuple[str, ...]] | None = None,
    ) -> tuple[list[dict[str, str]], list[str]]:
        edges: list[dict[str, str]] = []
        reasons: dict[tuple[str, str], str] = {}
        unresolved: list[str] = []
        given = {str(item) for item in provided_roles}
        inputs = {str(item) for item in available_inputs}
        selected = set(agents)
        downstream: dict[str, set[str]] = {agent: set() for agent in agents}

        def add_edge(upstream: str, role: str, reason: str) -> bool:
            if upstream == role or upstream not in selected or role not in selected:
                return False
            edge = {"from": upstream, "to": role}
            if edge in edges:
                return True
            if _reaches(downstream, role, upstream):
                return False
            edges.append(edge)
            downstream.setdefault(upstream, set()).add(role)
            reasons[(upstream, role)] = reason
            return True

        for role in agents:
            keys = (
                required_inputs.get(role, ())
                if required_inputs is not None
                else catalog.ROLE_REQUIRED_INPUTS.get(role, ())
            )
            needed_roles = _prerequisites_for(role, keys, inputs)
            lacking = [
                needed
                for needed in needed_roles
                if needed != role and needed not in selected and needed not in given
            ]
            for needed in lacking:
                unresolved.append(f"{role} 需要 {needed} 的产物，但计划里没有这一步")
            missing_inputs: list[str] = []
            for key in keys:
                if key in inputs:
                    continue
                # 自己能产这个输入时，这个输入对本角色是「可自行获得」的；
                # 这样调研声明 ligand_set 时，不会反过来等准备角色。
                if _produces(role, key, produced_inputs):
                    continue
                candidates = _producer_candidates(role, key, produced_inputs)
                planned = [item for item in candidates if item in selected]
                if planned:
                    if not any(
                        add_edge(item, role, f"上游产出 {key}") for item in planned
                    ):
                        unresolved.append(
                            f"{role} 需要 {key}，来源 {'、'.join(planned)} 都会让依赖成环"
                        )
                    continue
                if any(item in given for item in candidates):
                    continue
                missing_inputs.append(key)
            if missing_inputs and not lacking:
                unresolved.append(f"{role} 还缺输入：{'、'.join(missing_inputs)}")
            for needed in needed_roles:
                if needed == role or needed in lacking:
                    continue
                add_edge(needed, role, "角色前置")
        for role in agents:
            if role not in SINK_ROLES:
                continue
            for other in agents:
                if other == role:
                    continue
                add_edge(other, role, "展示汇点")
        self._check_cycle(agents, edges, reasons)
        return edges, unresolved

    @staticmethod
    def _check_cycle(
        agents: list[str],
        edges: list[dict[str, str]],
        reasons: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        indegree = {agent: 0 for agent in agents}
        out: dict[str, list[str]] = {agent: [] for agent in agents}
        for edge in edges:
            out[edge["from"]].append(edge["to"])
            indegree[edge["to"]] += 1
        ready = [agent for agent in agents if indegree[agent] == 0]
        seen = 0
        while ready:
            agent = ready.pop(0)
            seen += 1
            for target in out[agent]:
                indegree[target] -= 1
                if indegree[target] == 0:
                    ready.append(target)
        if seen == len(agents):
            return
        stuck = [agent for agent in agents if indegree[agent] > 0]
        path = AgentRouter._cycle_path(out, stuck)
        shown = " → ".join(path) if path else "、".join(stuck)
        detail = ""
        if reasons and path:
            notes = [
                f"{left} → {right}：{reasons.get((left, right), '依赖')}"
                for left, right in zip(path, path[1:])
            ]
            detail = "；" + "；".join(notes)
        raise RouterError(f"依赖成环：{shown}{detail}")

    @staticmethod
    def _cycle_path(out: Mapping[str, Iterable[str]], nodes: Iterable[str]) -> list[str]:
        """从卡住的角色里找出一条闭合路径，供报错直接指向环。"""
        allowed = set(nodes)
        path: list[str] = []
        on_path: dict[str, int] = {}

        def walk(node: str) -> list[str] | None:
            on_path[node] = len(path)
            path.append(node)
            for target in out.get(node, ()):
                if target not in allowed:
                    continue
                if target in on_path:
                    return path[on_path[target]:] + [target]
                found = walk(target)
                if found:
                    return found
            path.pop()
            on_path.pop(node, None)
            return None

        for node in nodes:
            if node in on_path:
                continue
            found = walk(node)
            if found:
                return found
        return []

    @staticmethod
    def _parallel(agents: list[str], edges: list[dict[str, str]]) -> list[list[str]]:
        """按依赖层级分组：同层且互不依赖的角色可以并行。"""
        if not agents:
            return []
        deps: dict[str, set[str]] = {agent: set() for agent in agents}
        for edge in edges:
            deps[edge["to"]].add(edge["from"])
        levels: dict[str, int] = {}

        def level(agent: str, trail: tuple[str, ...] = ()) -> int:
            if agent in levels:
                return levels[agent]
            if agent in trail:
                raise RouterError(f"依赖成环：{' → '.join(trail + (agent,))}")
            upstream = deps[agent]
            value = 0 if not upstream else 1 + max(level(item, trail + (agent,)) for item in upstream)
            levels[agent] = value
            return value

        buckets: dict[int, list[str]] = {}
        for agent in agents:
            buckets.setdefault(level(agent), []).append(agent)
        return [names for _, names in sorted(buckets.items()) if len(names) >= 2]
