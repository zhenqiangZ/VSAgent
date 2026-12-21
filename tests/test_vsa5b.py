from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fake_model_server import (  # noqa: E402
    FakeModelServer,
    Reply,
    delta_chunk,
    text_chunks,
    tool_call_delta,
    usage_chunk,
)
from vsagent.core.agent import authorization  # noqa: E402
from vsagent.core.agent.budget import (  # noqa: E402
    PROCESS_BUDGET,
    BudgetExceeded,
    FamilyBudget,
    configure_from_task,
)
from vsagent.core.agent.compute import manager as compute_manager  # noqa: E402
from vsagent.core.agent.execution.dispatcher import AgentDispatcher  # noqa: E402
from vsagent.core.agent.execution.host import AgentHost  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.scheduler import AgentScheduler  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy  # noqa: E402
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.roles.contracts import AgentTask  # noqa: E402
from vsagent.core.agent.tools import Tool, ToolError, ToolRegistry, ToolResult, ToolSpec  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402
from vsagent.core.session_manager import SessionManager  # noqa: E402

BASE = ROOT / ".probe" / "vsa5b"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def fresh(name: str) -> Path:
    path = BASE / name
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


class BudgetTool(Tool):
    def __init__(self, name: str) -> None:
        self.spec = ToolSpec(
            name=name,
            description="预算测试工具",
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer"},
                    "mode": {"type": "string"},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": [],
            },
        )
        self.calls = 0
        self.started = asyncio.Event()

    async def run(self, arguments: dict[str, object]) -> ToolResult:
        self.calls += 1
        mode = str(arguments.get("mode") or "ok")
        if mode == "fail":
            return ToolResult(output="模拟失败", failed=True)
        if mode == "timeout":
            return ToolResult(output="超过 0.1 秒没有完成", failed=True)
        if mode == "error":
            raise ToolError("模拟工具错误")
        if mode == "boom":
            raise RuntimeError("模拟内部错误")
        if mode == "sleep":
            self.started.set()
            await asyncio.sleep(30)
            return ToolResult(output="完成")
        return ToolResult(output="完成")


def _text_reply(text: str = "完成") -> Reply:
    return Reply(chunks=[*text_chunks(text, size=2), usage_chunk(2, 2)])


def _tool_reply(call_id: str, name: str, arguments: dict[str, Any]) -> Reply:
    return Reply(
        chunks=[
            delta_chunk(
                tool_calls=[
                    tool_call_delta(
                        0,
                        call_id=call_id,
                        name=name,
                        arguments=json.dumps(arguments, ensure_ascii=False),
                    )
                ]
            ),
            usage_chunk(2, 2),
        ]
    )


def _config(server: FakeModelServer) -> ProviderConfig:
    return ProviderConfig(
        base_url=server.base_url,
        api_key="secret",
        model="fake-model",
        price_in=0.0,
        price_out=0.0,
        supports_reasoning=False,
    )


def _loop(
    server: FakeModelServer,
    work: Path,
    registry: ToolRegistry,
    *,
    spawner: Any = None,
    policy: PermissionPolicy | None = None,
) -> AgentLoop:
    config = _config(server)
    return AgentLoop(
        EventBus(),
        OpenAICompatProvider(config),
        registry,
        config,
        context_window=200_000,
        workspace_root=work,
        policy=policy or PermissionPolicy(default_ask=frozenset()),
        spawner=spawner,
    )


def _ask(session: Session, text: str) -> None:
    message = session.add_message(Message(role="user", session_id=session.id))
    message.add_part(Part(type=PartType.TEXT, text=text))


def _budget(session: Session, **limits: int) -> None:
    session.resource_budget = {"limits": dict(limits)}


async def _call_tool(
    server: FakeModelServer,
    loop: AgentLoop,
    session: Session,
    name: str,
    arguments: dict[str, Any],
    call_id: str,
) -> Message:
    server.clear()
    server.script(_tool_reply(call_id, name, arguments), _text_reply())
    _ask(session, "调用工具")
    return await loop.stream_reply(session, "")


