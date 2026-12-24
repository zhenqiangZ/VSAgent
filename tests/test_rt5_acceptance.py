"""RT5-06：交付核验与审批去重验收（R08、R11）。

全部使用临时目录、合成会话与临时账本；脚本由真实本地子进程执行。
R08 验证脚本零退出但结果为空或缺文件时交付核验拦截虚假 completed。
R11 验证相同调用由两个 UI 监听或重复传递时按 request_id 与所属任务去重，
拒绝与执行失败分开计数。
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-06-accept-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import reports  # noqa: E402
from vsagent.core.agent.execution.dispatcher import AgentDispatcher  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.scheduler import AgentScheduler  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy, Verdict  # noqa: E402
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.roles.contracts import AgentTask  # noqa: E402
from vsagent.core.agent.roles.profiles import profile  # noqa: E402
from vsagent.core.agent.tools import BashTool, ToolRegistry, WriteTool  # noqa: E402
from vsagent.core.agent.validators import acceptance  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartRole, PartType, Session, ToolStatus  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


# ---------------------------------------------------------------------------
# R08：脚本零退出但结果为空或缺文件，交付核验必须拦截虚假 completed
# ---------------------------------------------------------------------------


class _SchedHost:
    """只实现调度器需要的 spawn / children_of / wait。"""

    def __init__(self, workspace: Path, fill) -> None:  # type: ignore[no-untyped-def]
        self.workspace_root = workspace
        self.ledger = None
        self.children: list[Session] = []
        self.calls: list[dict[str, Any]] = []
        self.fill = fill

    def ledger_for(self, session: Session) -> Any:
        return self.ledger

    def spawn(self, session: Session, **kwargs: Any) -> Session:
        child = Session(
            id=f"ses_r08_{len(self.children) + 1}",
            title=str(kwargs.get("title") or ""),
            parent_id=session.id,
            root_id=session.family_id,
            depth=1,
            status="running",
            agent_role=str(kwargs.get("agent_role") or ""),
            task_id=str(kwargs.get("task_id") or ""),
            required_outputs=list(kwargs.get("required_outputs") or []),
        )
        self.children.append(child)
        self.calls.append(dict(kwargs))
        return child

    def children_of(self, parent_id: str) -> list[Session]:
        return [child for child in self.children if child.parent_id == parent_id]

    async def wait(self, ids: list[str], timeout: float = 20.0) -> list[str]:
        out: list[str] = []
        for child in self.children:
            if child.id in ids:
                self.fill(child)
                out.append(child.id)
        return out

    def cancel(self, session_id: str) -> None:
        pass


def _child_with_bash(bash_result: Any, answer: str = "已完成并生成结果文件。") -> Any:
    def fill(child: Session) -> None:
        child.status = "done"
        message = Message(role="assistant", session_id=child.id)
        message.add_part(
            Part(
                type=PartType.TOOL,
                tool_name="bash",
                tool_status=ToolStatus.COMPLETED,
                tool_output=bash_result.output,
                tool_meta=dict(bash_result.meta),
            )
        )
        message.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text=answer))
        child.add_message(message)
        child.finish_declaration = {
            "status": "completed",
            "completed": ["生成结果文件"],
            "gaps": [],
            "blocked_reason": "",
            "summary": "完成",
        }

    return fill


async def check_r08_zero_exit_delivery_verification() -> None:
    """R08：零退出码但结果为空或缺文件时，交付核验拦截虚假 completed。"""
    workspace = WORK / "r08"
    workspace.mkdir(parents=True, exist_ok=True)
    bash = BashTool(cwd=workspace, timeout=20)

    # 真实受控脚本：零退出，但只写出空文件。
    empty_script = (
        f"{shlex.quote(sys.executable)} -c "
        "\"from pathlib import Path; Path('result.csv').write_text('')\""
    )
    empty_run = await bash.run({"command": empty_script})
    result_path = workspace / "result.csv"
    check(
        not empty_run.failed and empty_run.meta.get("exit_code") == 0,
        f"R08 空结果脚本零退出：{empty_run.meta} / {empty_run.output[:120]}",
    )
    check(
        result_path.is_file() and result_path.stat().st_size == 0,
        "R08 合成脚本确实生成了 0 字节结果文件",
    )

    # 真实受控脚本：零退出，但目标文件根本没有生成。
    missing_run = await bash.run({"command": "true"})
    check(
        not missing_run.failed and missing_run.meta.get("exit_code") == 0,
        f"R08 缺文件脚本零退出：{missing_run.meta} / {missing_run.output[:120]}",
    )
    check(not (workspace / "missing.csv").exists(), "R08 合成脚本确实没有生成目标文件")

    empty_task = AgentTask(
        task_id="r08-empty",
        role="pocket",
        objective="生成结果表 result.csv",
        acceptance_criteria=[
            {
                "kind": "artifact_exists",
                "target": "path:result.csv",
                "output": "结果表",
                "source": "contract",
            }
        ],
    )
    missing_task = AgentTask(
        task_id="r08-missing",
        role="pocket",
        objective="生成结果表 missing.csv",
        acceptance_criteria=[
            {
                "kind": "artifact_exists",
                "target": "path:missing.csv",
                "output": "结果表",
                "source": "contract",
            }
        ],
    )

    empty_checked = acceptance.check(empty_task, ledger=None, workspace=workspace)
    check(
        not empty_checked.ok
        and any(item.code == "empty_path" for item in empty_checked.blocking),
        f"R08 空文件不能通过交付核验：{empty_checked.problems()}",
    )
    missing_checked = acceptance.check(missing_task, ledger=None, workspace=workspace)
    check(
        not missing_checked.ok
        and any(item.code == "missing_path" for item in missing_checked.blocking),
        f"R08 缺文件不能通过交付核验：{missing_checked.problems()}",
    )

    for label, task, bash_result, expected_output in (
        ("空文件", empty_task, empty_run, "result.csv"),
        ("缺文件", missing_task, missing_run, "missing.csv"),
    ):
        host = _SchedHost(workspace, _child_with_bash(bash_result))
        scheduler = AgentScheduler(AgentDispatcher(host), max_parallel=1, poll=0.0)
        parent = Session(id=f"ses_r08_parent_{label}")
        result = await scheduler.run(parent, [task])
        outcome = result.outcomes[task.task_id]
        child = host.children[0]
        built = result.reports[task.task_id]
        check(
            outcome.status == "partial",
            f"R08 {label}：调度不得把虚假 completed 当完成：{outcome}",
        )
        check(
            any("验收未通过" in item for item in outcome.problems),
            f"R08 {label}：问题清单记录交付核验未通过：{outcome.problems}",
        )
        check(
            child.task_status == "partial",
            f"R08 {label}：会话持久任务状态同步降级为 partial：{child.task_status}",
        )
        check(
            built.report.task_status == "partial",
            f"R08 {label}：报告任务状态同步降级为 partial：{built.report.task_status}",
        )
        check(
            expected_output in "\n".join(built.report.unresolved_questions)
            or expected_output in "\n".join(built.report.limitations),
            f"R08 {label}：报告留下未交付文件说明：{built.report.limitations} / {built.report.unresolved_questions}",
        )


# ---------------------------------------------------------------------------
# R11：两个 UI 监听或重复传递按 request_id 与所属任务去重；拒绝与失败分开
# ---------------------------------------------------------------------------


def _task_session(name: str, *, attempt: int = 1) -> Session:
    item = Session(
        id=name,
        depth=1,
        parent_id=f"parent-{name}",
        task_id=f"task-{name}",
        task_attempt=attempt,
        agent_role="pocket",
        workspace_mode="task",
    )
    item.task_state.goal = "验证审批去重与拒绝统计"
    return item


def _loop(bus: EventBus) -> AgentLoop:
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    tools = ToolRegistry()
    tools.register(WriteTool(cwd=ROOT))
    tools.register(BashTool(cwd=ROOT, timeout=20))
    return AgentLoop(
        bus,
        OpenAICompatProvider(config),
        tools,
        config,
        workspace_root=ROOT,
        policy=PermissionPolicy(workspace_root=ROOT),
    )


def _new_tool_part(item: Session, tool: str, arguments: dict) -> tuple[Message, Part]:
    message = item.add_message(Message(role="assistant", session_id=item.id))
    part = Part(type=PartType.TOOL, tool_name=tool, tool_input=dict(arguments))
    message.add_part(part)
    return message, part


async def _wait_status(part: Part, wanted: ToolStatus, timeout: float = 5.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if part.tool_status is wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"等待 {wanted.value} 超时：{part.tool_status.value} / {part.tool_output[:160]}"
    )


async def check_r11_dedup_and_denial_separation() -> None:
    """R11：重复 UI 监听/传递按 request_id 与所属任务去重；拒绝不计执行失败。"""
    # --- 1. 错误所属任务与重复展示事件 ---
    bus = EventBus()
    asks: list[dict[str, Any]] = []
    bus.subscribe("permission.ask", lambda data: asks.append(dict(data)))
    loop = _loop(bus)
    item = _task_session("ses_r11_task")
    message, part = _new_tool_part(item, "write", {"path": "r11-first.txt", "content": "x"})
    running = asyncio.create_task(loop._execute_tool_once(item, message, part))
    await _wait_status(part, ToolStatus.AWAITING)
    check(len(asks) == 1, "R11 实际发出一次 permission.ask")
    pending = loop._pending_permissions[part.id]
    request_key = pending.request_key
    actual_task_id = pending.task_id

    # 两个不属于当前任务的展示事件（同会话、不同任务/请求）不得计入。
    loop._on_permission_displayed(
        {
            "session_id": item.id,
            "task_id": "task-other",
            "attempt": 1,
            "role": "pocket",
            "part_id": part.id,
            "request_id": request_key,
        }
    )
    loop._on_permission_displayed(
        {
            "session_id": item.id,
            "task_id": "task-old",
            "attempt": 2,
            "role": "pocket",
            "part_id": part.id,
            "request_id": "perm:old-task",
        }
    )
    loop._on_permission_displayed(
        {
            "session_id": item.id,
            "task_id": actual_task_id,
            "attempt": pending.attempt,
            "role": "pocket",
            "part_id": part.id,
        }
    )
    check(
        loop.permission_metrics["displayed"] == 0,
        f"R11 非本任务或缺 request_id 的展示事件不计数：{loop.permission_metrics['displayed']}",
    )

    # 两个 UI 监听重复投递同一条正确任务的展示事件：只计一次。
    correct_event = {
        "session_id": item.id,
        "task_id": actual_task_id,
        "attempt": pending.attempt,
        "role": "pocket",
        "part_id": part.id,
        "request_id": request_key,
    }
    loop._on_permission_displayed(correct_event)
    loop._on_permission_displayed(dict(correct_event))
    check(
        loop.permission_metrics["displayed"] == 1,
        f"R11 两个 UI 监听重复展示按 request_id 与任务去重：{loop.permission_metrics['displayed']}",
    )
    displayed_audit = [
        event for event in loop.permission_audit if event.get("kind") == "displayed"
    ]
    check(
        len(displayed_audit) == 1
        and displayed_audit[0].get("request_id") == request_key
        and displayed_audit[0].get("task_id") == actual_task_id,
        f"R11 展示审计绑定 request_id 与实际任务：{displayed_audit}",
    )
    check(
        loop.resolve_permission(part.id, Verdict.ALLOW),
        "R11 第一次答复送达等待中的请求",
    )
    check(
        not loop.resolve_permission(part.id, Verdict.ALLOW),
        "R11 重复答复不再生效",
    )
    await asyncio.wait_for(running, timeout=20)
    check(part.tool_status is ToolStatus.COMPLETED, "R11 首次答复后工具完成")
    check(
        loop.permission_metrics["allowed"] == 1 and loop.permission_metrics["choice_once"] == 1,
        f"R11 重复答复只计一次允许与一次选择：{loop.permission_metrics}",
    )

    # --- 2. 同范围两次并发调用由两个 UI 监听重复展示 ---
    bus2 = EventBus()
    asks2: list[dict[str, Any]] = []

    def listener_one(data: dict[str, Any]) -> None:
        asks2.append(dict(data))
        visible = dict(data)
        visible.update(
            {
                "task_id": "task-ses_r11_concurrent",
                "attempt": 1,
                "role": "pocket",
            }
        )
        bus2.publish("permission.displayed", visible)

    def listener_two(data: dict[str, Any]) -> None:
        visible = dict(data)
        visible.update(
            {
                "task_id": "task-ses_r11_concurrent",
                "attempt": 1,
                "role": "pocket",
            }
        )
        bus2.publish("permission.displayed", visible)

    bus2.subscribe("permission.ask", listener_one)
    bus2.subscribe("permission.ask", listener_two)
    concurrent_loop = _loop(bus2)
    concurrent_item = _task_session("ses_r11_concurrent")
    concurrent_message = concurrent_item.add_message(
        Message(role="assistant", session_id=concurrent_item.id)
    )
    parts: list[Part] = []
    tasks: list[asyncio.Task[Any]] = []
    for _ in range(2):
        part_item = Part(
            type=PartType.TOOL,
            tool_name="write",
            tool_input={"path": "r11-merged.txt", "content": "same"},
        )
        concurrent_message.add_part(part_item)
        parts.append(part_item)
        tasks.append(
            asyncio.create_task(
                concurrent_loop._execute_tool_once(
                    concurrent_item, concurrent_message, part_item
                )
            )
        )
    for _ in range(200):
        if all(item.tool_status is ToolStatus.AWAITING for item in parts):
            break
        await asyncio.sleep(0.01)
    check(
        all(item.tool_status is ToolStatus.AWAITING for item in parts),
        "R11 两个并发同范围请求都在等待",
    )
    check(
        len(asks2) == 1 and concurrent_loop.permission_metrics["events"] == 1,
        f"R11 同范围并发合并为一条 permission.ask：{len(asks2)}",
    )
    check(
        concurrent_loop.permission_metrics["displayed"] == 1,
        f"R11 两个 UI 监听重复展示只计一次：{concurrent_loop.permission_metrics['displayed']}",
    )
    check(
        concurrent_loop.permission_metrics["reused"] == 1,
        "R11 同范围并发复用一次请求",
    )
    first_answer = concurrent_loop.resolve_permission(parts[0].id, Verdict.ALLOW, task=True)
    duplicate_first = concurrent_loop.resolve_permission(parts[0].id, Verdict.ALLOW, task=True)
    duplicate_second = concurrent_loop.resolve_permission(parts[1].id, Verdict.ALLOW, task=True)
    check(
        first_answer and not duplicate_first and not duplicate_second,
        "R11 合并请求的重复答复只接受一次",
    )
    await asyncio.gather(*tasks)
    check(
        all(item.tool_status is ToolStatus.COMPLETED for item in parts),
        "R11 合并请求的每个等待者都完成",
    )
    check(
        concurrent_loop.permission_metrics["allowed"] == 1
        and concurrent_loop.permission_metrics["choice_task"] == 1
        and concurrent_loop.permission_metrics["grant_created"] == 1,
        f"R11 合并请求只计一次选择、允许与创建：{concurrent_loop.permission_metrics}",
    )

    # --- 3. 拒绝与执行失败分开计数 ---
    deny_bus = EventBus()
    deny_asks: list[dict[str, Any]] = []
    deny_bus.subscribe("permission.ask", lambda data: deny_asks.append(dict(data)))
    deny_bus.subscribe(
        "permission.ask",
        lambda data: deny_bus.publish(
            "permission.displayed",
            {
                **data,
                "task_id": "task-ses_r11_deny",
                "attempt": 1,
                "role": "pocket",
            },
        ),
    )
    deny_bus.subscribe(
        "permission.ask",
        lambda data: deny_bus.publish(
            "permission.displayed",
            {
                **data,
                "task_id": "task-ses_r11_deny",
                "attempt": 1,
                "role": "pocket",
            },
        ),
    )
    deny_loop = _loop(deny_bus)
    deny_item = _task_session("ses_r11_deny")
    deny_message, deny_part = _new_tool_part(
        deny_item, "write", {"path": "r11-denied.txt", "content": "must-not-write"}
    )
    deny_running = asyncio.create_task(
        deny_loop._execute_tool_once(deny_item, deny_message, deny_part)
    )
    await _wait_status(deny_part, ToolStatus.AWAITING)
    check(
        deny_loop.permission_metrics["displayed"] == 1,
        f"R11 拒绝前重复展示仍只计一次：{deny_loop.permission_metrics['displayed']}",
    )
    first_deny = deny_loop.resolve_permission(deny_part.id, Verdict.DENY)
    second_deny = deny_loop.resolve_permission(deny_part.id, Verdict.DENY)
    check(first_deny and not second_deny, "R11 重复拒绝只交付一次")
    await asyncio.wait_for(deny_running, timeout=20)
    check(
        deny_part.tool_status is ToolStatus.FAILED
        and deny_part.tool_failure == "permission",
        "R11 拒绝保留失败状态与权限类别供界面展示",
    )
    check(
        deny_loop.permission_metrics["denied"] == 1
        and deny_loop.permission_metrics["allowed"] == 0
        and deny_loop.permission_metrics["executed"] == 0,
        f"R11 拒绝只计拒绝，不计允许或实际执行：{deny_loop.permission_metrics}",
    )
    check(
        deny_loop.runtime_metrics.counts().get("tool", 0) == 0,
        f"R11 拒绝不产生工具执行失败指标：{deny_loop.runtime_metrics.counts()}",
    )
    check(
        deny_loop.permission_metrics["choice_deny"] == 1
        and deny_loop.permission_metrics["choice_unknown"] == 0,
        "R11 拒绝选择计一次 deny，不混入 unknown",
    )
    deny_scope_file = ROOT / "r11-denied.txt"
    check(not deny_scope_file.exists(), "R11 拒绝没有落盘副作用")
    reply = deny_message.add_part(
        Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text="写入被拒绝，未生成文件。")
    )
    check(reply is not None, "R11 合成正式回答已写入")
    failed = reports.failed_calls(deny_item)
    check(
        not failed,
        f"R11 用户拒绝不计入工具失败列表：{failed}",
    )
    built = reports.build(deny_item, profile("pocket"), ledger=None)
    check(
        not any("没有恢复" in item for item in built.report.limitations),
        f"R11 拒绝不写成未恢复工具失败：{built.report.limitations}",
    )


async def main() -> None:
    await check_r08_zero_exit_delivery_verification()
    await check_r11_dedup_and_denial_separation()


if __name__ == "__main__":
    try:
        asyncio.run(main())
        print(f"通过 {len(CHECKS)} 项检查：")
        for label in CHECKS:
            print("  - " + label)
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
