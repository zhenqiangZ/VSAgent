from __future__ import annotations

import asyncio
import shutil
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import reports as reports_module
from vsagent.core.agent.execution.dispatcher import EXECUTION_BOUNDARY_PROMPT
from vsagent.core.agent.execution.host import AgentHost
from vsagent.core.agent.execution.projection import (
    Delegation,
    classify_requested_outputs,
    invocation_task_id,
)
from vsagent.core.agent.execution.spawn import DispatchCampaignTool
from vsagent.core.agent.tools import ToolError, argument_error
from vsagent.core.event_bus import EventBus
from vsagent.core.models import Message, Part, PartRole, PartType, Session, ToolStatus
from vsagent.core.session_manager import SessionManager

PROBE = ROOT / ".probe" / "rx8c01" / "delegation"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


class _Loop:
    context_window = 128_000
    last_exit_reason = None

    def __init__(self, ledger: Any = None) -> None:
        self.ledger = ledger
        self.cancelled = False

    def tool_specs(self, session: Session) -> list[Any]:
        return []

    async def stream_reply(self, session: Session, prompt: str) -> None:
        if "模拟失败" in prompt:
            raise RuntimeError("模拟子任务失败")
        message = Message(role="assistant", session_id=session.id)
        message.add_part(
            Part(
                type=PartType.TOOL,
                tool_name="detect_pockets",
                tool_status=ToolStatus.COMPLETED,
                tool_output=f"登记为 artifact#{len(session.messages) + 1}",
            )
        )
        message.add_part(
            Part(
                type=PartType.TEXT,
                role=PartRole.FINAL_ANSWER,
                text="结论：见 https://example.org/result",
            )
        )
        session.add_message(message)

    def cancel(self) -> None:
        self.cancelled = True


def _host(work: Path) -> AgentHost:
    manager = SessionManager(work / "state.toml")
    return AgentHost(manager, lambda session, ledger: _Loop(ledger), EventBus(), work)


async def _call(
    host: AgentHost,
    root: Session,
    invocation: str,
    *,
    agent: str = "pocket",
    task: str = "找出受体上的候选口袋",
    inputs: dict[str, str] | None = None,
    requested_outputs: list[str] | None = None,
):
    tool = DispatchCampaignTool()
    payload: dict[str, Any] = {
        "agent": agent,
        "task": task,
        "inputs": inputs or {},
    }
    if requested_outputs is not None:
        payload["requested_outputs"] = requested_outputs
    return await tool.execute(
        payload,
        session=root,
        spawner=host,
        context=host.ledger_for(root),
        invocation=invocation,
    )