async def _loop_budget_cases(server: FakeModelServer) -> None:
    work = fresh("loop")
    registry = ToolRegistry()
    billed = BudgetTool("search_web")
    molecule = BudgetTool("dock")
    registry.register(billed)
    registry.register(molecule)
    loop = _loop(server, work, registry)

    # 成功：计费调用与分子额度都提交为实际耗用。
    session = Session(id="ses_billed_ok", title="计费成功")
    _budget(session, billed_calls=10)
    await _call_tool(server, loop, session, "search_web", {"limit": 1}, "c1")
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["used"].get("billed_calls") == 1
        and snapshot["reserved"].get("billed_calls", 0) == 0,
        f"计费调用成功后提交实际耗用：{snapshot}",
    )
    reservation = next(iter(snapshot["reservations"].values()))
    check(reservation["status"] == "committed", f"计费预占标记为已提交：{reservation}")

    session = Session(id="ses_molecules_ok", title="分子成功")
    _budget(session, molecules=3)
    await _call_tool(server, loop, session, "dock", {"limit": 2}, "c2")
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["used"].get("molecules") == 2
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"分子额度成功后提交实际耗用：{snapshot}",
    )

    # 失败结果、工具错误、内部异常、超时与取消都要归还预留。
    session = Session(id="ses_fail", title="失败归还")
    _budget(session, molecules=3)
    await _call_tool(
        server, loop, session, "dock", {"limit": 2, "mode": "fail"}, "c3"
    )
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["used"].get("molecules", 0) == 0
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"失败结果归还分子预留：{snapshot}",
    )
    released = next(iter(snapshot["reservations"].values()))
    check(released["status"] == "released", f"失败记录标记为已释放：{released}")

    session = Session(id="ses_tool_error", title="工具错误")
    _budget(session, molecules=3)
    await _call_tool(
        server, loop, session, "dock", {"limit": 2, "mode": "error"}, "c4"
    )
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["used"].get("molecules", 0) == 0
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"工具错误归还预留：{snapshot}",
    )

    session = Session(id="ses_timeout", title="超时")
    _budget(session, molecules=3)
    await _call_tool(
        server, loop, session, "dock", {"limit": 2, "mode": "timeout"}, "c5"
    )
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["used"].get("molecules", 0) == 0
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"超时失败归还预留：{snapshot}",
    )

    session = Session(id="ses_boom", title="内部异常")
    _budget(session, molecules=3)
    server.clear()
    server.script(_tool_reply("c6", "dock", {"limit": 2, "mode": "boom"}))
    _ask(session, "调用工具")
    try:
        await loop.stream_reply(session, "")
    except RuntimeError as error:
        check("模拟内部错误" in str(error), f"内部异常原样上抛：{error}")
    else:
        raise AssertionError("内部异常应当上抛")
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["used"].get("molecules", 0) == 0
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"内部异常归还预留：{snapshot}",
    )

    # 取消：工具运行期间取消整轮，预留必须释放。
    session = Session(id="ses_cancel", title="取消")
    _budget(session, molecules=3, billed_calls=10)
    molecule.started = asyncio.Event()
    server.clear()
    server.script(_tool_reply("c7", "dock", {"limit": 3, "mode": "sleep"}))
    _ask(session, "调用工具")
    running = asyncio.create_task(loop.stream_reply(session, ""))
    await asyncio.wait_for(molecule.started.wait(), 5)
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["reserved"].get("molecules") == 3,
        f"工具执行期间额度处于预留中：{snapshot}",
    )
    running.cancel()
    try:
        await running
    except asyncio.CancelledError:
        pass
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["used"].get("molecules", 0) == 0
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"取消后归还分子预留：{snapshot}",
    )
    check(
        next(iter(snapshot["reservations"].values()))["status"] == "released",
        "取消后的预占状态为已释放",
    )

    # 早退与超额拒绝：分子预算不足时不执行工具，并写明剩余工作。
    session = Session(id="ses_over", title="超额拒绝")
    _budget(session, molecules=2)
    before_calls = molecule.calls
    message = await _call_tool(
        server, loop, session, "dock", {"limit": 3}, "c8"
    )
    tool_parts = [
        part
        for part in message.parts
        if part.type is PartType.TOOL and part.tool_name == "dock"
    ]
    check(
        tool_parts and tool_parts[0].tool_status is ToolStatus.FAILED,
        f"超过分子额度被拒绝：{tool_parts}",
    )
    check(
        "剩余工作" in (tool_parts[0].tool_output or "")
        and "预算" in (tool_parts[0].tool_output or ""),
        f"超额拒绝说明原因与剩余工作：{tool_parts[0].tool_output}",
    )
    check(molecule.calls == before_calls, "超额拒绝时工具没有执行")
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["used"].get("molecules", 0) == 0
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"超额拒绝没有留下预留：{snapshot}",
    )

    # 计费预占成功后分子预占失败：早退也要归还已占的计费预留。
    session = Session(id="ses_early", title="早退")
    _budget(session, molecules=1, billed_calls=10)
    # 计费调用与分子调用分属不同工具，用预占直接构造先后顺序：
    budget = FamilyBudget(session)
    budget.reserve("billed_calls", 1, "early-billed", reason="先占计费")
    holds = [("billed_calls", "early-billed")]
    loop._settle_budget_holds(
        budget, holds, returned=False, succeeded=False, reason="早退"
    )
    loop._settle_budget_holds(
        budget, holds, returned=False, succeeded=False, reason="重复回调"
    )
    snapshot = budget.snapshot()
    check(
        snapshot["used"].get("billed_calls", 0) == 0
        and snapshot["reserved"].get("billed_calls", 0) == 0,
        f"早退与重复结算只释放一次：{snapshot}",
    )
    check(
        snapshot["reservations"]["early-billed"]["status"] == "released",
        "重复回调没有重复扣费或重复释放",
    )

    # 幂等：已提交的预占再次结算不改动账本。
    budget = FamilyBudget(Session(id="ses_idem", resource_budget={"limits": {"molecules": 2}}))
    budget.reserve("molecules", 1, "idem")
    check(budget.settle("idem", "commit") is True, "第一次提交成功")
    check(budget.settle("idem", "commit", actual=5) is False, "重复提交返回 False")
    check(budget.settle("idem", "release") is False, "已提交后释放返回 False")
    snapshot = budget.snapshot()
    check(
        snapshot["used"].get("molecules") == 1
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"重复结算不重复扣费：{snapshot}",
    )

    # 未配置额度：不创建限额也能照常执行分子工具。
    session = Session(id="ses_unconfigured", title="未配置")
    await _call_tool(server, loop, session, "dock", {"limit": 2}, "c9")
    snapshot = FamilyBudget(session).snapshot()
    check(
        snapshot["limits"].get("molecules") is None
        and snapshot["used"].get("molecules", 0) == 0
        and snapshot["reserved"].get("molecules", 0) == 0,
        f"未配置额度时照常执行且不扣额度：{snapshot}",
    )


