from __future__ import annotations

import asyncio
import json
import shutil
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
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
from vsagent.core.agent.execution import reports as reports_module  # noqa: E402
from vsagent.core.agent.execution.host import AgentHost  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.spawn import DispatchCampaignTool  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy  # noqa: E402
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.tools import ToolError, ToolRegistry  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartRole, PartType, Session, ToolStatus  # noqa: E402
from vsagent.core.session_manager import SessionManager  # noqa: E402

PROBE = ROOT / ".probe" / "vsa4b"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def _text_reply(text: str) -> Reply:
    return Reply(chunks=[*text_chunks(text, size=3), usage_chunk(3, 2)])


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
            usage_chunk(3, 2),
        ]
    )


class _Loop:
    context_window = 128_000
    last_exit_reason = None

    def __init__(self, ledger: Any) -> None:
        self.ledger = ledger
        self.cancelled = False
        self.replies: list[str] = []

    def tool_specs(self, session: Session) -> list[Any]:
        return []

    async def stream_reply(self, session: Session, prompt: str) -> None:
        if session.agent_role == "research" and "阻塞" in prompt:
            raise RuntimeError("故意失败")
        text = f"结论：已处理 {session.task_id or session.id}（{session.id}）"
        message = Message(role="assistant", session_id=session.id)
        message.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text=text))
        session.add_message(message)
        self.replies.append(text)

    def cancel(self) -> None:
        self.cancelled = True


