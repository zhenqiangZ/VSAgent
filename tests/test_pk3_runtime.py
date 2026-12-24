from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.coretools import build_core_tools
from vsagent.core.agent.execution.loop import AgentLoop
from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.execution.workspace import workspaces_home
from vsagent.core.agent.permission import PermissionPolicy, PermissionRule, Verdict
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig
from vsagent.core.agent.roles import agents
from vsagent.core.agent.roles.prompt import pocket_reference_directory, stable_prefix
from vsagent.core.agent.research.workspace import Workspace
from vsagent.core.agent.tools import BashTool, GrepTool, PatchTool, ReadTool, ToolRegistry, WriteTool
from vsagent.core.event_bus import EventBus
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def pocket(name: str) -> Session:
    session = Session(id=name, agent_role="pocket", depth=1, agent_name="Build")
    session.add_message(Message(role="user", parts=[Part(type=PartType.TEXT, text="按已有资料回答")]))
    return session


def registry(root: Path, *, disabled: frozenset[str] = frozenset()) -> ToolRegistry:
    items = ToolRegistry(disabled=disabled)
    for tool in (BashTool(cwd=root, timeout=0.2), ReadTool(cwd=root), GrepTool(cwd=root), WriteTool(cwd=root), PatchTool(cwd=root)):
        items.register(tool)
    return items


def loop_for(root: Path, items: ToolRegistry, policy: PermissionPolicy) -> AgentLoop:
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    return AgentLoop(EventBus(), OpenAICompatProvider(config), items, config, workspace_root=root, policy=policy)


async def call(loop: AgentLoop, session: Session, name: str, arguments: dict) -> Part:
    message = session.add_message(Message(role="assistant"))
    part = Part(type=PartType.TOOL, tool_name=name, tool_input=arguments)
    message.add_part(part)
    await loop._execute_tool_once(session, message, part)
    return part


async def ask_then_decide(loop: AgentLoop, session: Session, name: str, arguments: dict, choice: Verdict, *, family: bool = False) -> Part:
    message = session.add_message(Message(role="assistant"))
    part = Part(type=PartType.TOOL, tool_name=name, tool_input=arguments)
    message.add_part(part)
    unsubscribe = loop.bus.subscribe("permission.ask", lambda _event: None)
    try:
        running = asyncio.create_task(loop._execute_tool_once(session, message, part))
        for _ in range(80):
            if part.tool_status is ToolStatus.AWAITING:
                break
            await asyncio.sleep(0.02)
        check(part.tool_status is ToolStatus.AWAITING, f"{name} 等待逐次确认")
        check(loop.resolve_permission(part.id, choice, family=family), f"{name} 收到本次确认")
        await running
        return part
    finally:
        unsubscribe()