async def _restart_case(server: FakeModelServer) -> None:
    work = fresh("restart")
    state_path = work / "state.toml"
    manager = SessionManager(state_path)
    root = manager.new_session("重启根会话")
    _budget(root, molecules=3)
    configure_from_task(root)
    budget = FamilyBudget(root)
    budget.reserve("molecules", 2, "stale-hold", reason="旧进程未结算")
    root.resource_budget["reservations"]["stale-hold"]["run_id"] = "dead-process:1"
    manager.save_to_toml()

    reloaded = SessionManager(state_path)
    check(reloaded.load_from_toml(), "状态文件重新载入成功")
    restored = reloaded.get_session(root.id)
    check(restored is not None, "重启后找回归属会话")
    check(
        restored.resource_budget["reserved"].get("molecules") == 2,
        "重启前账本保存着未结算预留",
    )
    registry = ToolRegistry()
    dock = BudgetTool("dock")
    registry.register(dock)
    loop = _loop(server, work, registry)
    server.clear()
    server.script(_text_reply("启动完成"))
    _ask(restored, "继续工作")
    await loop.stream_reply(restored, "")
    after = FamilyBudget(restored).snapshot()
    check(
        after["reserved"].get("molecules", 0) == 0,
        f"重启后遗留预留被释放：{after}",
    )
    check(
        after["reservations"]["stale-hold"]["status"] == "released",
        "遗留预占记录标为已释放",
    )
    await _call_tool(server, loop, restored, "dock", {"limit": 2}, "r1")
    after = FamilyBudget(restored).snapshot()
    check(
        after["used"].get("molecules") == 2
        and after["reserved"].get("molecules", 0) == 0,
        f"重启恢复后额度可重新使用：{after}",
    )


