"""RT5-04：九项业务工具、独立 finish_task、脚本优先提示词与输出对账。

全部使用临时目录、合成对象与临时账本；不读取真实历史会话作为夹具。
真实模型行为不在本文件内声称通过；这里验证框架实际提供的能力与最终装配。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-04-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.coretools import build_core_tools  # noqa: E402
from vsagent.core.agent.domain.all_tools import domain_tools  # noqa: E402
from vsagent.core.agent.execution import reports, scientific_runtime, task_grant  # noqa: E402
from vsagent.core.agent.execution.dispatcher import _task_book  # noqa: E402
from vsagent.core.agent.execution.finish import FinishTaskTool  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop, closing_tools  # noqa: E402
from vsagent.core.agent.execution.runtime_metrics import RuntimeMetrics  # noqa: E402
from vsagent.core.agent.execution.turn_record import TurnRecord  # noqa: E402
from vsagent.core.agent.planning.context import TOOL_ARCHIVE_MARK  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy  # noqa: E402
from vsagent.core.agent.provider import (  # noqa: E402
    OpenAICompatProvider, ProviderConfig, ProviderEvent, ProviderEventType,
)
from vsagent.core.agent.roles import agents, catalog  # noqa: E402
from vsagent.core.agent.roles.contracts import AgentTask  # noqa: E402
from vsagent.core.agent.roles.profiles import profile  # noqa: E402
from vsagent.core.agent.roles.prompt import (  # noqa: E402
    EXECUTION_DISCIPLINE,
    PROGRAM_EXECUTION_DISCIPLINE,
    TASK_GRANT_ACTIVE_PROMPT,
    TASK_GRANT_UNAVAILABLE_PROMPT,
    agent_rules,
    estimate_tokens,
    pocket_tool_description,
    program_execution_discipline,
    stable_prefix,
    tool_output_observation,
)
from vsagent.core.agent.execution.result_projection import project_text  # noqa: E402
from vsagent.core.agent.roles import templates  # noqa: E402
from vsagent.core.agent.research.workspace import Workspace  # noqa: E402
from vsagent.core.agent.tools import (  # noqa: E402
    BashTool,
    GrepTool,
    PatchTool,
    ReadTool,
    ToolRegistry,
    WriteTool,
)
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartRole, PartType, Session, ToolStatus  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def task_session(name: str, role: str = "pocket", *, nested: bool = True, **attrs) -> Session:
    data = dict(
        id=name,
        title=name,
        parent_id="parent-rt504" if nested else "",
        depth=1 if nested else 0,
        agent_role=role,
        workspace_mode="task" if nested else "",
        task_id=f"task-{name}",
        task_attempt=1,
        invocation_id=f"inv-{name}",
    )
    data.update(attrs)
    session = Session(**data)
    message = session.add_message(Message(role="user", session_id=session.id))
    message.add_part(Part(type=PartType.TEXT, text="核对本次授权的结构记录。"))
    return session


def full_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in build_core_tools(root=ROOT, memory=None, sessions=None, bash_timeout=30):
        registry.register(tool)
    for tool in domain_tools():
        registry.register(tool)
    return registry


def make_loop(registry: ToolRegistry | None = None) -> AgentLoop:
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    return AgentLoop(
        EventBus(),
        OpenAICompatProvider(config),
        registry or full_registry(),
        config,
        context_window=200_000,
        workspace_root=ROOT,
        policy=PermissionPolicy(workspace_root=ROOT),
    )


def fake_state(ready: bool) -> scientific_runtime.RuntimeState:
    return scientific_runtime.RuntimeState(
        code="ok" if ready else scientific_runtime.RUNTIME_MISSING,
        reason="" if ready else "runtime missing",
        interpreter="/opt/vsagent/runtime/bin/python" if ready else "",
        python_version="3.12.11" if ready else "",
        verified_packages={"numpy": "1.26.4"} if ready else {},
        verified_executables=("bash",) if ready else (),
        capabilities={"directory": True, "network": True, "process": True} if ready else {},
        limits={},
        interpreter_ready=ready,
        environment_ok=ready,
        verification_status="PASS" if ready else "FAIL",
    )


def snapshot_blocks() -> dict[str, list[str]]:
    doc = (ROOT / "docs/autonomy/RT5-04.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```text\n(.*?)```", doc, re.S)
    return {"all": blocks}


def names_of(specs: list[dict]) -> list[str]:
    return [item.get("function", {}).get("name", "") for item in specs]


EXPECTED_POCKET = (
    "read", "write", "patch", "bash", "registry",
    "search_pdb", "load_structure", "define_pocket", "register_artifact",
)


async def check_v06(loop: AgentLoop, registry: ToolRegistry) -> None:
    """V06：九项业务集合、独立 finish_task 与受限上下文。"""
    from vsagent.core.agent.tools import ToolError

    check(agents.role_tools("pocket", ROOT) == EXPECTED_POCKET,
          f"Pocket 角色清单恰为九项：{agents.role_tools('pocket', ROOT)}")
    check(agents.entry("pocket", ROOT).core == "python_worker", "Pocket 使用独立 python_worker 档")
    check("python_worker" in agents.tier_names(ROOT), "独立档已装配")
    check("scientific_worker" not in agents.tier_names(ROOT), "旧 scientific_worker 档无消费者并已移除")

    nested = task_session("rt504_v06_nested")
    nested_allowed = agents.allowed_tools(nested, ROOT)
    check(nested_allowed == (*EXPECTED_POCKET, "finish_task"),
          f"嵌套子任务的业务集合加 end 协议：{nested_allowed}")
    specs = loop.tool_specs(nested)
    spec_names = names_of(specs)
    check(len(spec_names) == 10 and set(spec_names) == {*EXPECTED_POCKET, "finish_task"},
          f"最终 schema 恰为 9+1：{spec_names}")
    check("finish_task" not in agents.role_tools("pocket", ROOT),
          "finish_task 独立于业务工具，不占角色名单")
    moved = {"grep", "job", "add_evidence", "workspace", "switch_receptor"}
    check(not (moved & set(EXPECTED_POCKET)), "移出 Pocket 的五项不在九项业务集合")
    check("switch_receptor" in agents.core_tools("orchestrator", ROOT),
          "switch_receptor 保留在主控档位")

    sample = WORK / "read_sample.txt"
    sample.write_text("line one\nline two\nline three\n", encoding="utf-8")
    read_result = await ReadTool(cwd=ROOT).run({"path": str(sample), "offset": 2, "limit": 1})
    check(not read_result.failed and "line two" in read_result.output and "line one" not in read_result.output,
          "grep 移出后小文件按范围 read")

    root_pocket = task_session("rt504_v06_root", nested=False)
    check(agents.allowed_tools(root_pocket, ROOT) == EXPECTED_POCKET,
          "非嵌套 Pocket 只有九项业务工具")
    restricted = task_session("rt504_v06_unknown", role="unknown_role")
    unknown_allowed = agents.allowed_tools(restricted, ROOT)
    check(unknown_allowed == (*agents.core_tools("worker", ROOT), "finish_task"),
          "未知角色按 worker 档受限，不退回全量")
    check(not (set(unknown_allowed) & set(EXPECTED_POCKET) - {"read", "write", "patch", "bash", "registry"}),
          "受限会话不获得 Pocket 专属领域入口")

    closed = closing_tools(nested, ROOT)
    check("bash" not in closed and "register_artifact" in closed,
          "收尾阶段进一步收缩：停止新命令，保留交付登记")
    from vsagent.core.agent.execution.loop import closing_hint

    pocket_hint = closing_hint(nested)
    check(
        "register_artifact" in pocket_hint
        and "add_evidence" not in pocket_hint
        and "workspace" not in pocket_hint
        and "就用 task" not in pocket_hint
        and "finish_task" in pocket_hint,
        f"Pocket 收尾提示只提当前可用工具：{pocket_hint}",
    )
    check(loop._step_tools(nested, final_step=True) == [],
          "最终答复步骤不带工具定义")

    before = os.environ.get("VSA_TOOLSET")
    os.environ["VSA_TOOLSET"] = "full"
    try:
        check(agents.allowed_tools(nested, ROOT) is None, "full 调试模式显式不做角色过滤")
        full_specs = names_of(loop.tool_specs(nested))
        check(set(full_specs) == set(registry.names()),
              "full 只反映真实注册表，不冒充默认角色名单")
        retired = {"survey_structures", "assess_structure", "align_structures",
                   "detect_pockets", "compare_pockets"}
        check(not (retired & set(full_specs)), "已退役五项不在 full 注册")
    finally:
        if before is None:
            os.environ.pop("VSA_TOOLSET", None)
        else:
            os.environ["VSA_TOOLSET"] = before

    restricted_registry = ToolRegistry(disabled=frozenset({"bash"}))
    for tool in (ReadTool(cwd=ROOT), WriteTool(cwd=ROOT), PatchTool(cwd=ROOT),
                 BashTool(cwd=ROOT, timeout=5), GrepTool(cwd=ROOT)):
        restricted_registry.register(tool)
    restricted_loop = make_loop(restricted_registry)
    restricted_names = names_of(restricted_loop.tool_specs(nested))
    check("bash" not in restricted_names and "read" in restricted_names,
          "被禁用或禁止的工具从实发 schema 收缩")

    finish = registry.get("finish_task")
    check(finish is not None, "finish_task 独立注册")
    assert finish is not None
    root = Session(id="rt504_v06_root_only", title="root")
    try:
        await finish.run({"status": "completed", "session": root})
        raise AssertionError("finish_task 在主控也应被拒绝")
    except ToolError as error:
        check("只用于子任务" in str(error), "finish_task 拒绝主控调用")
    try:
        await finish.run({"status": "completed", "gaps": ["还缺一项"], "session": nested})
        raise AssertionError("completed 带 gaps 应失败")
    except ToolError as error:
        check("有缺口" in str(error), "finish_task 独立校验 completed 与 gaps 冲突")
    try:
        await finish.run({"status": "blocked", "session": nested})
        raise AssertionError("blocked 缺原因应失败")
    except ToolError as error:
        check("blocked_reason" in str(error), "finish_task 独立校验 blocked 原因")
    result = await finish.run({
        "status": "partial", "summary": "完成两项", "completed": ["已核对"],
        "gaps": ["缺第三份"], "session": nested,
    })
    check(not result.failed and nested.finish_declaration.get("status") == "partial",
          "finish_task 登记结构化完成程度")

    check(agents.capability("pocket", ROOT)["outputs"] == ("pocket",),
          "outputs 保留为能力声明")
    check(templates.outputs_for("pocket") == (),
          "能力声明不被解释为每次必须产出口袋")
    check(templates.outputs_for("pocket", declared=("PocketAtlas",)) == ("PocketAtlas",),
          "只有显式声明才要求正式交付物")
    check(profile("pocket").check_task(AgentTask(task_id="v06", role="pocket", objective="文字回答")) == [],
          "普通文字任务不因 outputs 声明被要求生成对象")


def _doc_block(doc: str, marker: str) -> str:
    part = doc[doc.index(marker):]
    return re.findall(r"```text\n(.*?)```", part, re.S)[0].strip()


def check_v07_and_runtime(loop: AgentLoop) -> None:
    """V07：规则源、工具说明与最终模型请求一致，角色间无污染。"""
    doc = (ROOT / "docs/autonomy/RT5-04.md").read_text(encoding="utf-8")
    check(catalog.TITLES["pocket"] == "计算结构生物学研究员", "目录标题按原文")
    check("需要计算时优先使用可用的 Python 环境、成熟库和项目公开接口"
          in catalog.NOTES["pocket"], "目录说明按原文")
    check(tuple(catalog.DUTIES["pocket"]) == (
        "获取、核实和整理本次授权的结构资料",
        "按任务范围处理结构、口袋和局部环境的分析与比较",
        "自主设计可复核的程序，核对必要的假设和结果",
        "交付可以直接引用的结论、必要数据与获准登记的成果",
    ), "目录工作说明按原文")
    check("".join(catalog.WHEN["pocket"]) ==
          "研究对象明确且问题涉及结构、口袋或相关数据的处理与解释时，可直接交给 Pocket。"
          "缺少数据库编号或同名专用工具不单独构成阻塞。", "WHEN.pocket 按原文")
    check(catalog.WHEN["research"].startswith("需要核实对象身份、功能、疾病、文献或其他背景证据时使用 Research。"),
          "WHEN.research 按原文")

    pocket_block = _doc_block(doc, "**dist/rules/agents/pocket.md。**")
    pocket_rule = (ROOT / "dist/rules/agents/pocket.md").read_text(encoding="utf-8")
    check(pocket_rule.startswith(pocket_block), "Pocket 工作规则由原文替换")
    check(pocket_rule.count("## 专业边界与质量规则（保留）") == 1,
          "Pocket 保留一份专业证据与质量规则")
    check((ROOT / "dist/rules/stages/pocket_analysis.md").read_text(encoding="utf-8").strip()
          == _doc_block(doc, "**dist/rules/stages/pocket_analysis.md**"), "pocket_analysis 阶段规则按原文")
    check((ROOT / "dist/rules/stages/structure_discovery.md").read_text(encoding="utf-8").strip()
          == _doc_block(doc, "**dist/rules/stages/structure_discovery.md**"), "structure_discovery 阶段规则按原文")

    principal_text = (ROOT / "dist/rules/agents/principal.md").read_text(encoding="utf-8")
    for paragraph in _doc_block(doc, "**dist/rules/agents/principal.md。**").split("\n\n"):
        check(paragraph.strip() in principal_text, f"主控替换段存在：{paragraph[:16]}")
    rt501 = (ROOT / "docs/autonomy/RT5-01.md").read_text(encoding="utf-8")
    input_contract = _doc_block(rt501, "### 产品原文 A · 主控输入委派规则")
    for paragraph in input_contract.split("\n\n"):
        check(principal_text.count(paragraph.strip()) == 1,
              f"01 输入契约保留一次：{paragraph[:14]}")

    check(
        all(
            marker in templates.DELEGATION_TEMPLATE
            for marker in (
                "用户原话", "用户明确要求", "必要前提", "可推断要求",
                "可选扩展（仅在影响主问题时考虑）", "需要交付的结果",
            )
        )
        and "{deliverables}" not in templates.DELEGATION_TEMPLATE,
        "委派模板按 RT5-S06 需求来源分区（替代 RT5-04 原文快照）",
    )
    rendered = templates.delegation_prompt(goal="核对", confirmed_context="receptor#1")
    check("已确认的事实\nreceptor#1" in rendered and "用户明确要求" not in rendered,
          "空白可选项省略且结构化输入附加")
    check("用户期望的交付" not in rendered and "请在现有权限内自主选择方法" not in rendered,
          "旧模板别名不再出现")
    dispatched = _task_book(
        AgentTask(
            task_id="rt504_v07", role="pocket", objective="核对三份记录",
            background="用户指定保留列序", input_refs={"table_a": "artifact#1"},
            input_specs={"table_a": {"description": "合成表", "assets": ["source"], "required": True}},
            constraints=("不要改动原对象",), required_outputs=("artifact#2",),
        ),
        profile("pocket"),
    )
    check("已确认的事实\n- table_a：artifact#1" in dispatched
          and "说明：合成表" in dispatched and "必要性：必需" in dispatched,
          "实际委派参数含已确认输入与结构化资源清单")
    check("指定方法、限制和排除项\n不要改动原对象" in dispatched, "实际委派参数含排除项")
    check("需要交付的结果\nartifact#2" in dispatched, "实际委派参数含交付目标")
    check("必须先用" not in dispatched and "固定工具顺序" not in dispatched,
          "委派模板不强制工具顺序")

    program_blocks = re.findall(
        r"```text\n(.*?)```",
        doc[doc.index("### 6.3 PROGRAM_EXECUTION_DISCIPLINE"):doc.index("### 6.4")],
        re.S,
    )
    check(len(program_blocks) == 4 and PROGRAM_EXECUTION_DISCIPLINE == tuple(program_blocks),
          "四段程序执行纪律按原文分块")
    check(program_execution_discipline("pocket", bash_available=False, python_available=False) == "",
          "无可用能力时不注入程序纪律")
    check(
        PROGRAM_EXECUTION_DISCIPLINE[0]
        in program_execution_discipline("prepare", bash_available=True, python_available=True),
        "Prepare 具备 Python 与 Bash 时也注入脚本优先纪律",
    )
    check(
        PROGRAM_EXECUTION_DISCIPLINE[0]
        not in program_execution_discipline("prepare", bash_available=True, python_available=False),
        "Prepare 没有可用 Python 时不注入脚本优先纪律",
    )

    tool_block = _doc_block(doc, "**A/tools.py 或角色 schema 装配处。**")
    tool_parts = [part.strip() for part in tool_block.split("\n\n") if part.strip()]
    for part in tool_parts:
        name, _, body = part.partition("\n")
        check(pocket_tool_description("pocket", name) == body.strip(), f"Pocket 专属工具说明：{name}")
        check(pocket_tool_description("research", name) is None, f"其他角色不使用 Pocket 副本：{name}")

    pocket = task_session("rt504_v07_pocket")
    pocket.input_refs = {"subject": "receptor#1"}
    pocket.input_specs = {"subject": {"description": "合成对象", "assets": ["source"], "required": True}}
    pocket.required_outputs = ["results.csv"]
    original_state = scientific_runtime.runtime_state
    try:
        scientific_runtime.runtime_state = lambda _workspace: fake_state(True)
        prefix = stable_prefix(Workspace(pocket.id, root=ROOT), pocket)
        context = loop._assemble(pocket, prefix, with_tools=True, steps_left=6)
        joined = "\n".join(str(item.get("content") or "") for item in context.messages)
        check(joined.count(agent_rules(ROOT, "pocket")) == 1, "Pocket 规则在最终消息出现一次")
        check(agent_rules(ROOT, "principal") not in joined, "主控规则不污染 Pocket")
        check(joined.count(EXECUTION_DISCIPLINE) == 1, "通用执行纪律只注入一次")
        check(joined.count(TASK_GRANT_UNAVAILABLE_PROMPT) == 1
              and TASK_GRANT_ACTIVE_PROMPT not in joined, "无授权时注入未覆盖提示")
        for index, block in enumerate(program_blocks):
            check(joined.count(block.strip()) == 1, f"程序纪律第 {index + 1} 段按能力注入一次")
        check("本次可用 Python　/opt/vsagent/runtime/bin/python" in joined, "最终消息报告已核验解释器")
        check("{" not in joined and "}" not in joined, "最终消息无未替换变量")
        ref_doc = (ROOT / "docs/autonomy/RT5-03.md").read_text(encoding="utf-8")
        ref_head = _doc_block(ref_doc, "### 按需参考原文 · dist/rules/references/structure_computing.md")[:30]
        ref_body = (ROOT / "dist/rules/references/structure_computing.md").read_text(encoding="utf-8")
        check(ref_head in ref_body, "03 参考正文仍在参考文件")
        check(ref_head not in joined, "参考正文不自动进入最终消息")

        specs = loop.tool_specs(pocket)
        descriptions = {item["function"]["name"]: item["function"]["description"] for item in specs}
        for name in ("bash", "write", "patch", "read"):
            wanted = pocket_tool_description("pocket", name) or ""
            check(descriptions[name].startswith(wanted), f"{name} 使用 Pocket 专属说明")
            check("当没有专用工具可用时" not in descriptions[name], f"{name} 不保留工具优先旧文案")
        check(descriptions["bash"].split(" 本任务可读")[0] == pocket_tool_description("pocket", "bash"),
              "Pocket bash 说明原文未被改写")
        raw_spec = next(item for item in loop.registry.specs() if item["function"]["name"] == "bash")
        param_spec = next(item for item in specs if item["function"]["name"] == "bash")
        check(param_spec["function"]["parameters"] == raw_spec["function"]["parameters"],
              "专属副本不改变参数校验")
        other = Session(id="rt504_v07_other", depth=1, parent_id="p", agent_role="")
        other_specs = {item["function"]["name"]: item["function"]["description"] for item in loop.tool_specs(other)}
        check("可按任务直接选择获准的方法" in other_specs["bash"], "其他角色仍使用全局 Bash 说明")

        # 授权生效与撤销会改变最终提示。
        request = task_grant.request_for(pocket, "write", {"path": "out.txt", "content": "x"})
        check(request is not None, "任务授权请求可用")
        if request is not None:
            grant = task_grant.create(request)
            loop._task_grants[task_grant.key(pocket, "write")] = grant
            active = loop._assemble(pocket, prefix, with_tools=True, steps_left=6)
            active_text = "\n".join(str(item.get("content") or "") for item in active.messages)
            check(active_text.count(TASK_GRANT_ACTIVE_PROMPT) == 1
                  and TASK_GRANT_UNAVAILABLE_PROMPT not in active_text,
                  "授权生效后替换为已覆盖提示")
            loop.remove_task_grants()
            revoked = loop._assemble(pocket, prefix, with_tools=True, steps_left=6)
            revoked_text = "\n".join(str(item.get("content") or "") for item in revoked.messages)
            check(TASK_GRANT_UNAVAILABLE_PROMPT in revoked_text, "授权撤销后恢复未覆盖提示")

        # 环境降级后不再声称可用解释器，也不再注入编程纪律第 1 段。
        scientific_runtime.runtime_state = lambda _workspace: fake_state(False)
        degraded = loop._assemble(pocket, prefix, with_tools=True, steps_left=6)
        degraded_text = "\n".join(str(item.get("content") or "") for item in degraded.messages)
        check("本次可用 Python　不可用" in degraded_text, "解释器不可用时如实显示不可用")
        check(program_blocks[0].strip() not in degraded_text, "解释器不可用时隐藏编程纪律第 1 段")
        check("已就绪" not in degraded_text, "环境降级不声称已就绪")
    finally:
        scientific_runtime.runtime_state = original_state
        loop._task_grants.clear()

    research = task_session("rt504_v07_research", role="research")
    research_context = loop._assemble(
        research, stable_prefix(Workspace(research.id, root=ROOT), research), with_tools=True, steps_left=4
    )
    research_text = "\n".join(str(item.get("content") or "") for item in research_context.messages)
    check(agent_rules(ROOT, "pocket") not in research_text, "Pocket 规则不污染其他角色")
    check(program_blocks[0].strip() not in research_text, "编程纪律仅用于具备能力的 Pocket")

    cancelled = make_loop()
    cancelled.cancel()
    check(cancelled.cancelled and cancelled._task_prompt(pocket) == "",
          "取消后不再注入任何任务授权提示")


async def check_v11_r09_output_accounting(loop: AgentLoop) -> None:
    """V11 / R09：唯一输出、累计注入、重放份额与未知量分开。"""
    raw = "\n".join(f"row {i:03d}, value={i}, result=ok" for i in range(240))
    check(len(raw) > 4000, "合成输出超过模型上限")
    session = task_session("rt504_v11")
    message = session.add_message(Message(role="assistant", session_id=session.id))
    part = Part(
        id="call-long",
        type=PartType.TOOL,
        tool_name="read",
        tool_status=ToolStatus.COMPLETED,
        tool_output=raw,
        tool_meta={
            "observed_chars": len(raw) + 500,
            "truncation_reason": "bash_output_limit",
            "original_locatable": False,
        },
    )
    message.add_part(part)
    metrics = RuntimeMetrics(
        session_id=session.id, task_id="task-v11", turn_id="turn-v11",
        role="pocket", invocation_id="inv-v11", task_attempt=4,
    )
    loop.runtime_metrics = metrics
    loop._injected_tool_calls.clear()
    loop._record_tool_output_estimate(part, "read")
    loop._record_tool_output_estimate(part, "read")
    clipped_text = project_text(raw, format="text", budget=4000).text
    summary = "摘要：共 240 行，完整结果见工作目录 results.csv。"
    check(len(clipped_text) < len(raw), "第二次注入前文本已被压缩")
    for number, content in enumerate((raw, clipped_text, summary), 1):
        loop._record_request_injection(
            session,
            f"req-v11-{number}",
            [{"role": "tool", "tool_call_id": part.id, "content": content}],
            attempt=0,
        )
    injected = [event for event in metrics.events if event.kind == "tool_output_injected"]
    check(len(injected) == 3, "三次请求分别记录注入")
    check(all(event.invocation_id == "inv-v11" and event.part_id == part.id and event.task_attempt == 4
              for event in injected), "注入事件关联 invocation、part 与 attempt")
    check([event.status for event in injected] == ["verbatim", "clipped", "clipped"],
          f"完整、裁剪、摘要状态可区分：{[e.status for e in injected]}")
    check([event.reused for event in injected] == [False, True, True], "重复使用单独标记")
    check(len({event.request_id for event in injected}) == 3, "每次请求都有独立 request_id")
    totals = metrics.output_accounting()["totals"]
    check(totals["raw_events"] == 1 and totals["raw_amount"] == estimate_tokens(raw),
          "唯一输出只记一次原始量")
    check(totals["injected_events"] == 3
          and totals["injected_amount"] == sum(estimate_tokens(c) for c in (raw, clipped_text, summary)),
          "累计注入与三次请求可对账")
    check(all(event.observed_chars == len(raw) + 500 for event in injected),
          "截断前可观测量保留在各次注入记录")
    check(all(event.model_tokens == event.amount for event in injected),
          "给模型前的文本估算单独记录")
    check("row 000" not in json.dumps(metrics.snapshot(), ensure_ascii=False),
          "指标不保存工具正文")

    loop._record_request_injection(
        session, "req-v11-unknown",
        [{"role": "tool", "tool_call_id": "call-missing", "content": None}],
        attempt=0,
    )
    unknown = [event for event in metrics.events
               if event.kind == "tool_output_injected" and event.request_id == "req-v11-unknown"][0]
    check(unknown.unknown and unknown.model_tokens is None and unknown.observed_chars is None,
          "未观测量标 unknown 且不写成零值估算")
    check(metrics.output_accounting()["totals"]["unknown_events"] == 1,
          "未知量与已测注入分开计数")

    metrics2 = RuntimeMetrics(
        session_id=session.id, task_id="task-r09", turn_id="turn-r09",
        role="pocket", invocation_id="inv-v11", task_attempt=4,
    )
    loop.runtime_metrics = metrics2
    loop._injected_tool_calls.clear()
    loop._record_tool_output_estimate(part, "read")
    archived = TOOL_ARCHIVE_MARK + " 旧输出；read_turn step=2"
    for number, content in enumerate((raw, clipped_text, archived), 1):
        loop._record_request_injection(
            session,
            f"req-r09-{number}",
            [{"role": "tool", "tool_call_id": part.id, "content": content}],
            attempt=0,
        )
    replay_events = [event for event in metrics2.events if event.kind == "tool_output_injected"]
    check([event.status for event in replay_events] == ["verbatim", "clipped", "archived"],
          "首次、压缩与定向重放分开标记")
    accounting = metrics2.output_accounting()["totals"]
    check(accounting["raw_events"] == 1 and accounting["raw_amount"] == estimate_tokens(raw),
          "重放不重复计入唯一输出")
    check(accounting["injected_events"] == 3 and accounting["archived_events"] == 1,
          "三轮注入与重放摘要份额分开")
    check(metrics2.counts().get("tool_output_raw") == 1, "raw 事件唯一")
    loop.turn_record = TurnRecord(turn_id="turn-r09", message_id="msg-r09", started_at=0.0, user_text="u")
    loop._record_read({
        "scope": "read path=results.csv", "version": "v1",
        "outcome": "hit", "replay": "locator", "reason": "",
    })
    read_events = [event for event in metrics2.events if event.kind == "read"]
    check(len(read_events) == 1 and read_events[0].replay == "locator",
          "重放份额单独进入读取事件")
    check(loop.turn_record.reads[-1].replay == "locator", "本轮事实保留重放类型")
    check(metrics2.output_accounting()["totals"]["injected_amount"] == accounting["injected_amount"],
          "读取重放不改写工具注入计数")

    result = await BashTool(cwd=ROOT, timeout=20).run(
        {"command": "head -c 13000 /dev/zero | tr '\\0' x"}
    )
    check(not result.failed and result.meta.get("truncated") is True,
          "Bash 长输出在生成端裁剪")
    observed = result.meta.get("observed_chars", 0)
    check(observed >= 13000 and result.meta.get("returned_chars", 0) < observed,
          "Bash 元数据记录截断前可观测量")
    check(result.meta.get("truncation_reason") == "bash_output_limit"
          and result.meta.get("original_locatable") is False,
          "Bash 截断原因与原文不可定位标记")
    bash_part = Part(
        id="call-bash", type=PartType.TOOL, tool_name="bash",
        tool_status=ToolStatus.COMPLETED, tool_output=result.output, tool_meta=dict(result.meta),
    )
    observation = tool_output_observation(bash_part)
    check(observation["observed_chars"] == observed and observation["locatable"] is False
          and "bash_output_limit" in observation["truncation_reason"],
          "prompt 侧观测字段与 Bash 元数据一致")


def check_r10_evidence(loop: AgentLoop) -> None:
    """R10：移除 Pocket 的 add_evidence 后，多来源证据仍可复核与消费。"""
    check("add_evidence" not in agents.role_tools("pocket", ROOT), "Pocket 不再带 add_evidence")
    child = task_session("rt504_r10")
    check("add_evidence" not in names_of(loop.tool_specs(child)), "Pocket 实发 schema 不含 add_evidence")

    urls = [f"https://example.org/evidence/{index}" for index in range(1, 6)]
    message = child.add_message(Message(role="assistant", session_id=child.id))
    message.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER,
                          text="五条独立来源支持这一结论。"))
    for url in urls:
        message.add_part(Part(
            type=PartType.TOOL, tool_name="read", tool_status=ToolStatus.COMPLETED,
            tool_output=f"记录来源：{url}，独立观察 {url.rsplit('/', 1)[-1]}",
        ))
    built = reports.build(child, profile("pocket"))
    evidence = built.report.evidence
    check(len(evidence) == 5, f"五条独立证据保留：{len(evidence)}")
    check({item.get("source") for item in evidence} == set(urls), "逐条保留来源地址")
    check(len({item.get("id") for item in evidence}) == 5, "五条证据编号互不混淆")
    payload = json.dumps(built.report.to_dict(), ensure_ascii=False)
    check(all(url in payload for url in urls), "主控可消费的正式报告保留全部来源")
    check("五条独立来源" in built.report.answer, "正式答复可直接引用")


async def check_trajectories(loop: AgentLoop) -> None:
    """T1、T12、T13、R12：框架能力允许直接回答、局部范围与按需重算。"""
    pocket_rule = (ROOT / "dist/rules/agents/pocket.md").read_text(encoding="utf-8")
    principal_rule = (ROOT / "dist/rules/agents/principal.md").read_text(encoding="utf-8")
    stage_rule = (ROOT / "dist/rules/stages/pocket_analysis.md").read_text(encoding="utf-8")
    check("概念问题和已有证据足够的问题可以直接回答" in pocket_rule, "T1/R12 已有证据可直接回答")
    check("局部问题保持局部范围" in pocket_rule, "T12 局部范围不被扩大")
    check("不要默认生成完整画像或额外排名" in stage_rule, "T12 不强制完整画像")
    check("先判断已有结论是否足以回答当前问题" in principal_rule, "T13 追问先复用已有结论")
    check("用户要求重新执行时，区分之前的结果和本次实际执行" in
          __import__("vsagent.core.agent.roles.prompt", fromlist=["MEMORY_DISCIPLINE"]).MEMORY_DISCIPLINE,
          "T13 明确重新执行时才重跑且区分旧结果")
    check("无需先试遍所有专用工具" in pocket_rule, "T1 不按工具清单逐步试探")
    check(templates.outputs_for("pocket") == (), "R12 追问不强制产出正式对象")

    class _TextProvider:
        def __init__(self) -> None:
            self.calls: list[dict] = []
            self.session_id = "fake"

        async def stream(self, messages, tools, reasoning_effort=""):
            self.calls.append({"messages": messages, "tools": tools})
            yield ProviderEvent(type=ProviderEventType.TEXT_DELTA, text="已有结论可以直接回答。")
            yield ProviderEvent(type=ProviderEventType.USAGE, usage={"input": 12, "output": 5})

    provider = _TextProvider()
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="fake")
    registry = ToolRegistry()
    registry.register(ReadTool(cwd=ROOT))
    registry.register(WriteTool(cwd=ROOT))
    registry.register(PatchTool(cwd=ROOT))
    registry.register(BashTool(cwd=ROOT, timeout=5))
    loop2 = AgentLoop(
        EventBus(), provider, registry, config, context_window=200_000,
        workspace_root=ROOT, policy=PermissionPolicy(workspace_root=ROOT),
    )
    session = task_session("rt504_r12_followup")
    prior = session.add_message(Message(role="assistant", session_id=session.id))
    prior.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text="上一轮已有结论：A 与 B 一致。"))
    message = await loop2.stream_reply(session, "")
    check(len(provider.calls) == 1, "已有证据的追问只发起一次模型请求")
    check(not [item for item in message.parts if item.type is PartType.TOOL],
          "已有证据的追问不强制工具或脚本")
    check(loop2.permission_metrics["requests"] == 0, "直接回答不申请权限")
    check(loop2.permission_metrics["displayed"] == 0, "直接回答不产生审批弹窗")


async def main() -> None:
    registry = full_registry()
    loop = make_loop(registry)
    await check_v06(loop, registry)
    check_v07_and_runtime(loop)
    await check_v11_r09_output_accounting(loop)
    check_r10_evidence(loop)
    await check_trajectories(loop)


if __name__ == "__main__":
    try:
        asyncio.run(main())
        print(f"通过 {len(CHECKS)} 项检查：")
        for label in CHECKS:
            print("  - " + label)
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
