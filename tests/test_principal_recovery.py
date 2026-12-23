from __future__ import annotations

import asyncio
import shutil
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
sys.path.insert(0, str(ROOT))

from vsagent.core.agent import authorization
from vsagent.core.agent.budget import FamilyBudget
from vsagent.core.agent.execution import reports as reports_module
from vsagent.core.agent.execution.host import AgentHost
from vsagent.core.agent.execution.spawn import DispatchCampaignTool
from vsagent.core.agent.roles import agents as role_agents
from vsagent.core.agent.state.ledger import SessionLedger
from vsagent.core.agent.tools import ToolError
from vsagent.core.event_bus import EventBus
from vsagent.core.models import Message, Part, PartRole, PartType, Session, ToolStatus
from vsagent.core.session_manager import SessionManager

PROBE = ROOT / ".probe" / "rx8d01" / "recovery"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


class _Loop:
    context_window = 128_000
    last_exit_reason = None

    def __init__(self, ledger: Any, executions: list[str]) -> None:
        self.ledger = ledger
        self.executions = executions
        self.cancelled = False

    def tool_specs(self, session: Session) -> list[Any]:
        return []

    async def stream_reply(self, session: Session, prompt: str) -> None:
        self.executions.append(session.id)
        if "模拟失败" in prompt:
            raise RuntimeError("模拟子任务失败")
        message = Message(role="assistant", session_id=session.id)
        message.add_part(Part(
            type=PartType.TOOL, tool_name="detect_pockets",
            tool_status=ToolStatus.COMPLETED, tool_output="登记为 artifact#1",
        ))
        message.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text="结论：已完成，见 https://example.org/result"))
        session.add_message(message)

    def cancel(self) -> None:
        self.cancelled = True


def _host(manager: SessionManager, work: Path, executions: list[str]) -> AgentHost:
    return AgentHost(
        manager, lambda session, ledger: _Loop(ledger, executions), EventBus(), work
    )


async def _call(host: AgentHost, root: Session, invocation: str, *, task: str = "找出受体上的候选口袋"):
    return await DispatchCampaignTool().execute(
        {"agent": "pocket", "task": task, "inputs": {}},
        session=root, spawner=host, context=host.ledger_for(root), invocation=invocation,
    )