async def _family_and_permission_cases(server: FakeModelServer) -> None:
    work = fresh("family")
    manager = SessionManager(work / "state.toml")
    root = manager.new_session("家族根会话")
    _budget(root, molecules=3)
    configure_from_task(root)
    record = authorization.create(root, "search_web", {})
    authorization.grant(root, record)
    registry = ToolRegistry()
    search = BudgetTool("search_web")
    dock = BudgetTool("dock")
    write = BudgetTool("write")
    registry.register(search)
    registry.register(dock)
    registry.register(write)
    holder: dict[str, Any] = {}

    def factory(session: Session, ledger: Any) -> AgentLoop:
        return _loop(
            server,
            work,
            registry,
            # 与装配根一致：子会话拿不到派发器，预算仍通过宿主定位根会话。
            spawner=None if session.is_subagent else holder.get("host"),
            policy=PermissionPolicy(
                default_ask=frozenset({"search_web", "write"}),
                workspace_root=work,
            ),
        )

    host = AgentHost(manager, factory, EventBus(), work)
    holder["host"] = host
    child = host.spawn(
        root,
        title="子任务",
        task="",
        origin="agent",
        run=False,
        prompt=False,
        task_id="task_child",
        parent_task_id=root.id,
    )
    check(child.root_id == root.id and child.depth == 1, "子会话挂在同一根会话下")
    child_loop = host.loop_for(child.id)

    # 子会话继承根会话的家族授权：计费询问直接放行，不弹窗。
    server.clear()
    server.script(_tool_reply("f1", "search_web", {"limit": 1}), _text_reply())
    _ask(child, "检索一下")
    message = await child_loop.stream_reply(child, "")
    tools = [part for part in message.parts if part.type is PartType.TOOL]
    check(
        tools and tools[0].tool_status is ToolStatus.COMPLETED,
        f"子会话继承父会话授权：{tools}",
    )

    # 子会话不能扩大权限：父级未授权的写操作在无界面时被拒绝且未执行。
    server.clear()
    server.script(
        _tool_reply(
            "f2", "write", {"path": str(work / "blocked.txt"), "content": "x"}
        ),
        _text_reply(),
    )
    _ask(child, "写文件")
    before_write = write.calls
    message = await child_loop.stream_reply(child, "")
    tools = [part for part in message.parts if part.type is PartType.TOOL]
    check(
        tools and tools[0].tool_status is ToolStatus.FAILED,
        f"子会话越权写操作被拒绝：{tools}",
    )
    check(write.calls == before_write, "越权操作没有执行")
    check(not (work / "blocked.txt").exists(), "越权写入没有产生文件")

    # 父子共享同一份根账本，子会话先耗用后父会话只剩实际剩余额度。
    await _call_tool(server, child_loop, child, "dock", {"limit": 2}, "f3")
    snapshot = FamilyBudget(root).snapshot()
    check(
        snapshot["used"].get("molecules") == 2,
        f"子会话耗用记入根账本：{snapshot}",
    )
    check(child.resource_budget == {}, "子会话没有另起一份额度账本")
    root_loop = host.loop_for(root.id)
    before_dock = dock.calls
    message = await _call_tool(server, root_loop, root, "dock", {"limit": 2}, "f4")
    tools = [part for part in message.parts if part.type is PartType.TOOL]
    check(
        tools and tools[0].tool_status is ToolStatus.FAILED,
        f"父会话也受剩余共享额度限制：{tools}",
    )
    check(dock.calls == before_dock, "共享额度不足时父会话没有执行工具")
    check("剩余工作" in (tools[0].tool_output or ""), "父会话拿到剩余工作说明")
    check(FamilyBudget(root).limit("molecules") == 3, "额度上限没有被子级扩大")

    tasks = list(host._tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await host._live_writer.flush()
    host.shutdown()


class _DirectLoop:
    context_window = 128_000
    last_exit_reason = None

    def __init__(self, ledger: Any = None, gate: asyncio.Event | None = None) -> None:
        self.ledger = ledger
        self.gate = gate
        self.cancelled = False
        self.started = asyncio.Event()

    def tool_specs(self, session: Session) -> list[Any]:
        return []

    async def stream_reply(self, session: Session, prompt: str) -> None:
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        message = Message(role="assistant", session_id=session.id)
        message.add_part(
            Part(type=PartType.TEXT, text=f"结论：已完成 {session.task_id or session.id}")
        )
        session.add_message(message)

    def cancel(self) -> None:
        self.cancelled = True


async def _close_host(host: AgentHost) -> None:
    tasks = list(host._tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await host._live_writer.flush()
    host.shutdown()


def _task(task_id: str, *, deps: tuple[str, ...] = ()) -> AgentTask:
    return AgentTask(
        task_id=task_id,
        role="research",
        objective=f"完成 {task_id}",
        dependencies=deps,
    )


async def _scheduler_cases() -> None:
    work = fresh("scheduler")
    manager = SessionManager(work / "state.toml")
    parent = manager.new_session("调度父会话")
    configure_from_task(parent)
    FamilyBudget(parent).configure("task_runs", 2)
    host = AgentHost(
        manager, lambda session, ledger: _DirectLoop(ledger), EventBus(), work
    )
    scheduler = AgentScheduler(AgentDispatcher(host), max_parallel=1, poll=0.0)
    schedule = await scheduler.run(
        parent, [_task("t1"), _task("t2"), _task("t3")]
    )
    snapshot = FamilyBudget(parent).snapshot()
    check(
        len(host.children_of(parent.id)) == 2,
        f"额度只允许派出两个子任务：{len(host.children_of(parent.id))}",
    )
    check(
        schedule.outcomes["t3"].status == "failed"
        and any("剩余工作" in item for item in schedule.outcomes["t3"].problems),
        f"第三个任务因额度不足被拒绝并说明剩余工作：{schedule.outcomes['t3']}",
    )
    check(
        snapshot["used"].get("task_runs") == 2
        and snapshot["reserved"].get("task_runs", 0) == 0,
        f"任务派发额度结算为实际耗用：{snapshot}",
    )
    check(
        any(item.status == "done" for item in schedule.outcomes.values()),
        f"预算不足时已派出的任务仍交付：{schedule.outcomes}",
    )
    await _close_host(host)

    # 并发争用最后一份额度：两个调度同时预占，只有一个成功。
    manager = SessionManager(work / "contend.toml")
    parent = manager.new_session("争用父会话")
    configure_from_task(parent)
    FamilyBudget(parent).configure("task_runs", 1)
    host = AgentHost(
        manager, lambda session, ledger: _DirectLoop(ledger), EventBus(), work
    )
    first = AgentScheduler(AgentDispatcher(host), max_parallel=1, poll=0.0)
    second = AgentScheduler(AgentDispatcher(host), max_parallel=1, poll=0.0)
    one, two = await asyncio.gather(
        first.run(parent, [_task("c1")]),
        second.run(parent, [_task("c2")]),
    )
    statuses = [
        next(iter(one.outcomes.values())).status,
        next(iter(two.outcomes.values())).status,
    ]
    check(statuses.count("failed") == 1, f"最后一份额度只有一个调度拿到：{statuses}")
    snapshot = FamilyBudget(parent).snapshot()
    check(
        snapshot["used"].get("task_runs") == 1
        and snapshot["reserved"].get("task_runs", 0) == 0,
        f"并发争用后账本一致：{snapshot}",
    )
    await _close_host(host)

    # 取消：已取消的父会话不再派发，运行中的子会话被中断并归还预占。
    manager = SessionManager(work / "cancel.toml")
    parent = manager.new_session("取消父会话")
    configure_from_task(parent)
    FamilyBudget(parent).configure("task_runs", 2)
    gate = asyncio.Event()
    host = AgentHost(
        manager, lambda session, ledger: _DirectLoop(ledger, gate), EventBus(), work
    )
    scheduler = AgentScheduler(AgentDispatcher(host), max_parallel=1, poll=0.01)
    running = asyncio.create_task(scheduler.run(parent, [_task("x1"), _task("x2")]))
    for _ in range(200):
        if host.children_of(parent.id):
            break
        await asyncio.sleep(0.01)
    first_child = host.children_of(parent.id)[0]
    parent.status = "cancelled"
    host.cancel(parent.id)
    schedule = await asyncio.wait_for(running, 5)
    check(
        len(host.children_of(parent.id)) == 1,
        f"取消后排队任务没有再启动：{len(host.children_of(parent.id))}",
    )
    check(
        first_child.status == "cancelled",
        f"在途子任务被中断：{first_child.status}",
    )
    check(
        schedule.outcomes["x1"].status == "cancelled"
        and schedule.outcomes["x2"].status == "cancelled",
        f"取消结果覆盖在途与排队任务：{schedule.outcomes}",
    )
    snapshot = FamilyBudget(parent).snapshot()
    check(
        snapshot["reserved"].get("task_runs", 0) == 0,
        f"取消后任务预占归还：{snapshot}",
    )

    # 已取消父会话直接派发被拒绝。
    parent.status = "cancelled"
    try:
        AgentDispatcher(host).dispatch(parent, _task("late"))
    except Exception as error:
        check("已取消" in str(error), f"已取消父会话拒绝新派发：{error}")
    else:
        raise AssertionError("已取消父会话不应再派发")
    gate.set()
    await _close_host(host)


async def _compute_cases() -> None:
    work = fresh("compute")
    previous = os.environ.get("VSA_COMPUTE_CPU_BUDGET")
    os.environ["VSA_COMPUTE_CPU_BUDGET"] = "1"
    try:
        before = PROCESS_BUDGET.snapshot("compute_cpu")
        items = [{"id": "m0", "sleep": 0.5}]
        slow = asyncio.create_task(
            compute_manager.run("probe", fresh("compute-a"), {"seed": 1}, items)
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            now = PROCESS_BUDGET.snapshot("compute_cpu")
            if now["used"] >= 1:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("计算任务没有进入占用状态")
        check(
            PROCESS_BUDGET.snapshot("compute_cpu")["used"] == 1
            and PROCESS_BUDGET.snapshot("compute_cpu")["reserved"] == 0,
            "计算任务运行时占用计入实际耗用",
        )
        try:
            await compute_manager.run(
                "probe", fresh("compute-b"), {"seed": 1}, [{"id": "m1", "sleep": 0.0}]
            )
        except compute_manager.ComputeError as error:
            check("预算" in str(error), f"并发第二个计算任务因预算被拒绝：{error}")
        else:
            raise AssertionError("并发计算任务超过预算却没有被拒绝")
        slow.cancel()
        try:
            await slow
        except asyncio.CancelledError:
            pass
        after_cancel = PROCESS_BUDGET.snapshot("compute_cpu")
        check(
            after_cancel["used"] == 0 and after_cancel["reserved"] == 0,
            f"取消计算任务后归还 CPU 占用：{after_cancel}",
        )
        outcome = await compute_manager.run(
            "probe",
            fresh("compute-c"),
            {"seed": 1},
            [
                {"id": "fast", "sleep": 0.0},
                {"id": "hang", "sleep": 30.0},
            ],
            policy={"normal_timeout_s": 0.3},
        )
        statuses = {row["id"]: row["status"] for row in outcome.records}
        check(
            statuses.get("hang") == "timeout" and statuses.get("fast") == "ok",
            f"计算单元超时被隔离并继续后续：{statuses}",
        )
        after_timeout = PROCESS_BUDGET.snapshot("compute_cpu")
        check(
            after_timeout["used"] == 0 and after_timeout["reserved"] == 0,
            f"超时结束后归还 CPU 占用：{after_timeout}",
        )
        check(
            after_timeout["completed"] > before.get("completed", 0),
            "正常结束的计算任务计入完成次数",
        )
    finally:
        if previous is None:
            os.environ.pop("VSA_COMPUTE_CPU_BUDGET", None)
        else:
            os.environ["VSA_COMPUTE_CPU_BUDGET"] = previous

    check(
        PROCESS_BUDGET.settle("missing", "commit") is False,
        "未知计算预占结算返回 False",
    )


async def run(server: FakeModelServer) -> None:
    await _loop_budget_cases(server)
    await _restart_case(server)
    await _family_and_permission_cases(server)
    await _scheduler_cases()
    await _compute_cases()


def main() -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    previous_toolset = os.environ.get("VSA_TOOLSET")
    os.environ["VSA_TOOLSET"] = "full"
    server = FakeModelServer()
    server.start()
    try:
        asyncio.run(run(server))
    finally:
        server.stop()
        if previous_toolset is None:
            os.environ.pop("VSA_TOOLSET", None)
        else:
            os.environ["VSA_TOOLSET"] = previous_toolset
    print(f"VSA5B 通过 {len(CHECKS)} 项检查")
    for label in CHECKS:
        print(f"- {label}")


if __name__ == "__main__":
    main()