async def _close(host: AgentHost) -> None:
    tasks = list(host._tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await host._live_writer.flush()
    host.shutdown()


async def main() -> None:
    shutil.rmtree(PROBE, ignore_errors=True)
    PROBE.mkdir(parents=True)
    reports_module.report_root = lambda: PROBE / "reports"

    # 1. 当前格式的新根会话，只传 agent/task。
    host = _host(PROBE / "basic")
    root = host.manager.new_session("根会话")
    first = await _call(host, root, "root/msg_0001/prt_0001")
    children = host.children_of(root.id)
    check(not first.failed, f"轻量委派成功：{first.output}")
    check(len(children) == 1, "只新建一个子会话")
    child = children[0]
    task_text = "\n".join(
        part.text
        for message in child.messages
        for part in message.parts
        if part.type is PartType.TEXT
    )
    check(
        EXECUTION_BOUNDARY_PROMPT in task_text,
        "派发后的子任务书带执行边界提示词",
    )
    check(
        task_text.count("执行边界（必须遵守）") == 1,
        "执行边界提示词在任务书中只出现一次",
    )
    check(child.invocation_id == "root/msg_0001/prt_0001", "子会话记下调用标识")
    check(child.task_id == invocation_task_id(child.invocation_id, "pocket"), "运行编号由调用标识生成")
    check(child.parent_task_id == "", "根会话不拿自己的会话号冒充父任务号")
    check(first.meta.get("task_id") == child.task_id, "结果带回运行编号")

    # 2. 同一调用完成后再恢复：编号不变，不重复执行、不重复预占。
    again = await _call(root=root, host=host, invocation="root/msg_0001/prt_0001")
    check(not again.failed, f"同一调用恢复成功：{again.output}")
    check(len(host.children_of(root.id)) == 1, "同一调用恢复没有新建子会话")
    check(again.meta.get("reused") is True, "结果标明复用")
    check(again.meta.get("task_id") == child.task_id, "同一调用恢复编号不变")
    check("复用已有运行" in again.output, "输出说明没有重复启动")

    # 3. 两次独立请求，内容相同：两个运行编号，各自可追溯。
    second = await _call(host, root, "root/msg_0002/prt_0002")
    kids = host.children_of(root.id)
    check(len(kids) == 2, "第二次独立调用新建第二个子会话")
    check(second.meta.get("task_id") != first.meta.get("task_id"), "两次独立请求运行编号不同")
    check(second.meta.get("logical_task_id") == first.meta.get("logical_task_id"), "内容相同则逻辑编号相同，便于对照")
    check(second.meta.get("reused") is False, "第二次独立调用不是复用")
    await _close(host)

    # 4. 未知/无权角色、空白说明、越权输入：执行前拒绝，没有子会话。
    host = _host(PROBE / "reject")
    root = host.manager.new_session("拒绝根")
    for kwargs, needle in (
        ({"agent": "nope"}, "没有这个角色"),
        ({"agent": "principal"}, "主控不向自己派发"),
        ({"task": "   "}, "非空自然语言"),
        ({"inputs": {"receptor": "receptor#999"}}, "输入引用不可用"),
    ):
        payload = {"agent": "pocket", "task": "找口袋", "inputs": {}}
        payload.update(kwargs)
        try:
            result = await DispatchCampaignTool().execute(
                payload,
                session=root,
                spawner=host,
                context=host.ledger_for(root),
                invocation="root/reject/prt_0001",
            )
        except ToolError as error:
            text = str(error)
        else:
            text = result.output if result.failed else ""
        check(needle in text, f"拒绝原因写清楚（{needle}）：{text}")
        check(not host.children_of(root.id), f"拒绝之后没有子会话（{needle}）")

    # 子 agent 不能再派发。
    child_session = Session(id="ses_child", parent_id=root.id, root_id=root.id, depth=1)
    try:
        await _call(host, child_session, "child/msg/prt_0001")
    except ToolError as error:
        check("子 agent 不能发起" in str(error), f"子会话派发被拒：{error}")
    else:
        raise AssertionError("子会话派发应当被拒")
    await _close(host)

    # 5. 同一调用在运行中、失败后都不补发。
    host = _host(PROBE / "failure")
    root = host.manager.new_session("失败根")
    failed = await _call(host, root, "root/fail/prt_0001", task="模拟失败")
    failed_children = host.children_of(root.id)
    check(failed.failed and len(failed_children) == 1, f"失败分支留下一份状态：{failed.output}")
    check(failed_children[0].status == "failed", "失败子会话状态为 failed")
    retry = await _call(root=root, host=host, invocation="root/fail/prt_0001", task="模拟失败")
    check(retry.failed, "同一失败调用恢复仍返回失败")
    check(len(host.children_of(root.id)) == 1, "失败调用没有自动补发")
    check(retry.meta.get("task_id") == failed.meta.get("task_id"), "失败调用编号不变")

    # 另一个独立请求成功，两份状态分别可查。
    ok = await _call(host, root, "root/fail/prt_0002", task="找出候选口袋")
    check(not ok.failed and len(host.children_of(root.id)) == 2, "独立成功请求另起一份执行")
    statuses = {child.task_id: child.status for child in host.children_of(root.id)}
    check(statuses.get(failed.meta["task_id"]) == "failed", "失败分支状态保留")
    check(statuses.get(ok.meta["task_id"]) == "done", "成功分支状态保留")
    await _close(host)

    # 6. 当前参数模式拒绝旧式额外参数，合法调用只按显式 agent 派发。
    host = _host(PROBE / "schema")
    root = host.manager.new_session("校验根")
    valid = await _call(host, root, "root/schema/prt_0001", agent="pocket", task="找口袋")
    check(not valid.failed, f"当前格式委派成功：{valid.output}")
    check(len(host.children_of(root.id)) == 1, "合法调用只产生一个子会话")
    for extra in ({"confirm": True}, {"roles": ["pocket"]}, {"task_patch": {}}, {"constraints": {}}):
        payload = {"agent": "pocket", "task": "找口袋", **extra}
        error = argument_error(DispatchCampaignTool.spec, payload)
        check(
            "不在允许的范围内" in error,
            f"额外参数由当前参数模式拒绝（{extra}）：{error}",
        )
    check(len(host.children_of(root.id)) == 1, "被拒参数没有产生副作用")
    await _close(host)

    # 7. 运行中的同一调用：关联现有执行，不再启动一份。
    host = _host(PROBE / "running")
    root = host.manager.new_session("运行中根")
    running = root
    task_id = invocation_task_id("root/running/prt_0001", "pocket")
    existing = host.manager.create_session(
        title="已登记运行", parent_id=running.id, root_id=running.id,
        depth=1, origin="agent", status="running",
    )
    existing.agent_role = "pocket"
    existing.task_id = task_id
    existing.logical_task_id = "task_logical:pocket"
    existing.invocation_id = "root/running/prt_0001"
    result = await _call(root=running, host=host, invocation="root/running/prt_0001")
    check(result.failed and "仍在进行" in result.output, f"运行中返回现有状态：{result.output}")
    check(len(host.children_of(running.id)) == 1, "运行中没有新建第二份")
    check(result.meta.get("task_id") == task_id, "运行中关联现有编号")
    await _close(host)

    # 8. 预算耗尽：执行端拒绝，不新建子会话。
    host = _host(PROBE / "budget")
    root = host.manager.new_session("预算根")
    root.resource_budget = {"limits": {"task_runs": 1}}
    one = await _call(host, root, "root/budget/prt_0001")
    check(not one.failed, f"第一份额度可用：{one.output}")
    two = await _call(host, root, "root/budget/prt_0002")
    check(two.failed, "第二份请求因额度被拒")
    check("剩余工作" in two.output and "预算" in two.output, f"失败说明剩余工作与预算：{two.output}")
    check(len(host.children_of(root.id)) == 1, "额度拒绝没有新建子会话")
    await _close(host)

    # 9. 带交付要求时仍能接收子会话结果，不能因接收路径缺导入而中断。
    host = _host(PROBE / "outputs")
    root = host.manager.new_session("交付根")
    result = await _call(
        host,
        root,
        "root/outputs/prt_0001",
        requested_outputs=["PocketAtlas"],
    )
    check(not result.failed, f"带交付要求时委派正常结束：{result.output}")
    check("已结束" in result.output, f"结果写明已结束：{result.output}")
    await _close(host)

    # 10. 自然语言期望说明不当作必交交付物；拼错的交付名按参数错误返回。
    required, expectations = classify_requested_outputs(
        "research",
        [
            "ResearchDossier",
            "artifact #7",
            "结构化中文调研报告：EGFR 口袋概览",
        ],
    )
    check(required == ("ResearchDossier", "artifact#7"), "正式交付名与登记句柄进入必交输出")
    check(expectations == ("结构化中文调研报告：EGFR 口袋概览",), "自然语言说明单独归类")
    direct = Delegation(
        role="research",
        objective="调研 EGFR 的口袋",
        input_refs={},
        required_outputs=("结构化中文调研报告：EGFR 口袋概览",),
    ).build(invocation_id="root/direct/prt_0001", session_id="ses_root")
    check(not direct.required_outputs, "自然语言说明不进入 required_outputs")
    check(
        "期望交付：结构化中文调研报告：EGFR 口袋概览" in direct.constraints,
        "自然语言说明并入任务约束",
    )

    host = _host(PROBE / "prose_outputs")
    root = host.manager.new_session("期望说明根")
    prose = await _call(
        host,
        root,
        "root/prose/prt_0001",
        agent="research",
        task="调研 EGFR 的口袋",
        requested_outputs=["结构化中文调研报告：EGFR 口袋概览（正构/变构/成药性）"],
    )
    check(not prose.failed, f"自然语言交付说明可正常派发：{prose.output}")
    prose_children = host.children_of(root.id)
    check(len(prose_children) == 1, "自然语言说明派发新建一个子会话")
    prose_child = prose_children[0]
    check(not prose_child.required_outputs, "子会话不把说明文字当正式交付物")
    check(
        any(
            item.startswith("期望交付：") and "EGFR 口袋概览" in item
            for item in prose_child.task_state.constraints
        ),
        "子会话约束里保留期望说明",
    )
    before_reject = len(host.children_of(root.id))
    try:
        await _call(
            host,
            root,
            "root/prose/prt_0002",
            agent="research",
            task="调研 EGFR 的口袋",
            requested_outputs=["UnknownDeliverable"],
        )
    except ToolError as error:
        check("不支持的交付物" in str(error), f"拼错的交付名明确报错：{error}")
    else:
        raise AssertionError("未知英文交付名应当报错")
    check(len(host.children_of(root.id)) == before_reject, "参数被拒后不新建子会话")
    await _close(host)


async def run_cases() -> None:
    await main()


if __name__ == "__main__":
    asyncio.run(run_cases())
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"- {label}")
