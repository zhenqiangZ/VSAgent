from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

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
from vsagent.core.agent.domain.reporting import ReadReportTool, SaveReportTool  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy  # noqa: E402
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.research import reporting as reporting_store  # noqa: E402
from vsagent.core.agent.research.reporting import save_report  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.state.task import TaskTool  # noqa: E402
from vsagent.core.agent.tools import (  # noqa: E402
    BashTool,
    ReadTool,
    ToolRegistry,
    WriteTool,
)
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402

BASE = ROOT / ".probe" / "principal_entry"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def fresh(name: str) -> Path:
    work = BASE / name
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    return work


def _text_reply(text: str) -> Reply:
    return Reply(chunks=[*text_chunks(text, size=3), usage_chunk(3, 1)])


def _tool_reply(call_id: str, name: str, arguments: dict) -> Reply:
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
            usage_chunk(3, 1),
        ]
    )


def _ask(session: Session, text: str) -> None:
    message = session.add_message(Message(role="user", session_id=session.id))
    message.add_part(Part(type=PartType.TEXT, text=text))


def _tool_names(request: dict) -> list[str]:
    return [row.get("function", {}).get("name", "") for row in request.get("tools") or []]


def _tool_parts(message: Message) -> list[Part]:
    return [part for part in message.parts if part.type is PartType.TOOL]


class _Events:
    def __init__(self, bus: EventBus) -> None:
        self.names: list[str] = []
        bus.subscribe("*", lambda payload: self.names.append(str(payload.get("type") or "")))


def _loop(
    server: FakeModelServer,
    work: Path,
    registry: ToolRegistry,
    *,
    ledger: SessionLedger | None = None,
    policy: PermissionPolicy | None = None,
) -> tuple[AgentLoop, EventBus, _Events]:
    config = ProviderConfig(
        base_url=server.base_url, api_key="offline-fixture", model="fake-model"
    )
    bus = EventBus()
    events = _Events(bus)
    loop = AgentLoop(
        bus,
        OpenAICompatProvider(config),
        registry,
        config,
        context_window=200_000,
        workspace_root=work,
        policy=policy or PermissionPolicy(default_ask=frozenset()),
        ledger=ledger,
        validator_mode="off",
    )
    return loop, bus, events


async def _entry_authorization(server: FakeModelServer) -> None:
    work = fresh("entry_authorization")
    registry = ToolRegistry()
    registry.register(ReadTool(cwd=work))
    registry.register(TaskTool())
    registry.register(BashTool(cwd=work, timeout=10))
    loop, bus, events = _loop(server, work, registry)
    session = Session(id="ses_entry")
    _ask(session, "解释上一条回复中的限制")
    server.clear()
    server.script(_text_reply("上一条的限制是只用实验结构。"))
    message = await loop.stream_reply(session, "")
    tools = _tool_names(server.requests[0])
    check(tools == ["read", "task"], f"首轮工具与角色授权一致：{tools}")
    check(len(server.requests) == 1, "直接回答只请求一次")
    check(not _tool_parts(message), "直接回答没有工具调用")
    check(
        {"task_state", "task_id", "campaign_state", "resource_budget"}
        <= set(session.to_dict()),
        "会话保存当前格式字段",
    )


async def _direct_and_report(server: FakeModelServer) -> None:
    work = fresh("direct_report")
    reports_root = BASE / "reports"
    shutil.rmtree(reports_root, ignore_errors=True)
    root = Session(id="ses_principal_root")
    ledger = SessionLedger(
        session_id=root.id,
        snapshot_path=work / "ledger.json",
        link_current_receptor=False,
    )
    report = save_report(
        ledger,
        title="上一份报告",
        markdown="# 结论\n\n只使用实验结构。\n",
        session_id=root.id,
        family_id=root.family_id,
        role="research",
        root=reports_root,
    )
    before_entries = len(ledger.entries())
    registry = ToolRegistry()
    registry.register(ReadTool(cwd=work))
    registry.register(TaskTool())
    registry.register(ReadReportTool())
    loop, bus, events = _loop(server, work, registry, ledger=ledger)

    _ask(root, "解释上一条回复中的限制")
    server.clear()
    server.script(_text_reply("上一条的限制是只用实验结构。"))
    message = await loop.stream_reply(root, "")
    first_tools = _tool_names(server.requests[0])
    check("read_report" in first_tools, f"直接回答首轮拿到获准报告工具：{first_tools}")
    check(len(server.requests) == 1, "直接回答只做一次模型往返")
    check(not _tool_parts(message), "直接回答没有工具调用")

    _ask(root, "读取刚才保存的报告")
    server.clear()
    server.script(
        _tool_reply("read1", "read_report", {"handle": report.handle}),
        _text_reply("报告里写的是只使用实验结构。"),
    )
    message = await loop.stream_reply(root, "")
    first_tools = _tool_names(server.requests[0])
    check("read_report" in first_tools, f"读取报告首轮工具包含 read_report：{first_tools}")
    check(len(server.requests) == 2, "读报告是业务工具往返加答复，共两次请求")
    tools = _tool_parts(message)
    check(
        len(tools) == 1
        and tools[0].tool_name == "read_report"
        and tools[0].tool_status is ToolStatus.COMPLETED
        and "只使用实验结构" in (tools[0].tool_output or ""),
        f"报告内容可读取：{tools[0].tool_output if tools else '无'}",
    )
    check(len(ledger.entries()) == before_entries, "读取报告不新增登记条目")

    _ask(root, "继续解释刚才读到的限制")
    server.clear()
    server.script(_text_reply("限制是不能用预测结构替代实验结构。"))
    message = await loop.stream_reply(root, "")
    check(len(server.requests) == 1, "同一会话追问可直接回答一次")
    check(
        "read_report" in _tool_names(server.requests[0]),
        "追问首轮工具仍按当前授权过滤",
    )
    check(not _tool_parts(message), "追问不触发额外业务工具")
    check(len(ledger.entries()) == before_entries, "追问不改登记表")


