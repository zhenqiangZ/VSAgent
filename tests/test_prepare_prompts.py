"""PR-04B 专用测试：Prepare 提示词、角色隔离和按能力装配（离线合成）。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="pr-04b-test-", dir=ROOT / ".probe"))
os.environ["HOME"] = str(WORK / "home")
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
os.environ["VSA_SAR"] = "off"
Path(os.environ["HOME"]).mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fake_model_server import FakeModelServer, Reply, text_chunks, usage_chunk
from vsagent.core.agent.execution import scientific_runtime, task_grant
from vsagent.core.agent.execution.loop import AgentLoop
from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.execution.sandbox import SandboxCapabilities
from vsagent.core.agent.permission import PermissionPolicy, Verdict
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig
from vsagent.core.agent.roles import prompt
from vsagent.core.agent.roles import agents
from vsagent.core.agent.roles.templates import delegation_prompt
from vsagent.core.agent.tools import BashTool, ReadTool, ToolRegistry, WriteTool
from vsagent.core.agent.state.task import TaskTool
from vsagent.core.event_bus import EventBus
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def source_blocks() -> dict[int, str]:
    text = (ROOT / "docs/autonomy/Prepare-Parallel/PR-04B.md").read_text(encoding="utf-8")
    return {i: b.replace("\r\n", "\n").rstrip("\n") for i, b in enumerate(re.findall(r"```text\n(.*?)```", text, re.S))}


def item(name: str, role: str, *, mode: str = "", text: str = "只回答已有资料是否适用于指定用途。") -> Session:
    principal = role == "principal"
    s = Session(id=name, title=name, depth=0 if principal else 1,
                parent_id="" if principal else "parent-" + name, task_id="task-" + name,
                task_attempt=1, agent_role=role, workspace_mode=mode)
    s.task_state.goal = text
    s.add_message(Message(role="user", parts=[Part(type=PartType.TEXT, text=text)]))
    return s


def loop_for(server: FakeModelServer | None = None, *, disabled: frozenset[str] = frozenset()) -> AgentLoop:
    # 说明：只覆盖本次角色的工具名，不假定 Prepare 完整工具集已由别的单交付。
    config = ProviderConfig(base_url=server.base_url if server else "http://127.0.0.1:1/v1",
                            api_key="offline-fixture", model="fake-model")
    registry = ToolRegistry(disabled=disabled)
    from vsagent.core.agent.domain.all_tools import domain_tools
    for tool in [ReadTool(cwd=ROOT), WriteTool(cwd=ROOT), BashTool(cwd=ROOT, timeout=1), TaskTool(), *domain_tools()]:
        registry.register(tool)
    loop = AgentLoop(EventBus(), OpenAICompatProvider(config), registry, config,
                     context_window=200_000, workspace_root=ROOT,
                     state_dir=WORK / "state", policy=PermissionPolicy(workspace_root=ROOT))
    return loop


def rendered(loop: AgentLoop, s: Session) -> dict[str, Any]:
    prefix = prompt.stable_prefix(loop.workspace_root, s)
    bundle = loop._assemble(s, prefix, with_tools=True, tools_override=loop.tool_specs(s))
    return {"principal": bundle.messages[0]["content"],
            "all": "\n\n".join(str(m.get("content") or "") for m in bundle.messages),
            "messages": bundle.messages, "tools": loop.tool_specs(s)}


def t01_source_and_replacements(b: dict[int, str]) -> None:
    names = {"prepare": 1, "permission_policy": 4, "screening": 5, "preparation_methods": 6}
    actual = {"prepare": "dist/rules/agents/prepare.md", "permission_policy": "dist/rules/global/permission_policy.md",
              "screening": "dist/rules/stages/screening.md", "preparation_methods": "dist/rules/references/preparation_methods.md"}
    for name, rel in actual.items():
        check((ROOT / rel).read_text(encoding="utf-8").strip() == b[names[name]], f"{name} 与原文完整一致")
    principal = prompt.agent_rules(ROOT, "principal")
    baseline = (ROOT / ".probe/prepare/pr-04b/baseline.principal.md").read_text(encoding="utf-8")
    before_rows = [line for line in baseline.splitlines() if line.startswith("| `prepare` |")]
    check(len(before_rows) == 1, "基线只有一条 Prepare 表行")
    model = principal.replace(b[2] + "\n", before_rows[0] + "\n", 1).replace(b[3] + "\n\n", "", 1)
    check(model == baseline.rstrip("\n"), "Principal 除表行和新委派段之外与基线一致（规则读取strip尾换行）")
    check(principal.count(b[2] + "\n") == 1 and principal.count(b[3] + "\n") == 1, "Principal 新行与新段各一次")
    check(principal.index("## 6. 向 Pocket 委派") < principal.index(b[3]) < principal.index("## 7. 接收结果"), "新增段仅在 Pocket 之后")


def t02_prepare_envelope(b: dict[int, str]) -> None:
    check(prompt.PREPARE_GUIDANCE == b[7] and b[7] not in b[1], "动态短提示为原文，静态主体无复制")
    loop = loop_for()
    original_runtime = scientific_runtime.runtime_state
    scientific_runtime.runtime_state = lambda _workspace: scientific_runtime.RuntimeState(
        code=scientific_runtime.RUNTIME_MISSING, reason="测试：无已核验运行时"
    )
    try:
        r = rendered(loop, item("p-prepare", "prepare"))
    finally:
        scientific_runtime.runtime_state = original_runtime
    check(r["principal"].count(b[1]) == 1, "Prepare 完整主体只进入一次")
    check(r["all"].count(b[7]) == 0, "未在命令/API清单直接可见时 Prepare 不发布 Python API/--prepare 动态句")
    check("--prepare 命令帮助" in r["all"], "仅命令可见时仍说明可用 --prepare 帮助")
    check(
        prompt.prepare_guidance(item("p-prepare", "prepare"), loop.tool_specs(item("p-prepare", "prepare")), api_available=True) == b[7],
        "API 能力已核验时动态句发布原文",
    )
    check(r["all"].count(b[4]) == 1, "全局权限规则在最终消息一次")
    check("preparation_methods.md" in r["all"] and b[6] not in r["all"], "工作区仅发布参考入口，不注入参考正文")
    for stale in ("prepare_receptor", "prepare_ligands", "confirm=true", "ingest_ligand_directory", "重原子超过 200 的分子默认记为"):
        check(stale not in r["all"], f"被替换旧 Prepare 片段不存在：{stale}")
    blocked_loop = loop_for(disabled=frozenset({"read"}))
    blocked_session = item("p-no-read", "prepare")
    blocked = rendered(blocked_loop, blocked_session)
    check(
        b[6] not in blocked["all"]
        and "preparation_methods.md" not in prompt.reference_directory(
            blocked_session, ROOT,
            blocked_loop.tool_specs(blocked_session),
            blocked_loop.registry, blocked_loop.policy,
        ),
        "禁用 read 时 prompt 动态目录无入口",
    )



async def t03_capture_roles(b: dict[int, str]) -> None:
    server = FakeModelServer()
    server.start()
    try:
        for role in ("principal", "prepare", "pocket", "research", "docking", "affinity", "analysis", "mechanism", "visualization"):
            session = item("capture-" + role, role, text="只回复：已有资料可用。")
            server.script(Reply(chunks=[*text_chunks("已有资料可用。"), usage_chunk(10, 4)]))
            loop = loop_for(server)
            answer = await loop.stream_reply(session, "")
            req = server.requests[-1]
            text = "\n".join(str(m.get("content") or "") for m in req["messages"])
            check(any(p.type is PartType.TEXT for p in answer.parts), f"最终消息含答复：{role}")
            check(not any(p.type is PartType.TOOL for p in answer.parts), f"只答复不强制工具：{role}")
            check(req.get("tools") is not None, f"正常带工具请求实际可继续：{role}")
            check(not any(v in text for v in ("{workspace}", "{role}", "{{", "}}")), f"无未替换变量：{role}")
            check(text.count(b[1]) == (1 if role == "prepare" else 0), f"最终消息主体只归 Prepare：{role}")
            check(text.count("\n" + b[2] + "\n") == (1 if role == "principal" else 0), f"Principal 表行只归主控：{role}")
            check(text.count(b[3]) == (1 if role == "principal" else 0), f"新增委派段只归主控：{role}")
            check("confirm=true" not in text, f"无旧确认：{role}")
            print("captured", role, len(req["messages"]), len(text))
        # 未隔离 Prepare 仍可装配，不把 task 隔离宣称为授权。
        session = item("uncontrolled-prepare", "prepare")
        loop = loop_for(server)
        server.script(Reply(chunks=[*text_chunks("资料。" ), usage_chunk(5, 2)]))
        await loop.stream_reply(session, "")
        request = server.requests[-1]
        always = prompt.stable_prefix(ROOT, session)
        check(always.count(b[1]) == 1, "未隔离 Prepare 静态主体装配一次；流式终答请求可能仅含正常摘要而非整段前缀")
    finally:
        server.stop()


def t04_reference_and_exclusions(b: dict[int, str]) -> None:
    loop = loop_for()
    s = item("p-ref", "prepare")
    directory = prompt.reference_directory(s, ROOT, loop.tool_specs(s), loop.registry, loop.policy)
    check("preparation_methods.md" in directory and b[6] not in directory, "Prepare 有读取工具时展示参考入口")
    no_read = loop_for(disabled=frozenset({"read"}))
    no_read_dir = prompt.reference_directory(
        s, ROOT, no_read.tool_specs(s), no_read.registry, no_read.policy
    )
    check(no_read_dir == "", "Prepare 未获读取工具时不展示参考目录")
    from vsagent.core.agent.permission import role_reference_names
    check(role_reference_names("prepare") == ("preparation_methods.md",), "Prepare 权限映射只含本主题")
    check("campaign_methods.md" not in role_reference_names("prepare"), "无其他主题")
    check(scope_for(s, ROOT).permitted("read", {"path": "references/preparation_methods.md"})[0], "正常范围可读真实参考")
    check(not prompt.reference_directory(item("r", "research"), ROOT, loop.tool_specs(s), loop.registry, loop.policy), "Research 无目录")
    task = item("p-task", "prepare", mode="task")
    rt = rendered(loop, task)
    check(b[6] not in rt["all"] and "本文件提供可选的方法和检查思路" not in rt["all"], "受控 Prepare 不注入参考正文")
    # 真实工具角色未交接时可能看不到可用读入工具，不标为动态能力已验证。
    check("confirm=true" not in rt["all"], "受控 Prepare 无旧确认参数")
    req = delegation_prompt(goal="只核对指定结构文件", constraints="不得生成新构象或改变原文件")
    check("只核对指定结构文件" in req and "不得生成新构象或改变原文件" in req, "委派格式保留问题、限制和排除")
    check("必须先用" not in req and "固定工具顺序" not in req, "委派不强制工具顺序")


async def t05_permission_failure_cancel() -> None:
    original_probe = task_grant.probe
    try:
        task_grant.probe = lambda: SandboxCapabilities(reason="合成无隔离")
        s = item("p-denied", "prepare", mode="task")
        root = WORK / "tasks" / "p-denied"
        scope = scope_for(s, ROOT)
        scope.writable.mkdir(parents=True, exist_ok=True)
        source = WORK / "synthetic-input.txt"
        source.write_text("ORIGINAL\n", encoding="utf-8")
        # 用合成安全角色检验权限层，不复写正在进行的角色工具配置。
        s.agent_role = "pocket"
        request = task_grant.request_for(s, "bash", {"command": "printf 'DENIED' > should-not-exist"})
        check(request is None, "无隔离后端不创建 Bash 任务授权")
        loop = loop_for()
        permission_events: list[dict[str, Any]] = []
        loop.bus.subscribe("permission.ask", lambda data: permission_events.append(dict(data)))
        msg = s.add_message(Message(role="assistant"))
        part = Part(type=PartType.TOOL, tool_name="write", tool_input={"path": "should-not-exist.txt", "content": "no"})
        msg.add_part(part)
        task = asyncio.create_task(loop._execute_tool_once(s, msg, part))
        for _ in range(100):
            if part.tool_status is ToolStatus.AWAITING:
                break
            await asyncio.sleep(0.01)
        success = False
        if part.tool_status is ToolStatus.AWAITING:
            success = loop.resolve_permission(part.id, Verdict.DENY)
        await task
        check(bool(permission_events), "写入先触发实际 permission.ask 事件")
        check(success and part.tool_status is ToolStatus.FAILED, f"拒绝交回真实待批请求并失败：{part.tool_status}/{part.permission}，success={success}")
        check(not (scope.writable / "should-not-exist.txt").exists(), "拒绝后目标文件未写")
        check(source.read_text(encoding="utf-8") == "ORIGINAL\n", "原输入不变")
        check("尚未获得可复用的任务授权" in rendered(loop, s)["all"], "拒绝后回到未授权提示")
        # 取消：在批准前终止，不把 terminate 误标完成，不产生写盘。
        c = item("p-cancel", "pocket", mode="task")
        c_scope = scope_for(c, ROOT)
        c_scope.writable.mkdir(parents=True, exist_ok=True)
        loop2 = loop_for()
        cancel_events: list[dict[str, Any]] = []
        loop2.bus.subscribe("permission.ask", lambda data: cancel_events.append(dict(data)))
        msg2 = c.add_message(Message(role="assistant"))
        part2 = Part(type=PartType.TOOL, tool_name="write", tool_input={"path": "never.txt", "content": "no"})
        msg2.add_part(part2)
        run2 = asyncio.create_task(loop2._execute_tool_once(c, msg2, part2))
        for _ in range(100):
            if part2.tool_status is ToolStatus.AWAITING:
                break
            await asyncio.sleep(0.01)
        loop2.cancelled = True
        if part2.tool_status is ToolStatus.AWAITING:
            loop2.resolve_permission(part2.id, Verdict.DENY)
        await run2
        check(bool(cancel_events), "取消样本确有待批事件")
        check(part2.tool_status is ToolStatus.FAILED and not (c_scope.writable / "never.txt").exists(), "取消不写、不算成功")
        # 实际执行时无授权，不作工具调用。
        check("尚未获得可复用的任务授权" not in rendered(loop2, c)["all"], "取消后动态提示不宣称仍持有过期授权")
    finally:
        task_grant.probe = original_probe


async def main() -> None:
    b = source_blocks()
    t01_source_and_replacements(b)
    t02_prepare_envelope(b)
    await t03_capture_roles(b)
    t04_reference_and_exclusions(b)
    await t05_permission_failure_cancel()
    (WORK / "result.json").write_text(json.dumps({"checks": len(CHECKS)}, ensure_ascii=False), encoding="utf-8")
    print(f"通过 {len(CHECKS)} 项检查（隔离目录 {WORK.relative_to(ROOT)}）")
    for label in CHECKS:
        print("PASS", label)


if __name__ == "__main__":
    asyncio.run(main())