async def _close_host(host: AgentHost) -> None:
    tasks = list(host._tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await host._live_writer.flush()
    host.shutdown()


async def _minimal() -> None:
    old_root = reports_module.report_root
    report_root = PROBE / "reports_minimal"
    shutil.rmtree(report_root, ignore_errors=True)
    reports_module.report_root = lambda: report_root
    try:
        with tempfile.TemporaryDirectory(dir=PROBE) as raw:
            work = Path(raw)
            manager = SessionManager(work / "state.toml")
            loops: list[_Loop] = []

            def factory(session: Session, ledger: SessionLedger) -> _Loop:
                loop = _Loop(ledger)
                loops.append(loop)
                return loop

            host = AgentHost(manager, factory, EventBus(), work)
            root = manager.new_session("根")
            ledger = SessionLedger(
                session_id=root.family_id, snapshot_path=work / "ledger.json"
            )
            host._ledgers[root.family_id] = ledger
            tool = DispatchCampaignTool()

            first = await tool.execute(
                {"agent": "research", "task": "查一下 4HJO 的已知配体"},
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/minimal/prt_0001",
            )
            check(not first.failed, f"轻量委派完成：{first.output}")
            check(first.meta["agent"] == "research", "返回角色")
            children = host.children_of(root.id)
            check(len(children) == 1, f"只建一个子会话：{len(children)}")
            child = children[0]
            check(child.status == "done", f"子会话完成：{child.status}")
            check(child.report_ref and Path(child.report_ref).is_file(), "保存报告引用")
            check(child.parent_task_id == "", "根会话没有运行号时父任务号留空")
            check(first.meta["parent_task_id"] == "", "结果保留空父任务号")
            root_report = Path(child.report_ref).read_text(encoding="utf-8")
            check(
                str(child.id) in root_report and str(root.id) in root_report,
                "根场景报告可追溯子会话与父会话",
            )
            first_id = first.meta["logical_task_id"]
            first_run = first.meta["task_id"]

            second = await tool.execute(
                {"agent": "research", "task": "查一下 4HJO 的临床进展"},
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/minimal/prt_0002",
            )
            check(not second.failed, f"第二个问题完成：{second.output}")
            check(
                second.meta["logical_task_id"] != first_id,
                "同角色不同问题得到不同逻辑编号",
            )
            check(len(host.children_of(root.id)) == 2, "不同问题各建一个子会话")

            retry = await tool.execute(
                {"agent": "research", "task": "查一下 4HJO 的已知配体"},
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/minimal/prt_0001",
            )
            check(not retry.failed, f"重复提交完成：{retry.output}")
            check(retry.meta["reused"] is True, "相同请求复用已完成运行")
            check(retry.meta["task_id"] == first_run, "复用的是同一运行尝试")
            check(retry.meta["logical_task_id"] == first_id, "相同请求逻辑编号一致")
            check(len(host.children_of(root.id)) == 2, "重复提交没有新建子会话")
            check(
                sum(len(item.replies) for item in loops) == 2,
                f"重复提交没有重新启动模型：{sum(len(item.replies) for item in loops)}",
            )

            root.task_id = "task_parent_real"
            parented = await tool.execute(
                {"agent": "research", "task": "核对父任务关联"},
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/minimal/prt_0003",
            )
            check(not parented.failed, f"有父任务时委派完成：{parented.output}")
            parented_child = next(
                item
                for item in host.children_of(root.id)
                if item.task_id == parented.meta["task_id"]
            )
            check(
                parented_child.parent_task_id == root.task_id,
                "子会话继承真实父任务号",
            )
            check(
                parented.meta["parent_task_id"] == root.task_id,
                "结果写入真实父任务号",
            )
            parented_report = Path(parented.meta["report_ref"]).read_text(encoding="utf-8")
            check(
                root.id in parented_report
                and root.task_id in parented_report
                and parented_child.id in parented_report,
                "有父任务时报告可追溯到父会话、父任务与运行",
            )
            await _close_host(host)
    finally:
        reports_module.report_root = old_root


async def _reuse_edges() -> None:
    from dataclasses import replace

    old_root = reports_module.report_root
    report_root = PROBE / "reports_edges"
    shutil.rmtree(report_root, ignore_errors=True)
    reports_module.report_root = lambda: report_root
    try:
        with tempfile.TemporaryDirectory(dir=PROBE) as raw:
            work = Path(raw)
            manager = SessionManager(work / "state.toml")
            replies = 0

            class _CountLoop(_Loop):
                async def stream_reply(self, session: Session, prompt: str) -> None:
                    nonlocal replies
                    replies += 1
                    await super().stream_reply(session, prompt)

            host = AgentHost(
                manager, lambda session, ledger: _CountLoop(ledger), EventBus(), work
            )
            root = manager.new_session("根")
            ledger = SessionLedger(
                session_id=root.family_id, snapshot_path=work / "ledger.json"
            )
            host._ledgers[root.family_id] = ledger
            artifact = ledger.add("artifact", summary="输入表", fingerprint="v1")
            handle = str(artifact.handle)
            tool = DispatchCampaignTool()
            base_args = {
                "agent": "research",
                "task": "整理同一份靶点证据",
                "inputs": {"输入表": handle},
            }

            first = await tool.execute(
                base_args,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/reuse/prt_0001",
            )
            check(not first.failed, f"带真实输入完成：{first.output}")
            check(first.meta["reused"] is False, "首次执行不是复用")
            first_children = host.children_of(root.id)
            check(len(first_children) == 1, "首次只建一个子会话")

            same = await tool.execute(
                base_args,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/reuse/prt_0001",
            )
            check(same.meta["reused"] is True, "相同新任务可复用")
            check(len(host.children_of(root.id)) == 1, "相同新任务不新建")
            check(replies == 1, f"相同新任务不重跑：{replies}")

            extra = dict(base_args)
            extra["requested_outputs"] = ["EvidenceReport"]
            added = await tool.execute(
                extra,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/reuse/prt_0002",
            )
            check(not added.failed, f"新增交付执行完成：{added.output}")
            check(added.meta["reused"] is False, "同目标新增交付不复用")
            check(added.meta["logical_task_id"] != first.meta["logical_task_id"], "新增交付换逻辑编号")
            check(len(host.children_of(root.id)) == 2, "新增交付新建子会话")

            artifact2 = ledger.add("artifact", summary="另一份输入表", fingerprint="v1")
            other = dict(base_args)
            other["inputs"] = {"输入表": str(artifact2.handle)}
            changed = await tool.execute(
                other,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/reuse/prt_0003",
            )
            check(not changed.failed, f"换输入执行完成：{changed.output}")
            check(changed.meta["reused"] is False, "换输入不复用")
            check(changed.meta["logical_task_id"] != first.meta["logical_task_id"], "换输入换逻辑编号")

            # 同一 handle 内容版本变化：逻辑任务相同，但已完成的旧运行不得复用。
            entry = ledger.get(handle)
            ledger._entries[handle] = replace(entry, fingerprint="v2")
            before_count = len(host.children_of(root.id))
            before_replies = replies
            stale = await tool.execute(
                base_args,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/reuse/prt_0001",
            )
            check(stale.failed, "输入版本变化后同一调用不能复用旧结果")
            check(stale.meta["status"] == "input_changed", "输入版本变化给出明确状态")
            check(stale.meta["reused"] is False, "输入版本变化不标记复用")
            check(stale.meta["task_id"] == first.meta["task_id"], "旧运行号只用于定位")
            check(
                "输入" in stale.output and "不能复用" in stale.output,
                f"输入版本变化说明：{stale.output}",
            )
            check(
                len(host.children_of(root.id)) == before_count,
                "输入版本变化后没有新建子会话",
            )
            check(replies == before_replies, "输入版本变化后没有重跑")

            versioned = await tool.execute(
                base_args,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/reuse/prt_0004",
            )
            check(not versioned.failed, f"输入版本变化后重新执行：{versioned.output}")
            check(versioned.meta["reused"] is False, "输入版本变化不复用旧结果")
            check(versioned.meta["logical_task_id"] == first.meta["logical_task_id"], "同 handle 保持逻辑任务号")
            check(
                versioned.meta["task_id"] != first.meta["task_id"],
                f"输入版本变化开新运行：{versioned.meta['task_id']}",
            )
            first_child = next(
                item
                for item in host.children_of(root.id)
                if item.task_id == first.meta["task_id"]
            )
            versioned_child = next(
                item
                for item in host.children_of(root.id)
                if item.task_id == versioned.meta["task_id"]
            )
            check(
                versioned_child.input_fingerprint != first_child.input_fingerprint,
                "输入版本变化记录新的输入指纹",
            )

            # 旧会话没有指纹：即使目标与依赖相同也不得复用。
            legacy_children = [
                c
                for c in host.children_of(root.id)
                if c.logical_task_id == first.meta["logical_task_id"]
            ]
            for legacy in legacy_children:
                legacy.input_fingerprint = ""
            legacy_ids = {c.task_id for c in legacy_children}
            legacy_retry = await tool.execute(
                base_args,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/reuse/prt_0005",
            )
            check(legacy_retry.meta["reused"] is False, "无指纹旧会话不复用")
            check(legacy_retry.meta["task_id"] not in legacy_ids, "无指纹旧会话另开尝试")

            # 输入失效：入口直接拒绝，不启动也不复用。
            ledger.invalidate(handle, "输入已被替换")
            before_count = len(host.children_of(root.id))
            before_replies = replies
            try:
                await tool.execute(
                    base_args,
                    session=root,
                    spawner=host,
                    context=ledger,
                    invocation="root/reuse/prt_0006",
                )
            except ToolError as error:
                check("输入引用不可用" in str(error), f"失效输入被拒绝：{error}")
            else:
                raise AssertionError("失效输入应当被拒绝")
            check(len(host.children_of(root.id)) == before_count, "失效输入不新建子会话")
            check(replies == before_replies, "失效输入不启动模型")
            await _close_host(host)
    finally:
        reports_module.report_root = old_root


async def _scheduler_cases() -> None:
    from vsagent.core.agent.execution.dependency import build as build_graph
    from vsagent.core.agent.execution.dispatcher import AgentDispatcher
    from vsagent.core.agent.execution.scheduler import AgentScheduler
    from vsagent.core.agent.roles.contracts import AgentTask

    def task(task_id: str, *deps: str) -> AgentTask:
        return AgentTask(
            task_id=task_id,
            role="research",
            objective=f"完成任务 {task_id}",
            dependencies=tuple(deps),
        )

    class _Host:
        def __init__(self, *, blocking: bool = False) -> None:
            self.children: list[Session] = []
            self.spawns: list[str] = []
            self.cancels: list[str] = []
            self.active: set[str] = set()
            self.max_active = 0
            self.failing = {"x:research"}
            self.blocking = blocking
            self.gate = asyncio.Event()
            self.workspace_root = None

        def ledger_for(self, session: Session) -> "_Host":
            return self

        def entries(self) -> list[Any]:
            return []

        def spawn(self, session: Session, **kwargs: Any) -> Session:
            task_id = str(kwargs.get("task_id") or "")
            child = Session(
                id=f"ses_sched_{len(self.children) + 1}",
                title=str(kwargs["title"]),
                parent_id=session.id,
                root_id=session.family_id,
                depth=1,
                status="running",
                agent_role=str(kwargs.get("agent_role") or ""),
                task_id=task_id,
                campaign_id=str(kwargs.get("campaign_id") or ""),
                task_dependencies=list(kwargs.get("task_dependencies") or ()),
                parent_task_id=str(kwargs.get("parent_task_id") or ""),
                logical_task_id=str(kwargs.get("logical_task_id") or ""),
                task_attempt=int(kwargs.get("task_attempt") or 0),
                input_fingerprint=str(kwargs.get("input_fingerprint") or ""),
            )
            self.children.append(child)
            self.spawns.append(task_id)
            self.active.add(child.id)
            self.max_active = max(self.max_active, len(self.active))
            return child

        def children_of(self, parent_id: str) -> list[Session]:
            return [child for child in self.children if child.parent_id == parent_id]

        async def wait(self, ids: list[str], timeout: float = 20.0) -> list[str]:
            if self.blocking:
                await self.gate.wait()
                return []
            finished: list[str] = []
            for child in self.children:
                if child.id not in ids or child.id not in self.active:
                    continue
                self.active.discard(child.id)
                if child.task_id in self.failing:
                    child.status = "failed"
                    child.last_exit_reason = "error"
                else:
                    child.status = "done"
                    message = Message(role="assistant", session_id=child.id)
                    message.add_part(
                        Part(
                            type=PartType.TEXT,
                            role=PartRole.FINAL_ANSWER,
                            text=f"结论：完成任务 {child.task_id}",
                        )
                    )
                    child.add_message(message)
                finished.append(child.id)
            return finished

        def cancel(self, session_id: str) -> None:
            self.cancels.append(session_id)

    missing_graph = build_graph(
        [task("b:research", "不存在的:research")]
    )
    check(
        any("不存在的任务" in item for item in missing_graph.problems),
        f"缺失依赖节点被拒绝：{missing_graph.problems}",
    )
    cycle_graph = build_graph(
        [task("a:research", "b:research"), task("b:research", "a:research")]
    )
    check(
        any("成环" in item for item in cycle_graph.problems),
        f"依赖环被拒绝：{cycle_graph.problems}",
    )

    parent = Session(id="ses_sched_parent", title="调度父会话")
    host = _Host()
    scheduler = AgentScheduler(AgentDispatcher(host), max_parallel=3, poll=0.0)
    schedule = await scheduler.run(
        parent,
        [
            task("a:research"),
            task("x:research"),
            task("y:research", "x:research"),
            task("z:research"),
        ],
    )
    check(schedule.outcomes["a:research"].status == "completed", "独立节点完成")
    check(schedule.outcomes["x:research"].status == "failed", "失败节点记失败")
    check(schedule.outcomes["y:research"].status == "blocked", "依赖失败的上游被阻塞")
    check(schedule.outcomes["z:research"].status == "completed", "兄弟独立分支不被失败波及")
    check("y:research" not in host.spawns, "阻塞节点不派发")
    check("z:research" in host.spawns, "独立分支照常派发")

    limited_host = _Host()
    limited = AgentScheduler(AgentDispatcher(limited_host), max_parallel=1, poll=0.0)
    limited_schedule = await limited.run(
        Session(id="ses_sched_limit", title="并发限制"), [task("p:research"), task("q:research")]
    )
    check(len(limited_schedule.done()) == 2, "并发受限时两个任务仍完成")
    check(limited_host.max_active == 1, f"并发上限生效：{limited_host.max_active}")

    cancel_parent = Session(id="ses_sched_cancel", title="取消")
    cancel_host = _Host(blocking=True)
    cancel_scheduler = AgentScheduler(
        AgentDispatcher(cancel_host), max_parallel=1, poll=0.0
    )
    runner = asyncio.create_task(
        cancel_scheduler.run(cancel_parent, [task("one:research"), task("two:research")])
    )
    for _ in range(200):
        if cancel_host.spawns:
            break
        await asyncio.sleep(0.005)
    check(cancel_host.spawns == ["one:research"], "取消前只启动第一个任务")
    cancel_parent.status = "cancelled"
    cancel_host.gate.set()
    cancelled = await runner
    check(
        cancelled.outcomes["one:research"].status == "cancelled"
        and cancelled.outcomes["two:research"].status == "cancelled",
        "运行中取消后活动任务与排队任务都记为取消",
    )
    check("two:research" not in cancel_host.spawns, "取消后排队任务不得启动")
    check(cancel_host.cancels, "取消时通知宿主中断子会话")


async def _append_and_recover() -> None:
    from vsagent.core.agent.execution.coordinator import Coordinator
    from vsagent.core.agent.execution.dispatcher import AgentDispatcher
    from vsagent.core.agent.execution.scheduler import AgentScheduler
    from vsagent.core.agent.roles.contracts import AgentTask
    from vsagent.core.models import INTERRUPTED_STATUS_NOTE

    old_root = reports_module.report_root
    report_root = PROBE / "reports_append"
    shutil.rmtree(report_root, ignore_errors=True)
    reports_module.report_root = lambda: report_root
    try:
        with tempfile.TemporaryDirectory(dir=PROBE) as raw:
            work = Path(raw)
            manager = SessionManager(work / "state.toml")
            replies = 0

            class _AppendLoop(_Loop):
                async def stream_reply(self, session: Session, prompt: str) -> None:
                    nonlocal replies
                    replies += 1
                    await super().stream_reply(session, prompt)

            host = AgentHost(
                manager, lambda session, ledger: _AppendLoop(ledger), EventBus(), work
            )
            root = manager.new_session("根")
            ledger = SessionLedger(
                session_id=root.family_id, snapshot_path=work / "ledger.json"
            )
            host._ledgers[root.family_id] = ledger
            scheduler = AgentScheduler(
                AgentDispatcher(host),
                max_parallel=1,
                poll=0.0,
            )
            task_a = AgentTask(
                task_id="task_append_a:research",
                role="research",
                objective="先完成独立任务甲",
            )
            first = await scheduler.run(root, [task_a], reuse_completed=True, ledger=ledger)
            check(first.outcomes[task_a.task_id].status == "completed", "首批任务完成")
            children_a = host.children_of(root.id)
            check(len(children_a) == 1, "首批建一个子会话")
            child_a = children_a[0]
            task_b = AgentTask(
                task_id="task_append_b:research",
                role="research",
                objective="追加独立任务乙",
            )
            second = await scheduler.run(
                root, [task_a, task_b], reuse_completed=True, ledger=ledger
            )
            check(second.outcomes[task_a.task_id].status == "completed", "已完成任务仍保留完成结果")
            check(second.outcomes[task_b.task_id].status == "completed", "追加分支完成")
            check(len(host.children_of(root.id)) == 2, "追加只新建独立分支")
            check(host.children_of(root.id)[0].id == child_a.id, "已完成任务没有重复启动")
            check(replies == 2, f"追加任务不重跑已完成：{replies}")

            tool = DispatchCampaignTool()
            recovery_args = {
                "agent": "research",
                "task": "恢复测试任务",
            }
            interrupted = await tool.execute(
                recovery_args,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/append/prt_0001",
            )
            old_run = interrupted.meta["task_id"]
            old_child = next(
                child
                for child in host.children_of(root.id)
                if child.task_id == old_run
            )
            old_answer = old_child.id
            old_child.status = "idle"
            old_child.status_note = INTERRUPTED_STATUS_NOTE
            before_replies = replies
            recovered = await tool.execute(
                recovery_args,
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/append/prt_0002",
            )
            check(not recovered.failed, f"恢复后重新执行完成：{recovered.output}")
            check(recovered.meta["reused"] is False, "中断旧会话不复用")
            check(recovered.meta["task_id"] != old_run, "恢复开新尝试")
            check(replies == before_replies + 1, "恢复只启动一次新运行")
            check(old_answer not in recovered.output, "恢复不串用旧回答")
            child_a_count = len(
                [c for c in host.children_of(root.id) if c.id == child_a.id]
            )
            check(child_a_count == 1, "恢复不改动已完成其他任务")
            await _close_host(host)
    finally:
        reports_module.report_root = old_root


async def _output_and_report_cases() -> None:
    old_root = reports_module.report_root
    report_root = PROBE / "reports_outputs"
    shutil.rmtree(report_root, ignore_errors=True)
    reports_module.report_root = lambda: report_root
    try:
        with tempfile.TemporaryDirectory(dir=PROBE) as raw:
            work = Path(raw)
            manager = SessionManager(work / "state.toml")
            ledger_paths: dict[str, str] = {}

            class _ArtifactLoop(_Loop):
                async def stream_reply(self, session: Session, prompt: str) -> None:
                    if "要求未登记的交付" in prompt:
                        claimed = "artifact#999"
                    elif "核对正式登记产物" in prompt or "要求部分交付" in prompt:
                        claimed = "artifact#1"
                    else:
                        claimed = ""
                    message = Message(role="assistant", session_id=session.id)
                    if claimed:
                        message.add_part(
                            Part(
                                type=PartType.TOOL,
                                tool_name="save_report",
                                tool_status=ToolStatus.COMPLETED,
                                tool_output=f"登记为 {claimed}",
                            )
                        )
                    message.add_part(
                        Part(
                            type=PartType.TEXT,
                            role=PartRole.FINAL_ANSWER,
                            text=(
                                f"结论：已交付 {claimed}（{session.id}）"
                                if claimed
                                else f"结论：只提供文字回答（{session.id}）"
                            ),
                        )
                    )
                    session.add_message(message)
                    self.replies.append(message.parts[-1].text)

            host = AgentHost(
                manager, lambda session, ledger: _ArtifactLoop(ledger), EventBus(), work
            )
            root = manager.new_session("根")
            ledger = SessionLedger(
                session_id=root.family_id, snapshot_path=work / "ledger.json"
            )
            host._ledgers[root.family_id] = ledger
            artifact = ledger.add("artifact", summary="正式产物", fingerprint="v1")
            handle = str(artifact.handle)
            tool = DispatchCampaignTool()
            no_identity = await tool.execute(
                {"agent": "research", "task": "缺少调用标识不得执行"},
                session=root,
                spawner=host,
                context=ledger,
            )
            check(no_identity.failed, "缺少调用标识被拒绝")
            check("没有拿到调用标识" in no_identity.output, f"缺少调用标识说明：{no_identity.output}")
            check(not host.children_of(root.id), "缺少调用标识不新建子会话")
            plain = await tool.execute(
                {"agent": "research", "task": "只用文字回答"},
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/outputs/prt_0000",
            )
            check(not plain.failed, f"纯文字咨询完成：{plain.output}")
            check(not plain.meta["requested_outputs"], "纯文字咨询没有交付要求")
            check(not plain.meta["missing_requested_outputs"], "纯文字咨询没有虚假缺口")

            supplied = await tool.execute(
                {
                    "agent": "research",
                    "task": "核对正式登记产物",
                    "requested_outputs": [handle],
                },
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/outputs/prt_0001",
            )
            check(not supplied.failed, f"正式登记交付通过：{supplied.output}")
            check(supplied.meta["returned_refs"] == [handle], f"返回真实引用：{supplied.meta}")
            report_text = Path(supplied.meta["report_ref"]).read_text(encoding="utf-8")
            check("返回引用：" in report_text and handle in report_text, "报告保存返回引用")

            missing = await tool.execute(
                {
                    "agent": "research",
                    "task": "要求未登记的交付",
                    "requested_outputs": ["artifact#999"],
                },
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/outputs/prt_0002",
            )
            check(missing.failed, "未登记交付不能假成功")
            check(missing.meta["status"] != "completed", f"未登记交付状态：{missing.meta['status']}")
            check(missing.meta["missing_requested_outputs"] == ["artifact#999"], "未登记交付列明缺口")
            check(not missing.meta["returned_refs"], "未登记交付不返回假引用")
            check("未交付要求的产物" in missing.output, "未登记交付在结果中说明缺口")

            partial = await tool.execute(
                {
                    "agent": "research",
                    "task": "要求部分交付",
                    "requested_outputs": [handle, "artifact#999"],
                },
                session=root,
                spawner=host,
                context=ledger,
                invocation="root/outputs/prt_0004",
            )
            check(partial.failed, "部分交付不能当完整成功")
            check(partial.meta["status"] == "partial", f"部分交付状态：{partial.meta['status']}")
            check(partial.meta["returned_refs"] == [handle], "部分交付保留真实引用")
            check(
                partial.meta["missing_requested_outputs"] == ["artifact#999"],
                "部分交付列出未返回的产物",
            )
            check("未交付要求的产物" in partial.output, "部分交付在结果中说明缺口")

            parent = Session(id="ses_report_author_parent", title="报告父会话")
            child = Session(id="ses_report_author_child", title="新作者", agent_role="research")
            reports_module.prepare_report_dir(parent)
            original_path = reports_module.report_path(parent, child)
            original_path.parent.mkdir(parents=True, exist_ok=True)
            original_path.write_text(
                "# 旧作者\n\n会话：ses_other_author\n父会话：ses_report_author_parent\n",
                encoding="utf-8",
            )
            saved = reports_module.save_report(
                parent,
                child,
                "# 新作者\n\n会话：ses_report_author_child\n父会话：ses_report_author_parent\n",
            )
            check(saved != str(original_path), "不同作者不覆盖旧报告")
            check(child.report_ref == saved, "冲突后记录新报告引用")
            check("旧作者" in original_path.read_text(encoding="utf-8"), "其他作者的报告保留")
            check("新作者" in Path(saved).read_text(encoding="utf-8"), "新作者报告独立保存")

            # 深度限制与父级工具限制在子会话仍然有效。
            nested = Session(
                id="ses_nested",
                title="子会话",
                parent_id=root.id,
                root_id=root.id,
                depth=1,
                agent_role="research",
                agent_name="Plan",
            )
            try:
                await tool.execute(
                    {"agent": "pocket", "task": "子会话继续委派"},
                    session=nested,
                    spawner=host,
                    context=ledger,
                    invocation="root/outputs/prt_0003",
                )
            except ToolError as error:
                check("子 agent 不能发起" in str(error), f"深度限制拒绝委派：{error}")
            else:
                raise AssertionError("深度限制应当拒绝委派")

            from vsagent.core.agent.roles.agents import allowed_tools
            from vsagent.core.agent.permission import PLAN_DENY

            child_tools = set(allowed_tools(Session(agent_role="research", depth=1)) or ())
            parent_plan = "Plan"
            check(
                nested.agent_name == parent_plan,
                "子会话继承父会话方式",
            )
            check(
                "bash" not in child_tools and "write" not in child_tools,
                "父级不可用工具子级也没有",
            )
            check(
                "dispatch_campaign" not in child_tools,
                "子会话没有派发工具",
            )
            check("write" in PLAN_DENY and "bash" in PLAN_DENY, "Plan方式禁止写盘与命令工具")
            for index, (invalid_args, label) in enumerate(
                (
                    ({"agent": "nobody", "task": "问题"}, "未知角色被拒绝"),
                    ({"agent": "research", "task": "   "}, "空任务被拒绝"),
                    ({"agent": "principal", "task": "问题"}, "主控角色被拒绝"),
                ),
                start=1,
            ):
                try:
                    await tool.execute(
                        invalid_args,
                        session=root,
                        spawner=host,
                        context=ledger,
                        invocation=f"root/invalid/prt_{index:04d}",
                    )
                except ToolError:
                    check(True, label)
                else:
                    raise AssertionError(label)
            await _close_host(host)
    finally:
        reports_module.report_root = old_root


async def _invalid_permission_path(server: FakeModelServer) -> None:
    with tempfile.TemporaryDirectory(dir=PROBE) as raw:
        work = Path(raw)
        manager = SessionManager(work / "state.toml")
        host = AgentHost(manager, lambda session, ledger: _Loop(ledger), EventBus(), work)
        root = manager.new_session("根")
        root.agent_name = "Plan"
        ledger = SessionLedger(
            session_id=root.family_id, snapshot_path=work / "ledger.json"
        )
        host._ledgers[root.family_id] = ledger
        registry = ToolRegistry()
        registry.register(DispatchCampaignTool())
        config = ProviderConfig(
            base_url=server.base_url, api_key="offline-fixture", model="fake-model"
        )
        loop = AgentLoop(
            EventBus(),
            OpenAICompatProvider(config),
            registry,
            config,
            context_window=200_000,
            workspace_root=work,
            policy=PermissionPolicy(default_ask=frozenset()),
            validator_mode="enforce",
            ledger=ledger,
            spawner=host,
        )
        message = Message(role="user", session_id=root.id)
        message.add_part(Part(type=PartType.TEXT, text="尝试用非法权限派发研究"))
        root.add_message(message)
        server.clear()
        server.script(
            _tool_reply(
                "bad_permissions",
                "dispatch_campaign",
                {
                    "agent": "research",
                    "task": "查配体",
                    "permissions": ["write"],
                },
            ),
            _text_reply("越权参数已被拒绝。"),
        )
        answer = await loop.stream_reply(root, "")
        tools = [part for part in answer.parts if part.type is PartType.TOOL]
        check(len(tools) == 1, f"越权参数产生一个工具结果：{tools}")
        check(tools[0].tool_status is ToolStatus.FAILED, "越权参数在工具层失败")
        check(
            "不在允许的范围内" in str(tools[0].tool_output or ""),
            f"越权参数被 schema 拒绝：{tools[0].tool_output}",
        )
        check(not host.children_of(root.id), "越权参数没有进入执行层")
        await _close_host(host)


def run() -> None:
    PROBE.mkdir(parents=True, exist_ok=True)
    asyncio.run(_minimal())
    asyncio.run(_reuse_edges())
    asyncio.run(_scheduler_cases())
    asyncio.run(_append_and_recover())
    asyncio.run(_output_and_report_cases())
    server = FakeModelServer()
    server.start()
    try:
        asyncio.run(_invalid_permission_path(server))
    finally:
        server.stop()
    print(f"VSA4B 最小链路通过 {len(CHECKS)} 项")
    for label in CHECKS:
        print(f"- {label}")


if __name__ == "__main__":
    run()
