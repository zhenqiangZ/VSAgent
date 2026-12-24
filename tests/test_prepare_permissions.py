"""PR-03B 专用测试：权限、工作区与预算的边界。

直接执行：`.venv/bin/python tests/test_prepare_permissions.py`

全部使用临时目录、隔离 HOME 与合成会话；不访问真实登记表、不联网、不付费。
覆盖：按角色选择的只读参考映射、登记工具的任务授权与目录目标、维护模式
家族授权不扩大（登记不授予 Bash）、脚本硬限制的可计量路径、并发预留与
取消释放、授权过期/撤销/后端降级后的重验与迟到结果拒绝、拒绝后不重复弹窗。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="pr-03b-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
os.environ["HOME"] = str(WORK / "home")
Path(os.environ["HOME"]).mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))

from vsagent.core.agent import authorization  # noqa: E402
from vsagent.core.agent.budget import BudgetExceeded, FamilyBudget  # noqa: E402
from vsagent.core.agent.execution import task_grant  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.pocket_scope import scope_for  # noqa: E402
from vsagent.core.agent.execution.sandbox import SandboxCapabilities  # noqa: E402
from vsagent.core.agent.execution.workspace import (  # noqa: E402
    reference_files_for,
    workspace_for,
)
from vsagent.core.agent.permission import (  # noqa: E402
    DEFAULT_ASK,
    TASK_GRANT_TOOLS,
    PermissionPolicy,
    Verdict,
    reference_topics,
)
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.tools import (  # noqa: E402
    BashTool,
    PatchTool,
    ReadTool,
    Tool,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    WriteTool,
)
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402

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


class StubRegisterProduct(Tool):
    """合成登记工具：只验证权限/审批链，不实现 03A 的登记服务。"""

    spec = ToolSpec(
        name="register_product",
        description="合成登记工具（测试替身）",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "kind": {"type": "string"},
                "summary": {"type": "string"},
                "purpose": {"type": "string"},
                "parents": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["path", "kind", "summary"],
        },
    )
    primary_argument = "path"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return ToolResult(output="登记完成", meta={"handle": "product#1"})


def registry() -> ToolRegistry:
    tools = ToolRegistry()
    for tool in (
        ReadTool(cwd=ROOT),
        WriteTool(cwd=ROOT),
        PatchTool(cwd=ROOT),
        BashTool(cwd=ROOT, timeout=20),
        StubRegisterProduct(),
    ):
        tools.register(tool)
    return tools


def build_loop(bus: EventBus, tools: ToolRegistry | None = None) -> AgentLoop:
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    return AgentLoop(
        bus,
        OpenAICompatProvider(config),
        tools or registry(),
        config,
        workspace_root=ROOT,
        policy=PermissionPolicy(workspace_root=ROOT),
    )


async def wait_status(part: Part, wanted: ToolStatus, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if part.tool_status is wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"等待 {wanted} 超时：{part.tool_status} / {part.tool_output} / {part.permission}"
    )


async def execute(
    loop: AgentLoop,
    item: Session,
    tool: str,
    arguments: dict[str, Any],
    *,
    task: bool = False,
    once: bool = False,
    deny: bool = False,
) -> Part:
    message = item.add_message(Message(role="assistant", session_id=item.id))
    part = Part(type=PartType.TOOL, tool_name=tool, tool_input=dict(arguments))
    message.add_part(part)
    running = asyncio.create_task(loop._execute_tool_once(item, message, part))
    if task or once or deny:
        await wait_status(part, ToolStatus.AWAITING)
        if deny:
            check(loop.resolve_permission(part.id, Verdict.DENY), "拒绝交回对应请求")
        elif task:
            check(
                loop.resolve_permission(part.id, Verdict.ALLOW, task=True),
                "任务授权交回对应请求",
            )
        else:
            check(loop.resolve_permission(part.id, Verdict.ALLOW), "单次允许交回对应请求")
    await asyncio.wait_for(running, timeout=30)
    return part


# --------------------------------------------------------------------------
# T1 按角色选择的只读参考映射：实际文件、权限、展示同源
# --------------------------------------------------------------------------
def t01_role_reference_mapping() -> None:
    pocket = reference_topics("pocket", ROOT)
    names = [name for name, _d in pocket]
    check(len(names) == 9 and len(set(names)) == 9, "pocket 映射九份主题且无重复")
    check(not reference_topics("research", ROOT), "没有映射的 Research 不发布参考")
    check(
        [name for name, _description in reference_topics("prepare", ROOT)]
        == ["preparation_methods.md"],
        "PR-04B 仅为 Prepare 发布 preparation_methods.md",
    )
    check(not reference_topics("", ROOT), "空角色没有映射（不按旧会话推断）")
    pocket_files = reference_files_for("pocket", ROOT)
    check({path.name for path in pocket_files} == set(names), "实际文件与映射一致")
    check(all(path.is_file() and not path.is_symlink() for path in pocket_files), "参考文件是普通文件")
    check(not reference_files_for("research", ROOT), "research 没有可读参考文件")

    item = session("ses_ref_pocket")
    ws = workspace_for(item)
    assert ws is not None
    scope = scope_for(item, ROOT)
    check(scope.reference_names() == frozenset(names), "任务范围按角色发布同一份参考")
    permitted, _ = scope.permitted("read", {"path": "references/pocket_geometry.md"})
    check(permitted, "映射内的主题可读")
    permitted, reason = scope.permitted("read", {"path": "references/campaign_methods.md"})
    check(not permitted and "未列入" in reason, "映射外的主题拒绝读取")

    other = session("ses_ref_research", role="research")
    other_ws = workspace_for(other)
    assert other_ws is not None
    check(other_ws.reference_names() == (), "其他角色的任务工作区不发布参考")
    other_scope = scope_for(other, ROOT)
    check(
        not other_scope.permitted("read", {"path": "references/pocket_geometry.md"})[0],
        "其他角色不能经同一路径读 pocket 参考",
    )
    root_item = Session(id="ses_ref_root", agent_role="principal")
    root_scope = scope_for(root_item, ROOT)
    check(root_scope.reference_names() == frozenset(), "根会话 principal 没有参考映射")


# --------------------------------------------------------------------------
# T2 register_product：审批、任务授权、目录登记与收尾
# --------------------------------------------------------------------------
async def t02_register_product_chain() -> None:
    check("register_product" in TASK_GRANT_TOOLS, "登记科研产物进入任务授权工具集合")
    check("register_product" in DEFAULT_ASK, "登记科研产物默认询问")
    item = session("ses_reg_product", role="pocket")
    ws = workspace_for(item)
    assert ws is not None
    ws.work.mkdir(parents=True, exist_ok=True)
    (ws.work / "result.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (ws.work / "table").mkdir(parents=True, exist_ok=True)
    (ws.work / "table" / "one.csv").write_text("x\n1\n", encoding="utf-8")

    directory_request = task_grant.request_for(
        item, "register_product", {"path": "table", "kind": "ligand_set", "summary": "s"}
    )
    check(directory_request is not None, "register_product 允许目录登记请求")
    check(directory_request["operation"] == "register_product", "登记操作与文件发布分开记")
    check(
        task_grant.request_for(item, "register_artifact", {"path": "table", "summary": "s"}) is None,
        "register_artifact 仍然拒绝目录目标",
    )
    check(
        task_grant.request_for(
            item, "register_product", {"path": "../outside", "kind": "k", "summary": "s"}
        )
        is None,
        "越出任务范围的目标不能获得登记授权",
    )

    bus = EventBus()
    asks: list[dict[str, Any]] = []
    bus.subscribe("permission.ask", lambda data: asks.append(dict(data)))
    loop = build_loop(bus)
    # 本单只接权限链；角色名单由 04/05 维护，这里临时放行本测试的角色名单。
    import vsagent.core.agent.execution.loop as loop_module

    original_allowed = loop_module.allowed_tools
    loop_module.allowed_tools = lambda _session, _root=None: (
        "register_product", "register_artifact", "read", "write", "patch", "bash"
    )
    try:
        await _register_product_flow(loop, asks, item)
    finally:
        loop_module.allowed_tools = original_allowed


async def _register_product_flow(loop: AgentLoop, asks: list[dict[str, Any]], item: Session) -> None:

    first = await execute(
        loop,
        item,
        "register_product",
        {"path": "result.csv", "kind": "ligand_set", "summary": "配体表", "purpose": "下游对接"},
        task=True,
    )
    check(first.tool_status is ToolStatus.COMPLETED, "任务授权后登记执行")
    check(len(asks) == 1 and asks[0]["task_scope"] is not None, "登记请求带任务范围展示")
    payload = asks[0]
    check(payload.get("validated_target") == "work/result.csv", "审批展示经核验的产物范围")
    check(
        payload.get("purpose") == "下游对接" and payload.get("kind") == "ligand_set",
        "展示用途与对象类型",
    )
    grants = [g for g in loop._task_grants.values() if g.tool == "register_product"]
    check(len(grants) == 1 and grants[0].operation == "register_product", "建立独立的登记操作授权")

    second = await execute(
        loop,
        item,
        "register_product",
        {"path": "table", "kind": "ligand_set", "summary": "表目录", "purpose": "下游分析"},
    )
    check(second.tool_status is ToolStatus.COMPLETED, "同一任务内目录登记复用授权")
    check(len(asks) == 1, "登记授权覆盖后续登记，不重复弹窗")

    bash = await execute(loop, item, "bash", {"command": "echo hi"})
    check(bash.tool_status is ToolStatus.AWAITING, "登记授权不放开 bash（仍需单独确认）")
    check(len(asks) == 2 and asks[1]["tool"] == "bash", "bash 单独请求")
    loop.resolve_permission(bash.id, Verdict.DENY)
    check(len(asks) == 2, "登记授权没有被解释为 bash 授权")
    denied = await execute(loop, item, "bash", {"command": "echo hi"})
    check(denied.tool_status is ToolStatus.FAILED, "拒绝后同一请求不再执行")
    check(len(asks) == 2, "拒绝后同一请求不重复弹窗")

    from vsagent.core.agent.execution.loop import closing_tools

    closed = closing_tools(item, ROOT)
    check("register_product" in closed and "bash" not in closed, "收尾只对登记开放，不放开命令")


# --------------------------------------------------------------------------
# T3 维护模式家族授权不扩大：一次登记不顺带授予 Bash
# --------------------------------------------------------------------------
async def t03_maintenance_grant_not_expanded() -> None:
    root = Session(id="ses_maint", title="维护", task_id="task_maint", campaign_revision=1)
    root.agent_role = "prepare"
    record = authorization.create(root, "register_artifact", {"path": "x.csv"})
    authorization.grant(root, record)
    check(
        record["allowed_tools"] == ["register_artifact"],
        f"家族授权只收本次被批准的工具：{record['allowed_tools']}",
    )
    check("bash" not in record["allowed_tools"], "登记批准不推导 Bash")
    check("write" not in record["allowed_tools"], "登记批准不推导写授权")
    check("register_product" not in record["allowed_tools"], "登记批准不推导另一类登记")
    allowed, reason = authorization.allows(
        record,
        root_id="ses_maint",
        task_id="task_maint",
        revision=1,
        tool="bash",
        arguments={"command": "ls"},
    )
    check(not allowed and "不在授权范围" in reason, "维护授权不覆盖 bash")

    other = Session(id="ses_maint_other", title="维护2", task_id="task_maint", campaign_revision=1)
    other.agent_role = "docking"
    other_record = authorization.create(other, "dock", {"only_ids": ["a#1"]})
    check("dock" in other_record["allowed_tools"], "其他角色的维护授权保留")


# --------------------------------------------------------------------------
# T4 脚本硬限制：可计量路径的预留、结算、并发与取消释放
# --------------------------------------------------------------------------
def t04_budget_reservation() -> None:
    root = Session(id="ses_budget", title="预算", task_id="task_budget")
    budget = FamilyBudget(root)
    budget.configure("molecules", 3)
    budget.reserve("molecules", 2, "r1", reason="批量")
    check(budget.remaining("molecules") == 1, "预占后剩余额度正确")
    try:
        budget.reserve("molecules", 2, "r2", reason="超额")
        raise AssertionError("并发预留超过额度应当被拒绝")
    except BudgetExceeded:
        CHECKS.append("并发预留不超额")
    check(budget.reserved("molecules") == 2, "被拒绝的预留不改变已占额度")
    again = budget.reserve("molecules", 2, "r1", reason="批量")
    check(again["status"] == "reserved" and budget.reserved("molecules") == 2, "同编号预留幂等")
    check(budget.settle("r1", "release", reason="cancelled"), "取消释放预留")
    check(budget.reserved("molecules") == 0 and budget.used("molecules") == 0, "释放后不记已用")
    check(budget.remaining("molecules") == 3, "释放后额度回到满额")
    budget.reserve("molecules", 3, "r3", reason="批处理")
    budget.settle("r3", "commit", actual=2, reason="2 成功 1 失败")
    check(budget.used("molecules") == 2 and budget.reserved("molecules") == 0, "按真实结果结算")

    from vsagent.core.agent.execution.runtime_metrics import RuntimeMetrics

    metrics = RuntimeMetrics(session_id="s", task_id="t", role="pocket")
    metrics.record("tool", request_id="p1", source="bash", status="completed", amount=0, unknown=True)
    event = metrics.events[-1]
    check(event.unknown is True and event.amount == 0, "不可观测的处理量记为 unknown")
    metrics.record("tool", request_id="p2", source="batch", status="completed", amount=4, unknown=False)
    check(
        metrics.events[-1].amount == 4 and metrics.events[-1].unknown is False,
        "可计量路径记录实际量",
    )


# --------------------------------------------------------------------------
# T5 授权重验：过期、撤销、后端降级与迟到结果
# --------------------------------------------------------------------------
async def t05_grant_revalidation() -> None:
    item = session("ses_reval", role="pocket")
    ws = workspace_for(item)
    assert ws is not None
    request = task_grant.request_for(item, "write", {"path": "a.txt", "content": "x"})
    assert request is not None
    grant = task_grant.create(request, hours=0.0001)
    check(task_grant.allows(grant, item, "write", {"path": "a.txt", "content": "x"})[0], "新建授权有效")
    await asyncio.sleep(0.5)
    ok, reason = task_grant.allows(grant, item, "write", {"path": "a.txt", "content": "x"})
    check(not ok and "过期" in reason, "过期后重验失败")

    fresh = task_grant.create(request)
    (ws.root / "inputs.json").write_text(
        '{"schema_version": 1, "revision": 9, "inputs": []}', encoding="utf-8"
    )
    ok, reason = task_grant.allows(fresh, item, "write", {"path": "a.txt", "content": "x"})
    check(not ok and "范围已经变化" in reason, "源版本变化后旧授权失效")
    (ws.root / "inputs.json").unlink()

    bus = EventBus()
    bus.subscribe("permission.ask", lambda data: None)
    loop = build_loop(bus)
    part = await execute(loop, item, "write", {"path": "b.txt", "content": "hello"}, task=True)
    check(part.tool_status is ToolStatus.COMPLETED, "写入任务授权建立并执行")
    loop.revoke_task_grants("cancelled")
    check(not loop._task_grants, "撤销后授权立即清空")
    again = await execute(loop, item, "write", {"path": "c.txt", "content": "world"}, once=True)
    check(again.tool_status is ToolStatus.COMPLETED, "撤销后重新请求一次批准可继续")

    slow_item = session("ses_cancel_late", role="pocket")
    workspace_for(slow_item)
    loop2 = build_loop(bus)
    loop2.bus.subscribe("permission.ask", lambda data: None)

    async def delayed_run(arguments: dict[str, Any]) -> ToolResult:
        await asyncio.sleep(0.2)
        return ToolResult(output="late", meta={"processed_count": 1})

    bash_tool = loop2.registry.get("bash")
    original = bash_tool.run
    bash_tool.run = delayed_run  # type: ignore[assignment]
    try:
        message = slow_item.add_message(Message(role="assistant", session_id=slow_item.id))
        part2 = Part(type=PartType.TOOL, tool_name="bash", tool_input={"command": "echo late"})
        message.add_part(part2)
        task = asyncio.create_task(loop2._execute_tool_once(slow_item, message, part2))
        await wait_status(part2, ToolStatus.AWAITING)
        loop2.resolve_permission(part2.id, Verdict.ALLOW)
        await asyncio.sleep(0.05)
        loop2.cancel()
        await asyncio.wait_for(task, timeout=10)
        check(part2.tool_status is ToolStatus.FAILED, "取消后迟到结果被拒绝")
        check("取消" in (part2.tool_output or ""), "迟到结果写明原因")
    finally:
        bash_tool.run = original  # type: ignore[assignment]

    # 撤销发生在执行期间：迟到结果同样拒绝
    item3 = session("ses_revoke_late", role="pocket")
    ws3 = workspace_for(item3)
    assert ws3 is not None
    loop3 = build_loop(bus)
    loop3.bus.subscribe("permission.ask", lambda data: None)

    async def slow_write(arguments: dict[str, Any]) -> ToolResult:
        await asyncio.sleep(0.2)
        return ToolResult(output="late write", meta={})

    write_tool = loop3.registry.get("write")
    original_write = write_tool.run
    write_tool.run = slow_write  # type: ignore[assignment]
    try:
        message = item3.add_message(Message(role="assistant", session_id=item3.id))
        part3 = Part(
            type=PartType.TOOL,
            tool_name="write",
            tool_input={"path": "late.txt", "content": "x"},
        )
        message.add_part(part3)
        task = asyncio.create_task(loop3._execute_tool_once(item3, message, part3))
        await wait_status(part3, ToolStatus.AWAITING)
        loop3.resolve_permission(part3.id, Verdict.ALLOW, task=True)
        await asyncio.sleep(0.05)
        loop3.revoke_task_grants("cancelled")
        await asyncio.wait_for(task, timeout=10)
        check(part3.tool_status is ToolStatus.FAILED, "撤销后迟到结果被拒绝")
        check("授权已撤销" in (part3.tool_output or "") or "失效" in (part3.tool_output or ""), "撤销后迟到结果写明原因")
    finally:
        write_tool.run = original_write  # type: ignore[assignment]


# --------------------------------------------------------------------------
# T6 无隔离降级：不能获得任务级 Bash 授权
# --------------------------------------------------------------------------
def t06_no_sandbox_downgrade() -> None:
    from vsagent.core.agent.execution import sandbox as sandbox_module

    item = session("ses_nosandbox", role="pocket")
    workspace_for(item)
    original = sandbox_module.probe
    sandbox_module.probe = lambda: SandboxCapabilities(reason="测试：无隔离后端")
    try:
        check(
            task_grant.request_for(item, "bash", {"command": "echo hi"}) is None,
            "无隔离后端时不提供任务级 Bash 授权",
        )
    finally:
        sandbox_module.probe = original
    check(
        task_grant.request_for(item, "bash", {"command": "echo hi"}) is not None
        or not sandbox_module.probe().directory,
        "只有真实隔离能力覆盖时才提供 Bash 任务授权",
    )


# --------------------------------------------------------------------------
# T7 拒绝后无重复弹窗（含超时）
# --------------------------------------------------------------------------
async def t07_no_duplicate_dialog() -> None:
    item = session("ses_dialog", role="pocket")
    workspace_for(item)
    bus = EventBus()
    asks: list[dict[str, Any]] = []
    bus.subscribe("permission.ask", lambda data: asks.append(dict(data)))
    loop = build_loop(bus)
    # 本单只接权限链；角色名单由 04/05 维护，这里临时放行本测试的角色名单。
    import vsagent.core.agent.execution.loop as loop_module

    original_allowed = loop_module.allowed_tools
    loop_module.allowed_tools = lambda _session, _root=None: (
        "register_product", "register_artifact", "read", "write", "patch", "bash"
    )
    try:
        await _register_product_flow(loop, asks, item)
    finally:
        loop_module.allowed_tools = original_allowed


async def _register_product_flow(loop: AgentLoop, asks: list[dict[str, Any]], item: Session) -> None:

    denied = await execute(loop, item, "write", {"path": "d.txt", "content": "1"}, deny=True)
    check(denied.tool_status is ToolStatus.FAILED and "拒绝" in (denied.tool_output or ""), "拒绝后调用失败")
    before = len(asks)
    again = await execute(loop, item, "write", {"path": "d.txt", "content": "1"})
    check(again.tool_status is ToolStatus.FAILED, "同一请求再次调用直接拒绝")
    check(len(asks) == before, "拒绝后同一请求不重复弹窗")

    import vsagent.core.agent.execution.loop as loop_module

    old_timeout = loop_module.PERMISSION_TIMEOUT
    loop_module.PERMISSION_TIMEOUT = 0.2
    try:
        timed = await execute(loop, item, "write", {"path": "e.txt", "content": "2"})
        check(timed.tool_status is ToolStatus.FAILED, "无人答复超时按拒绝")
        count = len(asks)
        retry = await execute(loop, item, "write", {"path": "e.txt", "content": "2"})
        check(retry.tool_status is ToolStatus.FAILED and len(asks) == count, "超时后同一请求不重复弹窗")
    finally:
        loop_module.PERMISSION_TIMEOUT = old_timeout

    loop.clear_permission_denials()
    refreshed = await execute(loop, item, "write", {"path": "d.txt", "content": "1"}, once=True)
    check(refreshed.tool_status is ToolStatus.COMPLETED, "新轮重新判定后可再次批准")


# --------------------------------------------------------------------------
# T8 目录含链接 / 只读原件 / 普通文件授权不放开登记
# --------------------------------------------------------------------------
def t08_scope_links_and_originals() -> None:
    item = session("ses_scope", role="pocket")
    ws = workspace_for(item)
    assert ws is not None
    ws.outputs.mkdir(parents=True, exist_ok=True)
    outside = WORK / "outside_target"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    link = ws.work / "linked"
    if not link.exists() and not link.is_symlink():
        link.symlink_to(outside)
    scope = scope_for(item, ROOT)
    check(not scope.permitted("write", {"path": "linked/secret.txt"})[0], "链接到外部目录被拒绝")
    check(not scope.permitted("write", {"path": str(link)})[0], "链接本身被拒绝")
    check(not scope.permitted("read", {"path": str(link / "secret.txt")})[0], "读取链接被拒绝")
    check(
        not scope.permitted(
            "write",
            {"path": str(ROOT / "dist" / "rules" / "references" / "pocket_geometry.md")},
        )[0],
        "参考原件只读",
    )
    check(
        not task_grant.request_for(
            item, "register_product", {"path": "linked", "kind": "ligand_set", "summary": "s"}
        ),
        "含链接的目录不能获得登记授权",
    )
    check(
        not task_grant.request_for(
            item,
            "register_product",
            {
                "path": str(ROOT / "dist" / "rules" / "references" / "pocket_geometry.md"),
                "kind": "k",
                "summary": "s",
            },
        ),
        "只读原件不能作为登记目标",
    )
    write_request = task_grant.request_for(item, "write", {"path": "a.txt", "content": "x"})
    assert write_request is not None
    write_grant = task_grant.create(write_request)
    ok, reason = task_grant.allows(
        write_grant, item, "register_product", {"path": "a.txt", "kind": "k", "summary": "s"}
    )
    check(not ok and "不在任务授权范围" in reason, "普通写授权不能放开登记")


async def main() -> None:
    t01_role_reference_mapping()
    await t02_register_product_chain()
    await t03_maintenance_grant_not_expanded()
    t04_budget_reservation()
    await t05_grant_revalidation()
    t06_no_sandbox_downgrade()
    await t07_no_duplicate_dialog()
    t08_scope_links_and_originals()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
