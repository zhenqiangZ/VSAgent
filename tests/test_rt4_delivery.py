"""RT4-01：正式回答与子任务交付的一致性判据。

覆盖 D01–D08：正文标记、无正文不借上一轮、正常退出但受阻、部分完成与已恢复
错误、纯文字与文件任务、引用归属、摘要裁剪，以及保存恢复后两类状态不变。
全部使用临时目录与合成会话，不读写真实会话与 runs/。
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import reports
from vsagent.core.agent.execution.dispatcher import AgentDispatcher
from vsagent.core.agent.execution.finish import FinishTaskTool
from vsagent.core.agent.execution.reports import answer, build, digest, returned_refs_for
from vsagent.core.agent.execution.scheduler import AgentScheduler
from vsagent.core.agent.roles.contracts import AgentReport, AgentTask
from vsagent.core.agent.roles.profiles import profile
from vsagent.core.agent.roles.prompt import (
    RETURN_PROMPTS,
    SUBAGENT_DELIVERY,
    return_prompt,
    stable_prefix,
)
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_text
from vsagent.core.models import Message, Part, PartRole, PartType, Session, ToolStatus
from vsagent.core.agent.execution.loop import AgentLoop
from vsagent.core.agent.research.workspace import Workspace

CHECKS: list[str] = []
WORK = Path(tempfile.mkdtemp(prefix="rt4-01-"))
reports.report_root = lambda: WORK / "reports"


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def _assistant(*parts: Part) -> Message:
    message = Message(role="assistant", session_id="ses_rt4")
    for part in parts:
        message.add_part(part)
    return message


def _text(text: str, role: PartRole | None = PartRole.FINAL_ANSWER) -> Part:
    return Part(type=PartType.TEXT, role=role, text=text)


def _tool(name: str, output: str, *, failed: bool = False, meta: dict | None = None) -> Part:
    return Part(
        type=PartType.TOOL,
        tool_name=name,
        tool_status=ToolStatus.FAILED if failed else ToolStatus.COMPLETED,
        tool_output=output,
        tool_meta=meta or {},
    )


def _session(
    *parts: Part,
    role: str = "pocket",
    exit_reason: str = "",
    declaration: dict | None = None,
    task_id: str = "task_rt4",
    inputs: dict | None = None,
    outputs: list[str] | None = None,
    status: str = "done",
) -> Session:
    session = Session(
        id="ses_rt4",
        agent_role=role,
        depth=1,
        status=status,
        task_id=task_id,
        invocation_id="root/msg_1/prt_1",
        task_attempt=1,
        input_refs=dict(inputs or {}),
        required_outputs=list(outputs or []),
    )
    user = Message(role="user", session_id=session.id)
    user.add_part(Part(type=PartType.TEXT, text="[结构化任务] 做出交付"))
    session.add_message(user)
    session.add_message(_assistant(*parts))
    session.last_exit_reason = exit_reason
    if declaration is not None:
        session.finish_declaration = {
            "invocation_id": session.invocation_id,
            "attempt": session.task_attempt,
            **declaration,
        }
    return session


def _ledger(name: str) -> SessionLedger:
    folder = WORK / name
    folder.mkdir(parents=True, exist_ok=True)
    return SessionLedger(session_id="", snapshot_path=folder / "ledger.json")


def _artifact(ledger: SessionLedger, name: str, *, published_by: str = "task_rt4"):
    path = WORK / f"{name}.txt"
    path.write_text(f"{name} 的内容\n", encoding="utf-8")
    return ledger.add(
        "artifact",
        path=path,
        summary=name,
        meta={"kind": "analysis_result"},
        link_current_receptor=False,
        published_by=published_by,
    )


def check_d01_notice_does_not_cover_answer() -> None:
    """D01：正文后追加文件通知与统计，正式回答不被覆盖。"""
    body = "口袋中心 (12.3, 4.5, 6.7)，体积 812 Å³；建议先看第 2 个。"
    session = _session(
        _tool("detect_pockets", "已登记 receptor#1，口袋集合 artifact#2"),
        _text("先取结构，再定口袋。", PartRole.PROGRESS),
        _text(body),
        Part(type=PartType.TEXT, role=PartRole.FILE_NOTICE, text="本轮写入：runs/profile.py"),
        Part(type=PartType.STEP_FINISH, role=PartRole.RUNTIME, text="2 · 20 tok · 3 ms"),
    )
    check(answer(session).text == body, "正式回答只取标记段")
    built = build(session, profile("pocket"), task_id="task_rt4")
    check(built.report.answer == body, "报告正文与正式回答一致")
    check("本轮写入" not in built.report.answer, "文件通知不进正文")
    text = digest(built.report)
    check(body in text, "父级摘要完整带正文")
    check("本轮写入" not in text, "父级摘要不带文件通知")
    check(built.report.produced_refs == ("receptor#1", "artifact#2"), "通知不影响产物")

    # 多段正式正文按顺序保留。
    multi = _session(_text("第一段：结构。"), _text("第二段：口袋。"))
    check(answer(multi).text == "第一段：结构。\n\n第二段：口袋。", "多段正文保持顺序")

    # 真正的收尾标记函数：草稿 → 工具 → 正文 → 通知 → 统计。
    message = _assistant(
        _text("工具前的草稿", None),
        _tool("write", "已写入 runs/a.py"),
        _text("最终正文"),
        _text("本轮写入：runs/a.py", PartRole.FILE_NOTICE),
        Part(type=PartType.STEP_FINISH, role=PartRole.RUNTIME, text="1 · 1 tok"),
    )
    AgentLoop._mark_answer(message)
    roles = [part.role.value if part.role else "" for part in message.parts]
    check(roles[0] == "progress", f"工具前草稿标过程：{roles}")
    check(roles[2] == "final_answer", f"正文标正式回答：{roles}")
    check(roles[3] == "file_notice" and roles[4] == "runtime", f"通知与统计各自独立：{roles}")


def check_d02_no_borrow() -> None:
    """D02：当前轮没有正文，不得借用上一轮。"""
    session = _session(_text("上一轮已经答过：812 Å³。"))
    current = _assistant(Part(type=PartType.TEXT, text="这一轮只有过程"))
    session.add_message(current)
    check(answer(session).text == "", "无标记正文时返回空")
    built = build(session, profile("pocket"))
    check(built.report.answer == "", "报告不向前取上一轮")
    check(built.report.task_status == "blocked", "既无正文也无交付按受阻")

    # 中断轮次：文字只记过程，不冒充正式回答。
    cancelled = _session(_text("写了一半"), status="cancelled", exit_reason="cancelled")
    check(answer(cancelled).text == "写了一半", "中断前已标记的正文保留")
    interrupted = _session(Part(type=PartType.TEXT, text="写了一半"), exit_reason="cancelled")
    check(answer(interrupted).text == "", "未确认的草稿不算正文")
    check(build(interrupted, profile("pocket")).report.task_status == "cancelled", "取消优先")


class _SchedHost:
    """只实现调度器要的三件事：spawn、children_of、wait。"""

    def __init__(self, fills: dict[str, Any], ledger: SessionLedger | None = None) -> None:
        self.children: list[Session] = []
        self.calls: list[dict[str, Any]] = []
        self.fills = fills
        self.ledger = ledger
        self.workspace_root = ROOT
        self.cancelled: list[str] = []

    def ledger_for(self, session: Session) -> SessionLedger | None:
        return self.ledger

    def spawn(self, session: Session, **kwargs: Any) -> Session:
        child = Session(
            id=f"ses_sched_{len(self.children) + 1}",
            title=str(kwargs.get("title") or ""),
            parent_id=session.id,
            root_id=session.family_id,
            depth=1,
            status="running",
            agent_role=str(kwargs.get("agent_role") or ""),
            task_id=str(kwargs.get("task_id") or ""),
            input_refs=dict(kwargs.get("input_refs") or {}),
            required_outputs=list(kwargs.get("required_outputs") or []),
        )
        self.children.append(child)
        self.calls.append(kwargs)
        return child

    def children_of(self, parent_id: str) -> list[Session]:
        return [child for child in self.children if child.parent_id == parent_id]

    async def wait(self, ids: list[str], timeout: float = 20.0) -> list[str]:
        out: list[str] = []
        for child in self.children:
            if child.id not in ids:
                continue
            fill = self.fills.get(child.task_id)
            if fill is not None:
                fill(child)
            out.append(child.id)
        return out

    def cancel(self, session_id: str) -> None:
        self.cancelled.append(session_id)


def _finish_ok(child: Session, text: str) -> None:
    child.status = "done"
    child.add_message(_assistant(_text(text)))


async def check_d03_blocked_stops_downstream() -> None:
    """D03：正常结束但缺输入为 blocked，依赖步骤不启动。"""
    host = _SchedHost({})
    child = host.spawn(Session(id="ses_root"))
    tool = FinishTaskTool()
    result = await tool.execute(
        {
            "status": "blocked",
            "blocked_reason": "没有 raw receptor handle",
            "gaps": ["receptor 对象"],
        },
        session=child,
    )
    check(not result.failed and child.finish_declaration["status"] == "blocked", "结束接口登记受阻")
    for bad in (
        {"status": "completed", "gaps": ["还差一项"]},
        {"status": "blocked"},
    ):
        try:
            await tool.execute(bad, session=child)
        except Exception as error:  # noqa: BLE001 - 参数校验
            check("gaps" in str(error) or "blocked_reason" in str(error), f"声明自相矛盾被拒：{error}")
        else:
            raise AssertionError("不合规的结束声明应当被拒")
    try:
        await tool.execute({"status": "blocked", "blocked_reason": "x"}, session=Session(id="root"))
    except Exception as error:  # noqa: BLE001 - 角色校验
        check("只用于子任务" in str(error), f"主控不能登记子任务状态：{error}")
    else:
        raise AssertionError("主控调用结束接口应当被拒")

    def fill_blocked(session: Session) -> None:
        session.status = "done"
        session.add_message(
            _assistant(
                _tool("prepare_receptor", "'3IKA' 不是合法的 handle", failed=True),
                _text("任务被阻塞：缺少 raw receptor handle，未生成受体对象。"),
            )
        )
        session.finish_declaration = {
            "invocation_id": session.invocation_id,
            "attempt": session.task_attempt,
            "status": "blocked",
            "blocked_reason": "没有 raw receptor handle",
            "gaps": ["receptor 对象"],
            "completed": [],
        }

    host = _SchedHost({"a:prepare": fill_blocked, "b:pocket": lambda s: _finish_ok(s, "不该跑到这里")})
    scheduler = AgentScheduler(AgentDispatcher(host), max_parallel=2, poll=0.0)
    parent = Session(id="ses_rt4_parent")
    tasks = [
        AgentTask(task_id="a:prepare", role="prepare", objective="准备 3IKA"),
        AgentTask(task_id="b:pocket", role="pocket", objective="定义口袋", dependencies=("a:prepare",)),
    ]
    result = await scheduler.run(parent, tasks)
    check(result.outcomes["a:prepare"].status == "blocked", "正常退出但受阻记 blocked")
    check(result.outcomes["b:pocket"].status == "blocked", "依赖步骤不启动")
    check([call["task_id"] for call in host.calls] == ["a:prepare"], "下游没有派发")
    blocked_child = host.children[0]
    check(blocked_child.execution_status == "finished", "运行状态仍是正常结束")
    check(blocked_child.task_status == "blocked", "任务状态单独记受阻")
    report = reports.build(blocked_child, profile("prepare"), ledger=None).report
    check(report.blocked_reason == "没有 raw receptor handle", "报告带阻塞原因")
    check("receptor 对象" in report.unresolved_questions, "报告带缺口")


async def check_d04_partial_and_recovered() -> None:
    """D04：三项完成两项为 partial；已恢复的错误后仍可 completed。"""
    ledger = _ledger("d04")
    one = _artifact(ledger, "one", published_by="a:prepare")
    two = _artifact(ledger, "two", published_by="a:prepare")
    three = _artifact(ledger, "three", published_by="a:prepare")

    def fill_partial(session: Session) -> None:
        session.status = "done"
        session.add_message(
            _assistant(
                _tool("register_artifact", f"已登记 {one.handle}"),
                _tool("register_artifact", f"已登记 {two.handle}"),
                _text("两张表已交付；第三张表还没有生成。"),
            )
        )
        session.finish_declaration = {
            "invocation_id": session.invocation_id,
            "attempt": session.task_attempt,
            "status": "partial",
            "completed": ["第一张表", "第二张表"],
            "gaps": ["第三张表"],
            "blocked_reason": "",
        }

    host = _SchedHost({"a:prepare": fill_partial}, ledger)
    scheduler = AgentScheduler(AgentDispatcher(host), max_parallel=1, poll=0.0)
    parent = Session(id="ses_rt4_partial")
    task = AgentTask(
        task_id="a:prepare",
        role="prepare",
        objective="交三张表",
        required_outputs=(str(one.handle), str(two.handle), str(three.handle)),
    )
    result = await scheduler.run(parent, [task], ledger=ledger)
    check(result.outcomes["a:prepare"].status == "partial", "三项完成两项记 partial")
    check("a:prepare" not in result.done(), "partial 不进完成集合")
    child = host.children[0]
    built = reports.build(child, profile("prepare"), ledger=ledger)
    check(
        built.report.produced_refs == (str(one.handle), str(two.handle)),
        f"只认真实交出的两项：{built.report.produced_refs}",
    )
    check(built.report.task_status == "partial", "报告任务状态为 partial")
    check("第三张表" in built.report.unresolved_questions, "缺口进报告")
    check("第三张表" in digest(built.report), "父级摘要带未完成项")

    def fill_recovered(session: Session) -> None:
        session.status = "done"
        session.add_message(
            _assistant(
                _tool("dock", "首次超时", failed=True),
                _tool("dock", f"重试成功，登记 {one.handle}"),
                _text("对接完成，结果已登记。"),
            )
        )
        session.finish_declaration = {
            "invocation_id": session.invocation_id,
            "attempt": session.task_attempt,
            "status": "completed",
            "completed": ["完成对接"],
            "gaps": [],
            "blocked_reason": "",
        }

    host = _SchedHost({"a:prepare": fill_recovered}, ledger)
    scheduler = AgentScheduler(AgentDispatcher(host), max_parallel=1, poll=0.0)
    recovered_task = AgentTask(
        task_id="a:prepare", role="prepare", objective="完成对接"
    )
    result = await scheduler.run(parent, [recovered_task], ledger=ledger)
    check(result.outcomes["a:prepare"].status == "completed", "已恢复错误后仍完成")
    recovered = reports.build(host.children[0], profile("prepare"), ledger=ledger)
    check(
        not any("没有恢复" in item for item in recovered.report.limitations),
        f"恢复的错误只进审计：{recovered.report.limitations}",
    )


def check_d05_text_and_files() -> None:
    """D05：纯文字可完成；要求文件但文件不存在不能完成。"""
    plain = _session(_text("结论：该突变不提高活性。"), role="research")
    plain_built = build(plain, profile("research"))
    check(plain_built.report.task_status == "completed", "纯文字无文件也可完成")
    check(plain_built.report.produced_refs == (), "纯文字没有伪造产物")

    ledger = _ledger("d05")
    present = _artifact(ledger, "present")
    gone = _artifact(ledger, "gone")
    Path(gone.path).unlink()

    good = _session(
        _tool("register_artifact", f"已登记 {present.handle}"),
        _text("汇总表已交付，含 12 条记录。"),
        outputs=[str(present.handle)],
    )
    good_built = build(good, profile("pocket"), ledger=ledger)
    check(good_built.report.task_status == "completed", "文件真实可读时可完成")
    check(good_built.report.deliverables[0]["readable"] is True, "交付物核对过可读")

    missing = _session(
        _text("文件已经生成。"),
        outputs=[str(gone.handle)],
    )
    missing_built = build(missing, profile("pocket"), ledger=ledger)
    check(missing_built.report.task_status == "partial", "点名的文件不存在不能完成")
    check(str(gone.handle) not in missing_built.report.produced_refs, "不可读文件不算产出")

    nothing = _session(_text("我尝试生成文件。"), outputs=[str(gone.handle)])
    check(build(nothing, profile("pocket"), ledger=ledger).report.task_status == "partial", "文件缺失记缺口")


def check_d06_ref_attribution() -> None:
    """D06：输入、同级产物、重试旧产物不得混入本次 produced_refs。"""
    ledger = _ledger("d06")
    mine = _artifact(ledger, "mine", published_by="task_rt4")
    other = _artifact(ledger, "other", published_by="task_other")
    shared = ledger.add(
        "artifact",
        path=mine.path,
        summary="输入对象",
        meta={"kind": "analysis_result"},
        link_current_receptor=False,
    )
    child = _session(
        _tool("registry", f"{other.handle} 在登记表里"),
        _tool("read", f"{other.handle} 的正文"),
        _tool("register_artifact", f"已登记 {mine.handle}"),
        _text("交付：汇总表一份。"),
        inputs={"已有对象": str(shared.handle)},
        outputs=[str(mine.handle)],
    )
    built = build(child, profile("pocket"), ledger=ledger)
    check(built.report.produced_refs == (str(mine.handle),), f"只认本次产出：{built.report.produced_refs}")
    check(str(shared.handle) in built.report.used_refs, "输入引用记为用过")
    check(str(other.handle) in built.report.used_refs, "只读查询提到的记为用过")
    check(str(shared.handle) not in built.report.produced_refs, "输入不算产出")
    refs = returned_refs_for(child, built, ledger)
    check(refs == [str(mine.handle)], f"返回引用只含本次产出：{refs}")

    retry = _session(_text("重试后没有产出任何文件。"), task_id="task_rt4#2", outputs=[str(mine.handle)])
    retry.task_attempt = 2
    retry_built = build(retry, profile("pocket"), ledger=ledger)
    check(retry_built.report.produced_refs == (), "重试不挪用前次产物")
    check(returned_refs_for(retry, retry_built, ledger) == [], "重试返回引用为空")


def check_d07_digest_budget() -> None:
    """D07：普通回答完整、长回答用概要、表格不切半并标省略范围。"""
    body = "结论：812 Å³，中心 (12.3, 4.5, 6.7)。"
    normal = build(_session(_tool("detect_pockets", "receptor#1"), _text(body)), profile("pocket")).report
    text = digest(normal)
    check(body in text, "普通回答完整传递")
    check("receptor#1" in text, "引用随摘要带回")

    long_body = "\n".join(f"第 {i} 段：体积 {800 + i} Å³" for i in range(500))
    summary = "最大口袋 812 Å³，共 3 个候选。"
    long_report = build(
        _session(
            _text(long_body),
            declaration={"status": "completed", "summary": summary, "completed": ["口袋画像"]},
        ),
        profile("pocket"),
    ).report
    long_report.report_ref = "/tmp/rt4-report.md"
    long_text = digest(long_report)
    check(summary in long_text, "超长回答优先用子任务概要")
    check("/tmp/rt4-report.md" in long_text, "保留可定位全文")
    check(len(long_text) <= 6000, "摘要按预算裁剪")

    table = "| 口袋 | 体积 |\n| --- | --- |\n" + "\n".join(
        f"| P{i} | {800 + i} |" for i in range(300)
    )
    table_report = build(_session(_text(table)), profile("pocket")).report
    table_report.report_ref = "/tmp/rt4-table.md"
    cut = digest(table_report, limit=500)
    kept_rows = [line for line in cut.splitlines() if line.startswith("| P")]
    check(
        not kept_rows or len(kept_rows) == 300,
        "表格只按整行保留，不出现半张表",
    )
    check("省略" in cut and "/tmp/rt4-table.md" in cut, "写出省略范围与全文位置")


def check_d08_roundtrip() -> None:
    """D08：当前格式保存恢复后，两类状态、正文与引用不变。"""
    ledger = _ledger("d08")
    made = _artifact(ledger, "made", published_by="task_rt4")
    session = _session(
        _tool("register_artifact", f"已登记 {made.handle}"),
        _text("正式回答：表格已交付。"),
        declaration={
            "status": "partial",
            "completed": ["表格"],
            "gaps": ["图"],
            "blocked_reason": "",
            "summary": "交付表格",
        },
    )
    session.execution_status = "interrupted"
    session.task_status = "partial"
    session.returned_refs = [str(made.handle)]
    restored = Session.from_dict(session.to_dict())
    check(answer(restored).text == "正式回答：表格已交付。", "恢复后正文不变")
    check(answer(restored, invocation_id="root/other/prt").text == "", "别的调用取不到这次正文")
    check(answer(restored, attempt=2).text == "", "别的尝试取不到这次正文")
    check(restored.execution_status == "interrupted", "恢复后运行状态不变")
    check(restored.task_status == "partial", "恢复后任务状态不变")
    check(restored.finish_declaration["gaps"] == ["图"], "恢复后缺口不变")
    check(restored.returned_refs == [str(made.handle)], "恢复后引用不变")
    check(
        restored.messages[-1].parts[1].role is PartRole.FINAL_ANSWER,
        "恢复后正文标记不变",
    )
    restored_built = build(restored, profile("pocket"), ledger=ledger)
    check(restored_built.report.task_status == "partial", "恢复后报告状态不变")
    check(restored_built.report.produced_refs == (str(made.handle),), "恢复后报告引用不变")


def check_prompt_verbatim() -> None:
    """运行时提示词逐字使用任务书原文；只对子角色注入。"""
    raw = (ROOT / "docs/autonomy/RT4-01.md").read_text(encoding="utf-8")
    blocks = [item.strip() for item in re.findall(r"```text\n(.*?)```", raw, re.S)]
    check(len(blocks) == 6, f"任务书有六段运行时原文：{len(blocks)}")
    check(SUBAGENT_DELIVERY.strip() == blocks[0], "子 Agent 交付规则与原文一致")
    for key, block in zip(("completed", "partial", "blocked", "failed", "cancelled"), blocks[1:]):
        check(RETURN_PROMPTS[key].strip() == block, f"{key} 的返回提示与原文一致")

    child = Session(id="ses_prompt_child", parent_id="p", depth=1, agent_role="pocket")
    prefix = stable_prefix(Workspace(child.id, root=WORK), child)
    check(SUBAGENT_DELIVERY in prefix, "子角色前缀注入交付规则")
    root = Session(id="ses_prompt_root")
    root_prefix = stable_prefix(Workspace(root.id, root=WORK), root)
    check(SUBAGENT_DELIVERY not in root_prefix, "主控前缀不注入子任务交付规则")
    check(return_prompt("blocked") == blocks[3], "返回提示按状态取原文")


def check_layers_consistent() -> None:
    """同一份结果沿消息、报告、摘要、派发、状态与 UI 保持一致。"""
    from vsagent.core.agent.execution import spawn
    from vsagent.core.web.routes import part_json, session_summary
    from vsagent.screens.chat import TASK_STATUS_TEXT

    body = "正式回答：中心 (1, 2, 3)，体积 812 Å³。"
    session = _session(
        _tool("detect_pockets", "已登记 receptor#1"),
        _text(body),
        Part(type=PartType.TEXT, role=PartRole.FILE_NOTICE, text="本轮写入：runs/a.md"),
    )
    built = build(session, profile("pocket"), task_id="task_rt4")
    built.report.report_ref = "/tmp/rt4.md"
    lines = spawn._report_lines(session, built)
    summary = digest(built.report)
    markdown = spawn._report_markdown(Session(id="parent"), session, built)
    check(body in summary, "派发摘要带同一份正文")
    check(any("任务 completed" in item for item in lines), "派发摘要带同一任务状态")
    check(body in markdown and "本轮写入" not in markdown.split("## 正式回答")[1].split("## ")[0],
          "归档正文与正式回答一致")

    session.task_status = "partial"
    session.execution_status = "finished"
    payload = session_summary(session, None)
    check(payload["taskStatus"] == "partial", "网页接口带任务状态")
    check(payload["executionStatus"] == "finished", "网页接口带运行状态")
    check(part_json(session.messages[-1].parts[1])["role"] == "final_answer", "网页接口带正文标记")
    check(TASK_STATUS_TEXT["partial"] == "部分完成", "终端右栏能显示部分完成")

    js = (ROOT / "web/pages/history.js").read_text(encoding="utf-8")
    check("TASK_STATUS" in js and "blocked" in js, "网页列表消费任务状态")


def check_parent_return() -> None:
    """父级工具返回：一次拿回可用答案、任务状态与对应提示。"""
    from vsagent.core.agent.execution import spawn
    from vsagent.core.agent.roles.profiles import role_label

    child = _session(
        _text("任务被阻塞：缺少 raw receptor handle，未生成受体对象。"),
        role="prepare",
        declaration={
            "status": "blocked",
            "blocked_reason": "没有 raw receptor handle",
            "gaps": ["receptor 对象"],
        },
    )
    task = AgentTask(
        task_id="task_rt4_return",
        role="prepare",
        objective="准备 3IKA",
        invocation_id="root/msg_9/prt_9",
    )
    result = spawn._delegation_result(
        Session(id="ses_parent_rt4"),
        _ledger("parent_return"),
        task,
        [child],
        campaign=None,
        error="",
        cancelled=False,
        reused=True,
        role="prepare",
        logical="task_rt4_return",
        role_label=role_label,
        digest=digest,
    )
    check(result.failed, "受阻结果标失败，父级不会当成完成")
    check("任务被阻塞" in result.output, "受阻结果仍带回可用正文")
    check(result.meta["status"] == "blocked", f"父级状态为 blocked：{result.meta['status']}")
    check("任务被阻塞" in result.output, "父级返回带正式回答")
    check("没有 raw receptor handle" in result.output, "父级返回带阻塞原因")
    check(RETURN_PROMPTS["blocked"] in result.output, "父级返回带 blocked 的处理提示")
    check(child.returned_refs == [], "受阻任务没有伪造引用")
    check(bool(child.report_ref) and Path(child.report_ref).is_file(), "报告仍归档可读")


async def main() -> None:
    check_d01_notice_does_not_cover_answer()
    check_d02_no_borrow()
    await check_d03_blocked_stops_downstream()
    await check_d04_partial_and_recovered()
    check_d05_text_and_files()
    check_d06_ref_attribution()
    check_d07_digest_budget()
    check_d08_roundtrip()
    check_prompt_verbatim()
    check_layers_consistent()
    check_parent_return()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"- {label}")