async def _run() -> None:
    root = ROOT
    ref = root / "dist/rules/references/pocket_geometry.md"
    expected = ref.read_bytes()
    session = pocket("ses_pk303_default")
    tools = agents.allowed_tools(session, root)
    pocket_business = {
        "read", "write", "patch", "bash", "registry",
        "search_pdb", "load_structure", "define_pocket", "register_artifact",
    }
    check(
        len(tools) == 10
        and set(tools) == pocket_business | {"finish_task"}
        and "register_artifact" in tools,
        "默认 Pocket 九项业务工具加结束协议并保留文件登记",
    )
    principal = Session(id="ses_principal", agent_role="principal")
    check(len(agents.allowed_tools(principal, root)) == 14, "Principal 清单不变")
    research = Session(id="ses_research", depth=1, agent_role="research")
    check(len(agents.allowed_tools(research, root)) == 17 and "bash" not in agents.allowed_tools(research, root) and "finish_task" in agents.allowed_tools(research, root), "Research 清单加结束声明口")
    items = registry(root)
    policy = PermissionPolicy(workspace_root=root)
    loop = loop_for(root, items, policy)
    specs = loop.tool_specs(session)
    directory = pocket_reference_directory(session, root, specs, items, policy)
    check("pocket_geometry.md" in directory and "references/" in directory, "默认动态目录列出指定主题")
    check("空间描述与结果解释" not in directory and "空间描述与结果解释" not in stable_prefix(Workspace(session.id, root), session), "目录和前缀没有正文")
    result = await call(loop, session, "read", {"path": "references/pocket_geometry.md", "offset": 1, "limit": 3})
    check(result.tool_status is ToolStatus.COMPLETED and "空间描述与结果解释" in result.tool_output, "默认 Pocket 通过内核读到真实主题")
    check(ref.read_bytes() == expected, "读取没有修改参考原件")
    refused = await call(loop, session, "read", {"path": "references/campaign_methods.md"})
    check(refused.tool_status is ToolStatus.FAILED and "未列入" in refused.tool_output, "默认会话拒绝未列参考")
    disabled_items = registry(root, disabled=frozenset({"read"}))
    disabled_loop = loop_for(root, disabled_items, policy)
    check(not pocket_reference_directory(session, root, disabled_loop.tool_specs(session), disabled_items, policy), "禁用 read 后目录撤销")
    disabled_part = await call(disabled_loop, session, "read", {"path": "references/pocket_geometry.md"})
    check(disabled_part.tool_status is ToolStatus.FAILED, "禁用 read 后执行也拒绝")
    denied_policy = PermissionPolicy(workspace_root=root, project_rules=[PermissionRule("read", "*", Verdict.DENY, "项目拒绝")])
    denied_loop = loop_for(root, registry(root), denied_policy)
    check(not pocket_reference_directory(session, root, denied_loop.tool_specs(session), denied_loop.registry, denied_policy), "拒绝 read 后目录隐藏")
    denied_part = await call(denied_loop, session, "read", {"path": "references/pocket_geometry.md"})
    check(denied_part.tool_status is ToolStatus.FAILED, "拒绝 read 后无法读取")
    from vsagent.core.agent.roles.prompt import RULES_DIR_ENV
    outside_rules = root.parent
    saved_rules = os.environ.get(RULES_DIR_ENV)
    os.environ[RULES_DIR_ENV] = str(outside_rules)
    try:
        check(not pocket_reference_directory(session, root, loop.tool_specs(session), items, policy),
              "工作区外规则根目录不发布入口")
        blocked = await call(loop, session, "read", {"path": "references/pocket_geometry.md"})
        check(blocked.tool_status is ToolStatus.FAILED, "工作区外规则根目录也不能经别名读取")
    finally:
        if saved_rules is None:
            os.environ.pop(RULES_DIR_ENV, None)
        else:
            os.environ[RULES_DIR_ENV] = saved_rules
    check(not scope_for(session, root).permitted("read", {"path": "references/campaign_methods.md"})[0], "未列主题不能读取")
    forbidden_ref = await call(loop, session, "write", {"path": str(ref), "content": "禁止"})
    check(forbidden_ref.tool_status is ToolStatus.FAILED and ref.read_bytes() == expected, "内核拒绝参考原件写入")
    check(not scope_for(session, root).permitted("write", {"path": str(ref)})[0], "参考资料只读")
    check(not scope_for(session, root).permitted("read", {"path": str(root / "AGENTS.md")})[0], "项目无关文件不在输入范围")
    check(not scope_for(session, root).permitted("grep", {"path": str(root), "pattern": "x"})[0],
          "递归检索不能越过单文件范围")
    check(not scope_for(session, root).permitted("write", {"path": str(root / "README.md")})[0], "工作区其他文件不可写")
    check(not scope_for(session, root).permitted("write", {"path": str(root.parent / "outside.txt")})[0], "工作区外写入被拒")
    outside_part = await call(loop, session, "write", {"path": str(root.parent / "outside.txt"), "content": "禁止"})
    check(outside_part.tool_status is ToolStatus.FAILED and "仅允许" in outside_part.tool_output, "内核拒绝工作区外写入")
    scope_at_start = scope_for(session, root)
    linked = ROOT / ".probe/pk3-03/reference-link-case"
    linked.mkdir(parents=True, exist_ok=True)
    link = linked / "pocket_geometry.md"
    if not link.is_symlink():
        check(not link.exists(), "链接判据位置未被其他文件占用")
        link.symlink_to(ref)
    check(not scope_at_start.permitted("read", {"path": str(link)})[0], "链接路径不能冒充参考资料")
    stale_record = {"authorization_id": "auth#old", "root_id": session.family_id, "task_id": "", "revision": 0,
                    "allowed_tools": ["bash", "write", "switch_receptor"], "scope": {"max_runtime_hours": 24},
                    "status": "active"}
    session.authorizations.append(stale_record)
    check(loop._task_grant_decision(session, "bash", {"command": "printf hi"}) is None,
          "任务会话不继承旧家族记录")
    check(policy.check(items.get("bash"), {"command": "printf hi"}, "Plan").verdict is Verdict.DENY, "Plan 不可运行命令")
    check(policy.check(items.get("bash"), {"command": "printf hi"}, "Build").verdict is Verdict.ASK, "Build 命令仍需确认")
    plan_session = pocket("ses_pk303_plan")
    plan_session.agent_name = "Plan"
    plan_part = await call(loop, plan_session, "write", {"path": str(scope_for(plan_session, root).writable / "plan.txt"), "content": "禁止"})
    check(plan_part.tool_status is ToolStatus.FAILED and not (scope_for(plan_session, root).writable / "plan.txt").exists(), "Plan 文件写入实际拒绝")

    old = json.loads((root / ".probe/pk3-02/assembly_after.json").read_text())
    check(old["pocket"]["has_specialized_priority"] is False and old["pocket"]["has_minimal_priority"] is False, "第一阶段两句不恢复")
    scope = scope_for(session, root)
    scope.writable.mkdir(parents=True, exist_ok=True)
    check(scope.writable.is_relative_to(workspaces_home()), "输出在会话任务目录")
    other = scope_for(pocket("ses_pk303_other"), root)
    check(other.writable != scope.writable and not scope.permitted("write", {"path": str(other.writable / "program.py")})[0], "并发任务同名文件隔离")
    source = root / "tests/fixtures/assay.csv"
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    session.messages[0].parts.append(Part(type=PartType.FILE, file_path=str(source)))
    scope = scope_for(session, root)
    copied = scope.inputs[0]
    check(copied.read_bytes() == source.read_bytes(), "用户附件复制为本次只读输入")
    check(scope.permitted("read", {"path": str(copied)})[0] and not scope.permitted("write", {"path": str(copied)})[0], "真实用户附件只读")
    check(scope.permitted("grep", {"path": str(copied), "pattern": "aspirin"})[0], "单个原始输入可以检索")
    forbidden_input = await call(loop, session, "patch", {"path": str(copied), "old": "aspirin", "new": "禁止"})
    check(forbidden_input.tool_status is ToolStatus.FAILED and hashlib.sha256(source.read_bytes()).hexdigest() == source_digest, "内核拒绝原始附件修改")
    script = scope.writable / "analysis.py"
    program = "import csv,sys\nwith open(sys.argv[1], newline='', encoding='utf-8-sig') as f:\n rows=list(csv.DictReader(f))\nwith open(sys.argv[2], 'w', newline='', encoding='utf-8') as f:\n w=csv.writer(f);w.writerow(['molecule','value']);w.writerows((r['molecule'],r['amount']) for r in rows)\n"
    written = await ask_then_decide(loop, session, "write", {"path": str(script), "content": program}, Verdict.ALLOW)
    check(written.tool_status is ToolStatus.COMPLETED and script.read_text(encoding="utf-8") == program,
          "获准文件工具创建程序副本")
    first_digest = hashlib.sha256(script.read_bytes()).hexdigest()
    command = f"{sys.executable} {script} {copied} {scope.writable / 'report.csv'}"
    sandbox_command = f"python {script} {copied} {scope.writable / 'report.csv'}"
    first = await items.get("bash").run({"command": command})
    check(first.failed and first.meta["exit_code"] != 0 and "KeyError" in first.output and "amount" in first.output, "字段错误合并流可见")
    revised = program.replace("r['amount']", "r['value']")
    edit = await items.get("patch").run({"path": str(script), "old": "r['amount']", "new": "r['value']"})
    check(not edit.failed and hashlib.sha256(script.read_bytes()).hexdigest() != first_digest, "修订程序版本改变")
    second = await items.get("bash").run({"command": command})
    output = scope.writable / "report.csv"
    with output.open(newline='', encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    check(not second.failed and second.meta["exit_code"] == 0 and output.is_file(), "修订后命令与目标文件成功")
    check(first.meta["command_sha256"] == second.meta["command_sha256"] and first.meta["duration_ms"] >= 0,
          "同一命令版本、耗时与退出信息可追查")
    check(len(rows) == 4 and [row["molecule"] for row in rows] == ["aspirin", "caffeine", "ibuprofen", "not-a-number"], "输出行数与输入顺序正确")
    check("report.csv" not in second.output,
          "直接 BashTool 只报告进程状态，产物仍需循环层核验")
    check([row["value"] for row in rows] == [">10000", "120", "35.5", "n/a"], "缺失标记与原始取值保留")
    check(hashlib.sha256(source.read_bytes()).hexdigest() == source_digest, "输入摘要保持")
    observed = await ask_then_decide(loop, session, "bash", {"command": sandbox_command}, Verdict.ALLOW)
    check(observed.tool_status is ToolStatus.COMPLETED and observed.tool_meta["modified_files"] == []
          and "没有新增或修改文件" in observed.tool_output, "循环层识别相同内容的旧目标文件没有变化")
    next_version = 1
    while (scope.writable / f"new_report_pk303_{next_version}.csv").exists():
        next_version += 1
    new_target = scope.writable / f"new_report_pk303_{next_version}.csv"
    new_command = f"python {script} {copied} {new_target}"
    created = await ask_then_decide(loop, session, "bash", {"command": new_command}, Verdict.ALLOW)
    check(created.tool_status is ToolStatus.COMPLETED and new_target.name in created.tool_meta["created_files"]
          and new_target.name in created.tool_output, "循环层向模型报告本次真实新文件")
    stale = scope.writable / "stale.csv"
    if not stale.exists():
        stale.write_text("旧输出", encoding="utf-8")
    old_hash = hashlib.sha256(stale.read_bytes()).hexdigest()
    empty = await items.get("bash").run({"command": "printf ''"})
    check(not empty.failed and empty.output == "（命令没有输出）", "无输出查询不冒充产物")
    check(hashlib.sha256(stale.read_bytes()).hexdigest() == old_hash, "旧输出没有被当前命令改动")
    no_file = await items.get("bash").run({"command": "true"})
    check(not no_file.failed and not (scope.writable / "missing.csv").exists(), "零退出不证明目标文件存在")
    failure = await items.get("bash").run({"command": "printf 'error\\n' >&2; exit 7"})
    check(failure.failed and failure.meta["exit_code"] == 7 and "error" in failure.output and len(failure.meta["command_sha256"]) == 64, "非零退出、标准错误及命令摘要可见")
    large = await items.get("bash").run({"command": "printf '%13000s' x | tr ' ' y"})
    check(large.meta["truncated"] and "中间省略" in large.output, "长输出截断有提示")
    try:
        await items.get("bash").run({"command": "sleep 2"})
    except Exception as error:
        check("超过" in str(error), "超时终止并给原因")
    else:
        raise AssertionError("超时未触发")
    check(not (scope.writable / "missing.csv").exists(), "失败与超时没有生成目标文件")
    denied_write = await ask_then_decide(loop, pocket("ses_pk303_denied"), "write", {
        "path": str(scope_for(pocket("ses_pk303_denied"), root).writable / "denied.txt"), "content": "禁止"
    }, Verdict.DENY)
    check(denied_write.tool_status is ToolStatus.FAILED and not (scope_for(pocket("ses_pk303_denied"), root).writable / "denied.txt").exists(), "明确拒绝后未写文件")
    confirmation = pocket("ses_pk303_confirm")
    confirm_scope = scope_for(confirmation, root)
    approved = await ask_then_decide(loop, confirmation, "write", {
        "path": str(confirm_scope.writable / "approved.txt"), "content": "核准"
    }, Verdict.ALLOW, family=True)
    check(approved.tool_status is ToolStatus.COMPLETED and (confirm_scope.writable / "approved.txt").read_text() == "核准", "逐次批准后才写入本任务文件")
    check(not confirmation.authorizations, "Pocket 文件批准未扩成家族授权")
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print("  - " + label)


async def main() -> None:
    """Use a fresh temporary workspace root; never delete historical probe data."""
    import shutil
    import tempfile

    previous = os.environ.get("VSA_WORKSPACES_ROOT")
    temp_root = Path(tempfile.mkdtemp(prefix="pk3-runtime-", dir=ROOT / ".probe"))
    os.environ["VSA_WORKSPACES_ROOT"] = str(temp_root / "workspaces")
    try:
        await _run()
    finally:
        if previous is None:
            os.environ.pop("VSA_WORKSPACES_ROOT", None)
        else:
            os.environ["VSA_WORKSPACES_ROOT"] = previous
        shutil.rmtree(temp_root, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())