async def _discussion_and_history(server: FakeModelServer) -> None:
    work = fresh("discussion")
    root = Session(id="ses_discussion_root")
    ledger = SessionLedger(
        session_id=root.id,
        snapshot_path=work / "ledger.json",
        link_current_receptor=False,
    )
    before_entries = len(ledger.entries())
    marker = work / "should_not_exist.txt"
    registry = ToolRegistry()
    registry.register(ReadTool(cwd=work))
    registry.register(WriteTool(cwd=work))
    registry.register(TaskTool())
    registry.register(BashTool(cwd=work, timeout=10))
    loop, bus, events = _loop(server, work, registry, ledger=ledger)

    _ask(root, "只讨论方案，不运行")
    server.clear()
    server.script(_text_reply("方案如下：先确认口袋范围，再决定是否对接。"))
    message = await loop.stream_reply(root, "")
    tools = _tool_names(server.requests[0])
    check(
        {"read", "write", "task"} <= set(tools) and "bash" not in tools,
        f"讨论轮按当前角色展示工具：{tools}",
    )
    check(len(server.requests) == 1, "讨论方案只请求一次")
    check(not _tool_parts(message), "讨论方案没有实际工具动作")
    check(len(ledger.entries()) == before_entries, "讨论方案不写登记表")
    check(not marker.exists(), "讨论方案没有产生文件")
    check(
        {"task_state", "task_id", "campaign_state"} <= set(root.to_dict()),
        "会话保存的字段只属于当前格式",
    )


async def _restricted_role(server: FakeModelServer) -> None:
    work = fresh("restricted_role")
    root = Session(id="ses_research_only", agent_role="research")
    ledger = SessionLedger(
        session_id=root.id,
        snapshot_path=work / "ledger.json",
        link_current_receptor=False,
    )
    before_entries = len(ledger.entries())
    marker = work / "unauthorized.txt"
    registry = ToolRegistry()
    registry.register(ReadTool(cwd=work))
    registry.register(BashTool(cwd=work, timeout=10))
    registry.register(SaveReportTool())
    registry.register(ReadReportTool())
    loop, bus, events = _loop(server, work, registry, ledger=ledger)

    _ask(root, "做一次调研")
    server.clear()
    server.script(_text_reply("先读现有材料。"))
    await loop.stream_reply(root, "")
    tools = _tool_names(server.requests[0])
    visible = {row["function"]["name"] for row in loop.tool_specs(root)}
    check("bash" not in tools and "read" not in tools, f"受限角色看不到越权工具：{tools}")
    check({"save_report", "read_report"} <= visible, f"受限角色保留获准工具：{sorted(visible)}")

    _ask(root, "运行 bash 写文件")
    server.clear()
    server.script(
        _tool_reply("bash1", "bash", {"command": f"touch {marker.name}"}),
        _text_reply("这个角色没有 bash。"),
    )
    message = await loop.stream_reply(root, "")
    parts = _tool_parts(message)
    check(
        parts
        and parts[0].tool_name == "bash"
        and parts[0].tool_status is ToolStatus.FAILED
        and "没有装配 bash" in (parts[0].tool_output or ""),
        f"执行端拒绝角色清单外工具：{parts[0].tool_output if parts else '无'}",
    )
    check(not marker.exists(), "越权 bash 没有执行")
    check(len(ledger.entries()) == before_entries, "越权调用不写登记表")


async def run(server: FakeModelServer) -> None:
    await _entry_authorization(server)
    await _direct_and_report(server)
    await _discussion_and_history(server)
    await _restricted_role(server)


def main() -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    reporting_store.report_root = lambda: BASE / "reports"
    server = FakeModelServer()
    server.start()
    try:
        asyncio.run(run(server))
    finally:
        server.stop()
    print(f"principal entry: {len(CHECKS)} checks passed")
    for label in CHECKS:
        print(f"- {label}")


if __name__ == "__main__":
    main()
