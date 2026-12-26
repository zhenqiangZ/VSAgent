"""RT4-04 task-scoped approvals.

P01-P06 use synthetic sessions, temporary workspaces and short local processes.
The dialog section mounts the real Textual permission component; it is a
component-level UI test, not a full packaged-app run.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt4-04-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import task_grant
from vsagent.core.agent.execution.loop import AgentLoop
from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.execution.sandbox import SandboxCapabilities
from vsagent.core.agent.permission import PermissionPolicy, Verdict
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig
from vsagent.core.agent.roles.prompt import TASK_GRANT_ACTIVE_PROMPT, TASK_GRANT_UNAVAILABLE_PROMPT
from vsagent.core.agent.tools import BashTool, PatchTool, ReadTool, ToolRegistry, WriteTool
from vsagent.core.event_bus import EventBus
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus
from vsagent.screens.permission import PermissionAnswer, PermissionDialog

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def session(name: str, *, role: str = "pocket", attempt: int = 1) -> Session:
    item = Session(
        id=name,
        depth=1,
        task_id=f"task-{name}",
        task_attempt=attempt,
        agent_role=role,
        workspace_mode="task",
    )
    item.task_state.goal = f"goal for {name}"
    return item


def add_file_input(item: Session, path: Path) -> None:
    message = item.add_message(Message(role="user", session_id=item.id))
    message.add_part(Part(type=PartType.FILE, file_path=str(path)))


def registry() -> ToolRegistry:
    tools = ToolRegistry()
    for tool in (
        ReadTool(cwd=ROOT),
        WriteTool(cwd=ROOT),
        PatchTool(cwd=ROOT),
        BashTool(cwd=ROOT, timeout=20),
    ):
        tools.register(tool)
    return tools


def build_loop(bus: EventBus) -> AgentLoop:
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    return AgentLoop(
        bus,
        OpenAICompatProvider(config),
        registry(),
        config,
        workspace_root=ROOT,
        policy=PermissionPolicy(workspace_root=ROOT),
    )


def new_part(item: Session, tool: str, arguments: dict) -> tuple[Message, Part]:
    message = item.add_message(Message(role="assistant", session_id=item.id))
    part = Part(type=PartType.TOOL, tool_name=tool, tool_input=dict(arguments))
    message.add_part(part)
    return message, part


async def wait_status(part: Part, wanted: ToolStatus, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if part.tool_status is wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"等待工具状态 {wanted} 超时，当前 {part.tool_status} / {part.tool_output} / {part.permission}"
    )


async def execute(
    loop: AgentLoop,
    item: Session,
    tool: str,
    arguments: dict,
    *,
    task: bool = False,
    once: bool = False,
    deny: bool = False,
) -> Part:
    message, part = new_part(item, tool, arguments)
    running = asyncio.create_task(loop._execute_tool_once(item, message, part))
    if task or once or deny:
        await wait_status(part, ToolStatus.AWAITING)
        if deny:
            check(loop.resolve_permission(part.id, Verdict.DENY), "拒绝交回对应请求")
        elif task:
            check(loop.resolve_permission(part.id, Verdict.ALLOW, task=True), "任务授权交回对应请求")
        else:
            check(loop.resolve_permission(part.id, Verdict.ALLOW), "单次允许交回对应请求")
    await asyncio.wait_for(running, timeout=20)
    return part


async def p01_read_and_continuous_write() -> None:
    bus = EventBus()
    asks: list[dict] = []
    bus.subscribe("permission.ask", lambda data: asks.append(data))
    loop = build_loop(bus)
    item = session("ses_p01")
    source = WORK / "p01-input.txt"
    source.write_text("READ-ONLY-INPUT\n", encoding="utf-8")
    add_file_input(item, source)
    scope = scope_for(item, ROOT)
    input_copy = scope.inputs[0]

    read = await execute(loop, item, "read", {"path": str(input_copy)})
    check(read.tool_status is ToolStatus.COMPLETED and "READ-ONLY-INPUT" in read.tool_output,
          "P01 受控只读直接读取，不误报修改")
    check(not asks, "P01 只读没有弹出权限请求")

    first = await execute(loop, item, "write", {"path": "a.txt", "content": "A"}, task=True)
    check(first.tool_status is ToolStatus.COMPLETED, "P01 任务授权后第一次写入")
    second = await execute(loop, item, "write", {"path": "b.txt", "content": "B"})
    check(second.tool_status is ToolStatus.COMPLETED, "P01 同范围第二次写入连续执行")
    check(len(asks) == 1, f"P01 同范围连续写入只弹一次：{len(asks)}")
    check((scope.writable / "a.txt").is_file() and (scope.writable / "b.txt").is_file(),
          "P01 两个工作副本都在任务目录")
    check(input_copy.read_text(encoding="utf-8") == "READ-ONLY-INPUT\n", "P01 只读输入没有被改")


async def p02_once_scope_expansion_and_originals() -> None:
    bus = EventBus()
    asks: list[dict] = []
    bus.subscribe("permission.ask", lambda data: asks.append(data))
    loop = build_loop(bus)
    item = session("ses_p02")
    await execute(loop, item, "write", {"path": "once.txt", "content": "x"}, once=True)
    await execute(loop, item, "write", {"path": "later.txt", "content": "y"}, once=True)
    check(len(asks) == 2, f"P02 单次允许不授权后续：{len(asks)}")

    item = session("ses_p02_task")
    source = WORK / "p02-original.txt"
    source.write_text("ORIGINAL\n", encoding="utf-8")
    add_file_input(item, source)
    scope = scope_for(item, ROOT)
    await execute(loop, item, "write", {"path": "inside.txt", "content": "ok"}, task=True)
    outside = ROOT / "p02-outside.txt"
    outside.unlink(missing_ok=True)
    denied = await execute(loop, item, "write", {"path": str(outside), "content": "no"})
    check(denied.tool_status is ToolStatus.FAILED and not outside.exists(),
          "P02 可写范围扩大被任务范围拒绝")
    original = scope.inputs[0]
    before = hashlib.sha256(original.read_bytes()).hexdigest()
    denied_original = await execute(
        loop, item, "patch", {"path": str(original), "old": "ORIGINAL", "new": "CHANGED"}
    )
    check(denied_original.tool_status is ToolStatus.FAILED, "P02 原件修改被拒绝")
    check(hashlib.sha256(original.read_bytes()).hexdigest() == before, "P02 原件内容未变")

    check(task_grant.request_for(item, "web", {}) is None, "P02 联网/费用操作不进入任务授权")
    check(task_grant.request_for(item, "read", {"path": str(original)}) is None, "P02 读取不产生任务授权")


async def p03_no_backend_and_plan() -> None:
    item = session("ses_p03")
    before = task_grant.probe
    task_grant.probe = lambda: SandboxCapabilities(reason="测试：无隔离后端")
    try:
        bus = EventBus()
        asks: list[dict] = []
        bus.subscribe("permission.ask", lambda data: asks.append(data))
        loop = build_loop(bus)
        part = await execute(loop, item, "bash", {"command": "echo should_not_run"}, task=True)
        check(part.tool_status is ToolStatus.FAILED, "P03 无隔离后端时任务 Bash 被拒绝")
        check(not loop._task_grants, "P03 无隔离后端没有建立任务授权")
        check(asks and asks[0].get("task_scope") is None, "P03 无后端对话框不提供任务授权范围")
        check(not (scope_for(item, ROOT).writable / "should_not_run").exists(), "P03 命令没有执行")
    finally:
        task_grant.probe = before

    plan = session("ses_p03_plan")
    plan.agent_name = "Plan"
    bus = EventBus()
    asks = []
    bus.subscribe("permission.ask", lambda data: asks.append(data))
    loop = build_loop(bus)
    part = await execute(loop, plan, "write", {"path": "plan.txt", "content": "no"})
    check(part.tool_status is ToolStatus.FAILED and not (scope_for(plan, ROOT).writable / "plan.txt").exists(),
          "P03 Plan 写入被拒绝且未执行")
    check(not asks, "P03 Plan 不通过一次询问覆盖禁止项")


async def p04_merge_and_deny_cache() -> None:
    bus = EventBus()
    asks: list[dict] = []
    bus.subscribe("permission.ask", lambda data: asks.append(data))
    loop = build_loop(bus)
    item = session("ses_p04")
    message = item.add_message(Message(role="assistant", session_id=item.id))
    parts = []
    running = []
    for _ in range(2):
        part = Part(type=PartType.TOOL, tool_name="write", tool_input={"path": "same.txt", "content": "x"})
        message.add_part(part)
        parts.append(part)
        running.append(asyncio.create_task(loop._execute_tool_once(item, message, part)))
    for _ in range(100):
        if all(part.tool_status is ToolStatus.AWAITING for part in parts):
            break
        await asyncio.sleep(0.01)
    check(all(part.tool_status is ToolStatus.AWAITING for part in parts), "P04 两个同范围请求都在等待")
    check(len(asks) == 1, f"P04 同范围并发只显示一条询问：{len(asks)}")
    check(loop.permission_metrics["reused"] >= 1, "P04 记录一次请求复用")
    check(loop.resolve_permission(parts[0].id, Verdict.ALLOW, task=True), "P04 合并请求被批准")
    await asyncio.gather(*running)
    check(all(part.tool_status is ToolStatus.COMPLETED for part in parts),
          "P04 合并请求的每个结果都完成")
    check((scope_for(item, ROOT).writable / "same.txt").is_file(), "P04 合并请求实际执行一次")

    denied_bus = EventBus()
    denied_asks: list[dict] = []
    denied_bus.subscribe("permission.ask", lambda data: denied_asks.append(data))
    denied_loop = build_loop(denied_bus)
    denied_item = session("ses_p04_deny")
    first = await execute(denied_loop, denied_item, "write", {"path": "deny.txt", "content": "x"}, deny=True)
    second = await execute(denied_loop, denied_item, "write", {"path": "deny.txt", "content": "x"})
    check(first.tool_status is ToolStatus.FAILED and second.tool_status is ToolStatus.FAILED,
          "P04 拒绝后重复请求失败而非重试成功")
    check(len(denied_asks) == 1, f"P04 拒绝后不循环弹窗：{len(denied_asks)}")
    check("拒绝" in (second.tool_output or ""), "P04 第二次直接说明此前拒绝")
    denied_loop.clear_permission_denials()
    third = await execute(denied_loop, denied_item, "write", {"path": "deny.txt", "content": "x"}, deny=True)
    check(third.tool_status is ToolStatus.FAILED and len(denied_asks) == 2,
          "P04 用户主动重试后允许重新决定")


async def p05_revoke_task_and_cancel() -> None:
    bus = EventBus()
    asks: list[dict] = []
    bus.subscribe("permission.ask", lambda data: asks.append(data))
    loop = build_loop(bus)
    item = session("ses_p05")
    await execute(loop, item, "write", {"path": "granted.txt", "content": "x"}, task=True)
    check(bool(loop._task_grants), "P05 任务授权已建立")
    loop.revoke_task_grants("test-revoke")
    check(not loop._task_grants, "P05 撤销后授权立即消失")
    await execute(loop, item, "write", {"path": "after-revoke.txt", "content": "x"}, once=True)
    check(len(asks) == 2, "P05 撤销后同范围写入重新询问")
    restarted = build_loop(EventBus())
    check(not restarted._task_grants, "P05 重启/新循环不恢复原授权")
    loop.remove_task_grants("task-ended")
    check(loop._task_terminated, "P05 任务结束标记立即使授权失效")

    item.task_attempt = 2
    check(not loop._task_grant_decision(item, "write", {"path": "attempt2.txt"}), "P05 跨尝试不继承授权")

    cancel_bus = EventBus()
    cancel_bus.subscribe("permission.ask", lambda _data: None)
    cancel_loop = build_loop(cancel_bus)
    cancel_item = session("ses_p05_cancel")
    message, part = new_part(cancel_item, "write", {"path": "late.txt", "content": "late"})
    running = asyncio.create_task(cancel_loop._execute_tool_once(cancel_item, message, part))
    await wait_status(part, ToolStatus.AWAITING)
    cancel_loop.cancel()
    await asyncio.wait_for(running, timeout=5)
    check(part.tool_status is ToolStatus.FAILED, "P05 取消后等待中的工具失败")
    check(not (scope_for(cancel_item, ROOT).writable / "late.txt").exists(), "P05 取消没有迟到写入")
    check(not cancel_loop.resolve_permission(part.id, Verdict.ALLOW, task=True), "P05 取消后的迟到答复不生效")

    bash_item = session("ses_p05_bash")
    bash_scope = scope_for(bash_item, ROOT)
    pid_file = bash_scope.writable / "p05-child.pid"
    late_file = bash_scope.writable / "p05-late.txt"
    command = f"sleep 30 & echo $! > {pid_file}; sleep 0.2; echo late > {late_file}; wait"
    process = asyncio.create_task(
        BashTool(cwd=ROOT, timeout=30).execute({"command": command}, session=bash_item)
    )
    for _ in range(100):
        if pid_file.is_file():
            break
        await asyncio.sleep(0.01)
    process.cancel()
    try:
        await process
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.4)
    check(not late_file.exists(), "P05 取消后整棵进程树被回收，没有迟到写入")


async def p06_prompt_and_dialog() -> None:
    raw = (ROOT / "docs/autonomy/RT5-02.md").read_text(encoding="utf-8")
    blocks = [item.strip() for item in re.findall(r"```text\n(.*?)```", raw, re.S)]
    check(TASK_GRANT_ACTIVE_PROMPT.strip() in "\n\n".join(blocks), "P06 已授权提示与任务书原文一致")
    check("当前任务授权已覆盖本次操作" in TASK_GRANT_ACTIVE_PROMPT, "P06 已授权提示采用 RT5-02 原文")
    check(TASK_GRANT_UNAVAILABLE_PROMPT.strip() in "\n\n".join(blocks), "P06 未授权提示与任务书原文一致")
    check("当前请求尚未获得可复用的任务授权" in TASK_GRANT_UNAVAILABLE_PROMPT, "P06 未授权提示采用 RT5-02 原文")

    item = session("ses_p06")
    p06_bus = EventBus()
    def simulate_display(data: dict) -> None:
        p06_bus.publish("permission.displayed", data)

    p06_bus.subscribe("permission.ask", simulate_display)
    loop = build_loop(p06_bus)
    check(loop._task_prompt(item) == TASK_GRANT_UNAVAILABLE_PROMPT,
          "P06 无授权时注入未授权提示")
    await execute(loop, item, "write", {"path": "prompt.txt", "content": "x"}, task=True)
    check(loop._task_prompt(item) == TASK_GRANT_ACTIVE_PROMPT,
          "P06 任务授权建立后替换为已授权提示")
    check(loop.permission_metrics["requests"] == 1, "P06 记录一次权限请求")
    check(loop.permission_metrics["events"] == 1, "P06 记录一次 permission.ask 事件")
    check(loop.permission_metrics["displayed"] == 1, "P06 模拟 UI 记录一次真实展示")
    check(loop.permission_metrics["executed"] == 1, "P06 记录一次实际执行")

    request = task_grant.request_for(item, "write", {"path": "dialog.txt", "content": "x"})
    check(request is not None, "P06 任务对话框有真实范围")
    from textual.app import App

    class Demo(App[None]):
        def __init__(self) -> None:
            super().__init__()
            self.answer: PermissionAnswer | None = None

        def on_mount(self) -> None:
            self.push_screen(
                PermissionDialog(
                    "write",
                    "dialog.txt",
                    "pocket",
                    "需要确认",
                    task_mode=True,
                    task_scope=request,
                ),
                self._answered,
            )

        def _answered(self, result: PermissionAnswer) -> None:
            self.answer = result

    app = Demo()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        dialog = app.screen
        check(isinstance(dialog, PermissionDialog), "P06 真实 Textual 权限组件被挂载")
        shown = " ".join(
            str(node.render())
            for selector in ("#permission-label", "#permission-argument-text")
            for node in dialog.query(selector)
        )
        check("路径" in shown and "dialog.txt" in shown,
              f"P06 任务对话框只展示主参数：{shown}")
        check("授权在任务结束或撤销时失效" not in shown,
              "P06 对话框不展示任务范围说明")
        check(not bool(dialog.query("#permission-task-scope")),
              "P06 任务对话框不再渲染范围文本")
        check(bool(dialog.query("#permission-allow-task")), "P06 提供允许当前任务按钮")
        check(bool(dialog.query("#permission-all")),
              "P06 任务对话框提供本会话全部免批")
        await pilot.press("t")
        await pilot.pause()
        check(app.answer is not None and app.answer.task is True, "P06 真实组件选择允许当前任务")


async def main() -> None:
    await p01_read_and_continuous_write()
    await p02_once_scope_expansion_and_originals()
    await p03_no_backend_and_plan()
    await p04_merge_and_deny_cache()
    await p05_revoke_task_and_cancel()
    await p06_prompt_and_dialog()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