async def _close(host: AgentHost) -> None:
    tasks = list(host._tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await host._live_writer.flush()
    host.shutdown()


def _reload(path: Path):
    manager = SessionManager(path)
    return manager, manager.load_from_toml()


async def main() -> None:
    shutil.rmtree(PROBE, ignore_errors=True)
    PROBE.mkdir(parents=True)
    reports_module.report_root = lambda: PROBE / "reports"

    work = PROBE / "basic"
    work.mkdir(parents=True, exist_ok=True)
    path = work / "state.toml"
    manager = SessionManager(path)
    executions: list[str] = []
    host = _host(manager, work, executions)
    root = manager.new_session("恢复根")
    root.task_state.apply(goal="当前目标", add_constraints=["只使用给定结构"])
    attachment = work / "note.txt"
    attachment.write_text("当前附件内容", encoding="utf-8")
    user = root.add_message(Message(role="user", session_id=root.id))
    user.add_part(Part(type=PartType.TEXT, text="请处理附件"))
    user.add_part(Part(type=PartType.FILE, text="note.txt", file_path=str(attachment)))
    root.resource_budget = {"limits": {"task_runs": 2}}
    manager.save_to_toml()
    await _close(host)

    manager, loaded = _reload(path)
    check(loaded, "当前格式会话可以重新载入")
    restored = manager.get_session(root.id)
    check(restored is not None, "重开后找回归属会话")
    check(
        restored.task_state.goal == "当前目标"
        and restored.task_state.constraints == ["只使用给定结构"],
        "重开保留目标与当前限制",
    )
    file_parts = [part for part in restored.messages[0].parts if part.type is PartType.FILE]
    check(
        len(file_parts) == 1 and file_parts[0].file_path == str(attachment)
        and file_parts[0].text == "note.txt",
        "重开保留当前附件引用",
    )

    host = _host(manager, work, executions)
    first = await _call(host, restored, "root/msg_0001/prt_0001")
    check(not first.failed, f"重开后能完成委派：{first.output}")
    children = host.children_of(restored.id)
    check(len(children) == 1, "一次委派产生一个子会话")
    child = children[0]
    check(len(executions) == 1, f"实际执行一次：{executions}")
    check(
        child.invocation_id == "root/msg_0001/prt_0001"
        and child.task_id == first.meta.get("task_id")
        and child.logical_task_id == first.meta.get("logical_task_id"),
        "子会话保留调用标识、运行号与逻辑号",
    )
    check(bool(child.report_ref) and Path(child.report_ref).is_file(), "子会话结果文件可读")
    snapshot = FamilyBudget(restored).snapshot()
    check(
        snapshot["used"].get("task_runs") == 1 and snapshot["reserved"].get("task_runs", 0) == 0,
        f"重开后预算只扣一次：{snapshot}",
    )
    check(
        role_agents.allowed_tools(child)
        == (*role_agents.role_tools("pocket"), "finish_task"),
        "重开后子会话仍按真实角色过滤工具，并保留结束声明口",
    )
    manager.save_to_toml()

    manager, loaded = _reload(path)
    check(loaded, "执行后状态可以再次载入")
    restored = manager.get_session(root.id)
    restored_child = manager.get_session(child.id)
    check(restored is not None and restored_child is not None, "根会话与子会话都能找回")
    check(
        restored_child.task_id == child.task_id
        and restored_child.invocation_id == child.invocation_id
        and restored_child.logical_task_id == child.logical_task_id,
        "执行身份随当前格式保存",
    )
    check(restored.resource_budget.get("used", {}).get("task_runs") == 1, "重开不重置已用额度")
    host = _host(manager, work, executions)
    replay = await _call(host, restored, "root/msg_0001/prt_0001")
    check(
        not replay.failed and replay.meta.get("reused") is True
        and replay.meta.get("task_id") == child.task_id,
        f"同一调用重开恢复复用原运行：{replay.output}",
    )
    check(
        len(executions) == 1 and len(host.children_of(restored.id)) == 1,
        "同一调用恢复没有再次执行或新建子会话",
    )
    check(FamilyBudget(restored).snapshot()["used"].get("task_runs") == 1, "恢复不重复扣费")
    followup = restored.add_message(Message(role="user", session_id=restored.id))
    followup.add_part(Part(type=PartType.TEXT, text="继续说明刚才的结论"))
    manager.save_to_toml()
    await _close(host)

    manager, loaded = _reload(path)
    restored = manager.get_session(root.id)
    check(
        loaded and restored is not None
        and restored.messages[-1].parts[0].text == "继续说明刚才的结论"
        and len([p for p in restored.messages[0].parts if p.type is PartType.FILE]) == 1,
        "追问后再次保存与载入保留消息、限制与附件",
    )
    host = _host(manager, work, executions)
    second = await _call(host, restored, "root/msg_0002/prt_0002")
    check(
        not second.failed and second.meta.get("task_id") != child.task_id,
        f"两次独立相同请求运行号不同：{second.meta.get('task_id')}",
    )
    check(second.meta.get("logical_task_id") == child.logical_task_id, "两次独立相同请求逻辑号相同")
    check(len(executions) == 2, f"第二次独立请求执行一次：{executions}")
    check(FamilyBudget(restored).snapshot()["used"].get("task_runs") == 2, "第二份额度正常累计")
    exhausted = await _call(host, restored, "root/msg_0003/prt_0003")
    check(exhausted.failed and "剩余工作" in exhausted.output, f"预算耗尽在执行前拒绝：{exhausted.output}")
    check(len(host.children_of(restored.id)) == 2, "预算拒绝没有新建子会话")

    restored.task_id = "task_recovery"
    restored.campaign_revision = 2
    record = authorization.create(restored, "dock", {"limit": 2}, tools=("dock",), hours=1)
    authorization.grant(restored, record)
    manager.save_to_toml()
    manager, loaded = _reload(path)
    restored = manager.get_session(root.id)
    check(loaded and len(authorization.active(restored)) == 1, "重开后有效授权仍可读")
    record = authorization.active(restored)[0]
    ok, reason = authorization.allows(
        record, root_id=restored.family_id, task_id="task_recovery", revision=2,
        tool="dock", arguments={"limit": 2},
    )
    check(ok, f"授权范围内放行：{reason}")
    for kwargs, needle in (
        ({"revision": 3}, "版本"),
        ({"task_id": "task_other"}, "另一项任务"),
        ({"tool": "bash"}, "不在授权范围"),
        ({"root_id": "other_root"}, "同一个根会话"),
        ({"arguments": {"limit": 5}}, "超过授权"),
    ):
        payload = {"root_id": restored.family_id, "task_id": "task_recovery", "revision": 2,
                   "tool": "dock", "arguments": {"limit": 2}, **kwargs}
        ok, reason = authorization.allows(record, **payload)
        check(not ok and needle in reason, f"授权边界拒绝（{needle}）：{reason}")
    future = time.time() + 2 * 3600
    ok, reason = authorization.allows(
        record, root_id=restored.family_id, task_id="task_recovery", revision=2,
        tool="dock", arguments={"limit": 2}, now=future,
    )
    check(not ok and "过期" in reason, f"授权过期后拒绝：{reason}")
    check(authorization.revoke(restored, record["authorization_id"]), "撤权成功")
    ok, reason = authorization.allows(
        record, root_id=restored.family_id, task_id="task_recovery", revision=2,
        tool="dock", arguments={"limit": 2},
    )
    check(not ok and "撤销" in reason, f"撤权后同一记录作废：{reason}")
    await _close(host)

    fail_work = PROBE / "failure"
    fail_work.mkdir(parents=True, exist_ok=True)
    fail_path = fail_work / "state.toml"
    manager = SessionManager(fail_path)
    executions = []
    host = _host(manager, fail_work, executions)
    fail_root = manager.new_session("失败恢复")
    fail_root.resource_budget = {"limits": {"task_runs": 2}}
    failed = await _call(host, fail_root, "root/fail/prt_0001", task="模拟失败")
    failed_child = host.children_of(fail_root.id)[0]
    check(failed.failed and failed_child.status == "failed", "失败分支留下失败状态")
    manager.save_to_toml()
    await _close(host)
    manager, loaded = _reload(fail_path)
    fail_root = manager.get_session(fail_root.id)
    failed_child = manager.get_session(failed_child.id)
    check(loaded and failed_child is not None and failed_child.status == "failed", "重开后失败状态仍可查")
    host = _host(manager, fail_work, executions)
    retry = await _call(host, fail_root, "root/fail/prt_0001", task="模拟失败")
    check(
        retry.failed and len(host.children_of(fail_root.id)) == 1 and len(executions) == 1,
        "失败调用重开恢复不自动补发",
    )
    check(retry.meta.get("task_id") == failed_child.task_id, "失败恢复保持原运行编号")

    other = SessionLedger(
        session_id="ses_other_family",
        snapshot_path=PROBE / "other_ledger.json",
        link_current_receptor=False,
    )
    other.add("receptor", path=fail_work / "other.pdb", summary="别的家族受体")
    try:
        await DispatchCampaignTool().execute(
            {"agent": "pocket", "task": "找口袋", "inputs": {"receptor": "receptor#1"}},
            session=fail_root,
            spawner=host,
            context=SessionLedger(
                session_id=fail_root.family_id,
                snapshot_path=PROBE / "empty_ledger.json",
            ),
            invocation="root/fail/prt_0009",
        )
    except ToolError as error:
        check("输入引用不可用" in str(error), f"跨家族引用在执行前拒绝：{error}")
    else:
        raise AssertionError("跨家族引用应当被拒绝")
    await _close(host)


if __name__ == "__main__":
    asyncio.run(main())
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"- {label}")
