from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
import os
import sys

sys.path.insert(0, str(ROOT))

from vsagent.core.agent import authorization  # noqa: E402
from vsagent.core.agent.domain.reporting import ReadReportTool  # noqa: E402
from vsagent.core.agent.execution import reports as execution_reports  # noqa: E402
from vsagent.core.agent.execution.campaign_state import classify_outcome  # noqa: E402
from vsagent.core.agent.research import evidence_registry  # noqa: E402
from vsagent.core.agent.research import reporting as reporting_store  # noqa: E402
from vsagent.core.agent.research import references  # noqa: E402
from vsagent.core.agent.research.reporting import (  # noqa: E402
    MARKDOWN_FILE,
    REPORT_KIND,
    ReportError,
    read_report,
    save_report,
)
from vsagent.core.agent.research.research_workspace import ResearchWorkspace  # noqa: E402
from vsagent.core.agent.roles.contracts import AgentReport  # noqa: E402
from vsagent.core.agent.roles.profiles import profile  # noqa: E402
from vsagent.core.agent.state.adopt import AdoptHypothesisTool  # noqa: E402
from vsagent.core.agent.state.history import SearchHistoryTool  # noqa: E402
from vsagent.core.agent.state.hypothesis_review import review as review_hypothesis  # noqa: E402
from vsagent.core.agent.state.ledger import LedgerError, SessionLedger  # noqa: E402
from vsagent.core.agent.state.memory import RememberTool  # noqa: E402
from vsagent.core.agent.state.trace import TraceWriter  # noqa: E402
from vsagent.core.agent.tools import ToolError  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.memory import MemoryStore, extractor  # noqa: E402
from vsagent.core.models import (  # noqa: E402
    Event,
    Hypothesis,
    Message,
    Part,
    PartType,
    Session,
    Step,
    TaskState,
)

PROBE = ROOT / ".probe" / "vsa5a"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def expect(action, exc_type, label: str) -> str:
    try:
        action()
    except exc_type as error:
        CHECKS.append(label)
        return str(error)
    raise AssertionError(f"{label}：没有抛出 {exc_type.__name__}")


async def expect_tool_error(action, label: str) -> str:
    try:
        result = await action()
    except ToolError as error:
        CHECKS.append(label)
        return str(error)
    if result.failed:
        CHECKS.append(label)
        return result.output
    raise AssertionError(f"{label}：没有失败")


def _candidate(proposal_id: str, claim: str, quote: str, location: str, refs: list[str], **extra) -> dict:
    row = {
        "proposal_id": proposal_id,
        "claim": claim,
        "mechanism": "结合位点相互作用增强。",
        "evidence": "热力学与构象分析支持。",
        "test": "合成类似物测 IC50。",
        "expected": "IC50 < 100 nM",
        "rivals": [],
        "discriminator": "若 IC50 高于 1 μM 则否定本提案。",
        "evidence_refs": refs,
        "quote": quote,
        "location": location,
    }
    row.update(extra)
    return row


def _authorize(session: Session, report, proposal_ids: list[str], **options) -> dict:
    tool = options.get("tool", "adopt_hypothesis")
    record = authorization.create(
        session,
        tool,
        {},
        tools=options.get("allowed_tools", ("adopt_hypothesis",)),
    )
    scope = dict(record.get("scope") or {})
    scope.update(
        {
            "report_ref": options.get("report_ref", report.handle),
            "report_version": options.get("report_version", report.version),
            "content_fingerprint": options.get(
                "content_fingerprint", report.content_fingerprint
            ),
            "proposal_ids": proposal_ids,
        }
    )
    record["scope"] = scope
    if options.get("expires_at"):
        record["expires_at"] = options["expires_at"]
    authorization.grant(session, record)
    return record


def test_outcome_and_report_fields() -> None:
    from vsagent.core.models import PartRole

    negative = "否定结论：该突变不提高活性。"
    session = Session(id="ses_neg", status="done", agent_role="research")
    message = Message(role="assistant")
    message.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text=negative))
    session.messages = [message]
    built = execution_reports.build(session, profile("research"), task_id="task-neg")
    check(built.report.task_status == "completed", "否定结论仍是完成任务")
    check(built.report.execution_status == "finished", "正常结束的运行状态")
    check(built.report.answer == negative, "正式回答保留原文")
    check(not built.report.key_findings, "纯文字答复不编造发现")

    cancelled = Session(id="ses_cancel", status="done", agent_role="research")
    cancelled.last_exit_reason = "cancelled"
    cancelled.messages = [message]
    cancelled_built = execution_reports.build(
        cancelled, profile("research"), task_id="task-cancel"
    )
    check(cancelled_built.report.task_status == "cancelled", "取消优先于完成")
    check(cancelled_built.report.execution_status == "cancelled", "取消的运行状态")
    check(cancelled_built.report.answer == negative, "取消时仍保留已给出的正文")

    recovered = classify_outcome(
        exit_reason="",
        has_answer=True,
        produced_refs=("receptor#1",),
    )
    check(recovered.task_status == "completed", "已恢复的错误不挡完成")
    check(recovered.execution_status == "finished", "正常结束")

    error_outcome = classify_outcome(exit_reason="error", has_answer=True)
    check(error_outcome.execution_status == "failed", "错误退出的运行状态")
    check(error_outcome.task_status == "partial", "有正文但请求出错按部分完成")

    empty = classify_outcome(exit_reason="", has_answer=False)
    check(empty.task_status == "blocked", "正常退出但什么也没交出按受阻")

    check(
        AgentReport.from_dict(built.report.to_dict()).to_dict()
        == built.report.to_dict(),
        "AgentReport 往返保留运行、任务与正文",
    )

    state = TaskState(goal="新任务", constraints=["保留用户约束"])
    restored = TaskState.from_dict(state.to_dict())
    check(restored.to_dict() == state.to_dict(), "TaskState 目标与约束往返一致")
    check(
        restored.goal == "新任务" and restored.constraints == ["保留用户约束"],
        "任务状态保留目标与用户约束",
    )
    check(
        state.apply(add_constraints=["追加约束"]),
        "任务状态可追加用户约束",
    )
    check(
        state.constraints == ["保留用户约束", "追加约束"],
        "任务状态追加后保留原约束",
    )


def test_workspace_history_and_references() -> None:
    work = PROBE / "workspace_history"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    ws = ResearchWorkspace(session_id="ses_ws", path=work / "ws.json")
    first = evidence_registry.add(
        ws,
        evidence_class="literature",
        key="PMID-1",
        source="文献",
        supports=["hyp#1"],
    )
    second = evidence_registry.add(
        ws,
        evidence_class="prediction",
        key="dock-1",
        source="计算预测",
        refutes=["hyp#1"],
    )
    verdict = review_hypothesis(ws, "hyp#1")
    check(verdict.verdict == "revise", "支持与反证冲突时要求修订")
    check(verdict.status == "inconclusive", "弱证据冲突不直接结案")
    check(len(verdict.support) == 1 and len(verdict.refute) == 1, "多个来源分别计入支持与反证")
    summary_text = evidence_registry.summary([first, second])
    check(
        "文献" in summary_text and "预测" in summary_text and "1 条" in summary_text,
        "证据摘要统计多个来源",
    )

    updated = ws.link(first.id, "reports/old.md")
    check(updated.version == 2, "更新引用会升版本")
    old_rows = ws.history(first.id)
    check(len(old_rows) == 1 and old_rows[0]["version"] == 1, "保留输入旧版本快照")
    check(old_rows[0]["refs"] == [], "旧版本快照保留更新前的引用")
    change = ws.record_input_change(
        first.id,
        old_version=1,
        new_version=2,
        old_fingerprint="fp-old",
        new_fingerprint="fp-new",
        affected=["hyp#1"],
        preserved_refs=["artifact#9"],
        reason="文献更新",
        session_id="ses_ws",
        old_snapshot=old_rows[0],
    )
    check(change["affected"] == ["hyp#1"], "记录输入变更受影响关系")
    check(change["old_snapshot"]["version"] == 1, "输入变更保留原始版本内容")
    ws.save()
    reloaded = ResearchWorkspace(session_id="ses_ws", path=work / "ws.json")
    check(reloaded.load(), "工作区可重载")
    check(reloaded.input_changes(first.id) == ws.input_changes(first.id), "输入变更随盘保留")
    check(reloaded.history(first.id) == old_rows, "对象旧版本随盘保留")
    check(reloaded.accesses() == [] and reloaded.adoptions() == [], "未访问未采纳保持空表")

    ledger = SessionLedger(session_id="ses_refs", snapshot_path=work / "ledger.json")
    source_file = work / "source.txt"
    source_file.write_text("内容\n", encoding="utf-8")
    handle = ledger.add("artifact", path=source_file, summary="来源")
    ok = references.resolve(str(handle.handle), ledger, reloaded)
    check(not isinstance(ok, str), "有效登记条目可作为引用")
    ledger.invalidate(handle.handle, "输入变更", cascade=False)
    rejected = references.resolve(str(handle.handle), ledger, reloaded)
    check(isinstance(rejected, str) and "不能作为证据" in rejected, "失效登记条目不能作为证据")
    reloaded.retire(first.id)
    retired = references.resolve(first.id, ledger, reloaded)
    check(isinstance(retired, str) and "已停用" in retired, "停用对象不能作为证据")


def test_lineage_invalidation_and_old_report() -> None:
    work = PROBE / "lineage"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    ledger = SessionLedger(
        session_id="ses_lineage",
        snapshot_path=work / "ledger.json",
        link_current_receptor=False,
    )

    def artifact(name: str, parents=(), status: str = "active"):
        path = work / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "data.txt").write_text(name, encoding="utf-8")
        return ledger.add(
            "artifact",
            path=path,
            summary=name,
            parents=list(parents),
            status=status,
        )

    root = artifact("root")
    independent = artifact("independent")
    middle = artifact("middle", parents=[root.handle])
    leaf = artifact("leaf", parents=[middle.handle])
    multi = artifact("multi", parents=[middle.handle, independent.handle])
    provisional = artifact("provisional", parents=[multi.handle], status="provisional")
    ind_provisional = artifact(
        "ind_provisional", parents=[independent.handle], status="provisional"
    )
    markdown = "# 旧报告\n\n结论：上游版本一。\n"
    report = save_report(
        ledger,
        title="输入变更前的报告",
        markdown=markdown,
        role="research",
        evidence_refs=[str(leaf.handle)],
        root=work / "reports",
        created_at=1700000200.0,
    )
    ledger.invalidate(root.handle, "输入变更", cascade=False)
    error = expect(
        lambda: ledger.revalidate(provisional.handle, "核对上游"),
        LedgerError,
        "祖先失效阻止下游恢复",
    )
    check("上游已失效" in error, "拒绝原因点明祖先")
    restored = ledger.revalidate(ind_provisional.handle, "独立来源核对")
    check(restored.status == "active", "独立节点不受无关祖先失效影响")

    ledger.invalidate(root.handle, "输入再次变更", cascade=True)
    check(
        ledger.get(middle.handle).status == "invalidated"
        and ledger.get(leaf.handle).status == "invalidated"
        and ledger.get(multi.handle).status == "invalidated",
        "级联失效覆盖中间层与多父节点",
    )
    check(ledger.get(independent.handle).status == "active", "独立节点不随级联失效")
    expect(
        lambda: read_report(report.handle, ledger, root=work / "reports"),
        ReportError,
        "失效报告默认拒绝读取",
    )
    historical = read_report(
        report.handle,
        ledger,
        root=work / "reports",
        include_inactive=True,
    )
    check(historical.markdown == markdown, "祖先失效后仍保留旧报告原文")
    check(historical.evidence_refs == report.evidence_refs, "旧报告保留原依据引用")
    check(
        (report.directory / MARKDOWN_FILE).read_text(encoding="utf-8") == markdown,
        "旧报告文件未被改写",
    )


def test_report_verification_and_manifest() -> None:
    work = PROBE / "reporting"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    reports = work / "reports"
    ledger = SessionLedger(
        session_id="ses_report",
        snapshot_path=work / "ledger.json",
        link_current_receptor=False,
    )
    source_a = work / "a.txt"
    source_b = work / "b.txt"
    source_a.write_text("来源 A\n", encoding="utf-8")
    source_b.write_text("来源 B\n", encoding="utf-8")
    a = ledger.add("artifact", path=source_a, summary="来源 A")
    b = ledger.add("artifact", path=source_b, summary="来源 B")
    markdown = (
        "# 研究报告\n\n"
        "结论：候选 A 抑制活性。\n"
        "证据：IC50 < 100 nM。\n"
    )
    candidate = _candidate(
        "p1",
        "候选 A 通过铰链区结合抑制活性。",
        "候选 A 抑制活性。",
        "第 3 行",
        [str(a.handle), str(b.handle)],
    )
    report = save_report(
        ledger,
        title="同名报告",
        markdown=markdown,
        role="research",
        evidence_refs=[str(a.handle), str(b.handle)],
        candidates=[candidate],
        root=reports,
        created_at=1700000300.0,
    )
    check(report.version == 1 and bool(report.content_fingerprint), "报告记录版本与原文指纹")
    check(report.evidence_refs == (str(a.handle), str(b.handle)), "报告保留多个显式来源")
    entry = ledger.get(report.handle)
    check(
        [str(item) for item in entry.parents] == [str(a.handle), str(b.handle)],
        "多个来源写入血缘",
    )
    loaded = read_report(report.handle, ledger, root=reports)
    check(loaded.markdown == markdown and loaded.candidates[0]["proposal_id"] == "p1", "候选与原文可复核读取")

    second = save_report(
        ledger,
        title="同名报告",
        markdown="# 同名第二份\n\n普通解释保留原文。\n",
        role="research",
        evidence_refs=[str(a.handle)],
        root=reports,
        created_at=1700000301.0,
    )
    check(second.handle != report.handle and second.directory != report.directory, "同名报告生成独立记录")
    check(read_report(report.handle, ledger, root=reports).markdown == markdown, "同名保存不覆盖旧报告")
    check("普通解释保留原文" in read_report(second.handle, ledger, root=reports).markdown, "无候选报告仍保存普通解释")

    expect(
        lambda: save_report(
            ledger,
            title="缺摘录",
            markdown=markdown,
            role="research",
            candidates=[{"proposal_id": "x", "claim": "缺字段"}],
            root=reports,
        ),
        ReportError,
        "候选缺原文摘录与位置被拒",
    )
    expect(
        lambda: save_report(
            ledger,
            title="位置错误",
            markdown=markdown,
            role="research",
            candidates=[
                _candidate(
                    "p_bad_loc",
                    "位置对不上。",
                    "候选 A 抑制活性。",
                    "第 4 行",
                    [str(a.handle)],
                )
            ],
            root=reports,
        ),
        ReportError,
        "候选摘录与位置不一致被拒",
    )

    tampered = save_report(
        ledger,
        title="原文会变化",
        markdown=markdown,
        role="research",
        evidence_refs=[str(a.handle)],
        candidates=[candidate],
        root=reports,
        created_at=1700000302.0,
    )
    (tampered.directory / MARKDOWN_FILE).write_text(
        markdown + "\n追加内容。\n", encoding="utf-8"
    )
    error = expect(
        lambda: read_report(tampered.handle, ledger, root=reports),
        ReportError,
        "原文变化后读取被拒",
    )
    check("指纹" in error or "原文已变化" in error, "原文变化错误原因明确")


async def test_access_versus_references_and_adoption() -> None:
    work = PROBE / "adopt"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    reports = work / "reports"
    ledger = SessionLedger(
        session_id="ses_root",
        snapshot_path=work / "ledger.json",
        link_current_receptor=False,
    )
    source_file = work / "source.txt"
    source_file.write_text("上游来源\n", encoding="utf-8")
    source = ledger.add("artifact", path=source_file, summary="上游来源")
    markdown = (
        "# 采纳报告\n\n"
        "结论：候选 A 抑制活性。\n"
        "证据：IC50 < 100 nM。\n"
    )
    candidate = _candidate(
        "p1",
        "候选 A 通过铰链区结合抑制活性。",
        "候选 A 抑制活性。",
        "第 3 行",
        [str(source.handle)],
    )
    report = save_report(
        ledger,
        title="采纳报告",
        markdown=markdown,
        session_id="ses_root",
        role="research",
        task_id="task-1",
        evidence_refs=[str(source.handle)],
        candidates=[candidate],
        root=reports,
        created_at=1700000400.0,
    )
    report_entry = ledger.get(report.handle)
    original_report_dir = reporting_store.report_root
    reporting_store.report_root = lambda: reports
    try:
        ws = ResearchWorkspace(session_id="ses_root", path=work / "ws.json")
        root_session = Session(
            id="ses_root",
            task_id="task-1", campaign_revision=1,
        )
        ledger_before_read = json.dumps(ledger.as_dict(), sort_keys=True)
        read = await ReadReportTool().execute(
            {"handle": report.handle},
            context=ledger,
            session=root_session,
            workspace=ws,
        )
        check(not read.failed and "候选 A 抑制活性" in read.output, "报告读取成功")
        check(
            json.dumps(ledger.as_dict(), sort_keys=True) == ledger_before_read,
            "读取不改登记表",
        )
        check(
            ledger.get(report.handle).meta.get("evidence_refs") == [str(source.handle)],
            "读取不改显式引用",
        )
        accesses = ws.accesses(report.handle)
        check(len(accesses) == 1 and accesses[0]["kind"] == "read_report", "读取写入执行访问记录")
        check(
            accesses[0]["session_id"] == "ses_root" and accesses[0]["version"] == 1,
            "访问记录带会话与版本",
        )
        check(ws.adoptions() == [], "访问记录不等于正式采纳")
        check(
            read_report(report.handle, ledger, root=reports).evidence_refs
            == (str(source.handle),),
            "访问记录不污染报告显式引用",
        )
        reloaded = ResearchWorkspace(session_id="ses_root", path=work / "ws.json")
        check(reloaded.load() and len(reloaded.accesses(report.handle)) == 1, "执行访问随盘保存")
    finally:
        reporting_store.report_root = original_report_dir

    auth_session = Session(
        id="ses_root",
        task_id="task-1", campaign_revision=1,
    )
    record = authorization.create(
        auth_session,
        "adopt_hypothesis",
        {},
        tools=("adopt_hypothesis",),
    )
    record["scope"] = {
        **record["scope"],
        "report_ref": report.handle,
        "report_version": report.version,
        "content_fingerprint": report.content_fingerprint,
        "proposal_ids": ["p1"],
    }
    authorization.grant(auth_session, record)
    state = TaskState()
    ws_auth = ResearchWorkspace(session_id="ses_root", path=work / "ws-auth.json")
    ledger_before_adopt = json.dumps(ledger.as_dict(), sort_keys=True)
    before_hypotheses = [item.to_dict() for item in state.hypotheses]
    adopted = await AdoptHypothesisTool().execute(
        {"report": report.handle, "proposals": ["p1"]},
        context=ledger,
        task_state=state,
        workspace=ws_auth,
        session=auth_session,
    )
    check(not adopted.failed, f"有授权正式采纳成功：{adopted.output}")
    check(
        json.dumps(ledger.as_dict(), sort_keys=True) == ledger_before_adopt,
        "正式采纳不修改登记表",
    )
    check(before_hypotheses == [], "采纳前没有正式假设")
    check(len(state.hypotheses) == 1 and state.hypotheses[0].id == "hyp#1", "采纳后新增一条正式假设")
    check(
        state.hypotheses[0].origin_refs == [str(report.handle), "p1"],
        "正式假设记录报告与提案来源",
    )
    adoptions = ws_auth.adoptions(report_ref=report.handle)
    check(len(adoptions) == 1 and adoptions[0]["proposal_id"] == "p1", "正式采纳单独记录")
    check(
        adoptions[0]["report_version"] == report.version
        and adoptions[0]["content_fingerprint"] == report.content_fingerprint
        and adoptions[0]["authorization_id"] == record["authorization_id"],
        "采纳记录保留版本、指纹与授权",
    )
    check(ws_auth.accesses() == [], "正式采纳不冒充执行访问")
    check(adopted.meta.get("report_version") == report.version, "采纳输出带报告版本")
    reloaded_ws = ResearchWorkspace(session_id="ses_root", path=work / "ws-auth.json")
    check(reloaded_ws.load() and len(reloaded_ws.adoptions()) == 1, "正式采纳记录随盘保留")

    after_hypotheses = [item.to_dict() for item in state.hypotheses]
    duplicate = await expect_tool_error(
        lambda: AdoptHypothesisTool().execute(
            {"report": report.handle, "proposals": ["p1"]},
            context=ledger,
            task_state=state,
            workspace=ws_auth,
            session=auth_session,
        ),
        "重复采纳被拒",
    )
    check("重复采纳" in duplicate or "已经是正式假设" in duplicate, "重复采纳说明原因")
    check([item.to_dict() for item in state.hypotheses] == after_hypotheses, "重复采纳不增加假设")
    check(len(ws_auth.adoptions()) == 1, "重复采纳不增加采纳记录")
    fresh_state = TaskState()
    duplicate_after_clear = await expect_tool_error(
        lambda: AdoptHypothesisTool().execute(
            {"report": report.handle, "proposals": ["p1"]},
            context=ledger,
            task_state=fresh_state,
            workspace=ws_auth,
            session=auth_session,
        ),
        "工作区已记录时清空假设也不能重复采纳",
    )
    check("重复采纳" in duplicate_after_clear, "工作区防重复原因明确")
    check(fresh_state.hypotheses == [], "重复采纳失败不写新状态")

    no_auth_session = Session(
        id="ses_root",
        task_id="task-1", campaign_revision=1,
    )
    ws_no_auth = ResearchWorkspace(session_id="ses_root", path=work / "ws-noauth.json")
    state_no_auth = TaskState()
    denied = await expect_tool_error(
        lambda: AdoptHypothesisTool().execute(
            {"report": report.handle, "proposals": ["p1"]},
            context=ledger,
            task_state=state_no_auth,
            workspace=ws_no_auth,
            session=no_auth_session,
        ),
        "无授权正式采纳被拒",
    )
    check("未授权" in denied, "无授权原因明确")
    check(state_no_auth.hypotheses == [] and ws_no_auth.adoptions() == [], "无授权失败整批不写")

    revoked_session = Session(
        id="ses_root",
        task_id="task-1", campaign_revision=1,
    )
    revoked_record = _authorize(revoked_session, report, ["p1"])
    authorization.revoke(revoked_session, revoked_record["authorization_id"])
    state_revoked = TaskState()
    ws_revoked = ResearchWorkspace(session_id="ses_root", path=work / "ws-revoked.json")
    revoked_error = await expect_tool_error(
        lambda: AdoptHypothesisTool().execute(
            {"report": report.handle, "proposals": ["p1"]},
            context=ledger,
            task_state=state_revoked,
            workspace=ws_revoked,
            session=revoked_session,
        ),
        "撤销授权后正式采纳被拒",
    )
    check("未授权" in revoked_error, "撤销授权拒绝原因明确")
    check(state_revoked.hypotheses == [] and ws_revoked.adoptions() == [], "撤销授权失败不写")

    expired_session = Session(
        id="ses_root",
        task_id="task-1", campaign_revision=1,
    )
    _authorize(
        expired_session,
        report,
        ["p1"],
        expires_at="2000-01-01T00:00:00+00:00",
    )
    state_expired = TaskState()
    ws_expired = ResearchWorkspace(session_id="ses_root", path=work / "ws-expired.json")
    await expect_tool_error(
        lambda: AdoptHypothesisTool().execute(
            {"report": report.handle, "proposals": ["p1"]},
            context=ledger,
            task_state=state_expired,
            workspace=ws_expired,
            session=expired_session,
        ),
        "过期授权正式采纳被拒",
    )
    check(state_expired.hypotheses == [] and ws_expired.adoptions() == [], "过期授权失败不写")

    version_session = Session(
        id="ses_root",
        task_id="task-1", campaign_revision=1,
    )
    _authorize(version_session, report, ["p1"], report_version=2)
    state_version = TaskState()
    ws_version = ResearchWorkspace(session_id="ses_root", path=work / "ws-version.json")
    await expect_tool_error(
        lambda: AdoptHypothesisTool().execute(
            {"report": report.handle, "proposals": ["p1"]},
            context=ledger,
            task_state=state_version,
            workspace=ws_version,
            session=version_session,
        ),
        "授权范围版本不符被拒",
    )
    check(state_version.hypotheses == [] and ws_version.adoptions() == [], "版本不符失败不写")


async def test_candidate_gaps_and_adoption() -> None:
    work = PROBE / "candidate_compat"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    reports = work / "reports"
    ledger = SessionLedger(
        session_id="ses_compat",
        snapshot_path=work / "ledger.json",
        link_current_receptor=False,
    )
    source_file = work / "source.txt"
    source_file.write_text("来源\n", encoding="utf-8")
    source = ledger.add("artifact", path=source_file, summary="来源")
    markdown = "# 缺口报告\n\n结论：候选 B 有效。\n"
    incomplete = _candidate(
        "p_gap",
        "候选 B 主张。",
        "候选 B 有效。",
        "第 3 行",
        [str(source.handle)],
    )
    incomplete.pop("mechanism")
    report = save_report(
        ledger,
        title="缺口报告",
        markdown=markdown,
        role="research",
        evidence_refs=[str(source.handle)],
        candidates=[incomplete],
        root=reports,
        created_at=1700000500.0,
    )
    session = Session(id="ses_compat", task_id="task-gap", campaign_revision=1)
    _authorize(session, report, ["p_gap"])
    state = TaskState()
    ws = ResearchWorkspace(session_id="ses_compat", path=work / "ws.json")
    message = await expect_tool_error(
        lambda: AdoptHypothesisTool().execute(
            {"report": report.handle, "proposals": ["p_gap"]},
            context=ledger,
            task_state=state,
            workspace=ws,
            session=session,
        ),
        "候选缺字段时正式采纳被拒",
    )
    check("缺少字段" in message, "缺字段拒绝原因明确")
    check(state.hypotheses == [] and ws.adoptions() == [], "缺字段失败整批不写")

    source_invalidated_path = work / "source2.txt"
    source_invalidated_path.write_text("来源 2\n", encoding="utf-8")
    source_invalidated = ledger.add("artifact", path=source_invalidated_path, summary="将失效")
    fine = _candidate(
        "p_live",
        "候选 C 主张。",
        "候选 C 有效。",
        "第 3 行",
        [str(source_invalidated.handle)],
    )
    live_markdown = "# 引用\n\n候选 C 有效。\n"
    live_report = save_report(
        ledger,
        title="引用将失效",
        markdown=live_markdown,
        role="research",
        evidence_refs=[str(source.handle)],
        candidates=[fine],
        root=reports,
        created_at=1700000501.0,
    )
    live_session = Session(id="ses_compat", task_id="task-live", campaign_revision=1)
    _authorize(live_session, live_report, ["p_live"])
    live_state = TaskState()
    live_ws = ResearchWorkspace(session_id="ses_compat", path=work / "ws-live.json")
    ledger.invalidate(source_invalidated.handle, "来源失效", cascade=False)
    ref_error = await expect_tool_error(
        lambda: AdoptHypothesisTool().execute(
            {"report": live_report.handle, "proposals": ["p_live"]},
            context=ledger,
            task_state=live_state,
            workspace=live_ws,
            session=live_session,
        ),
        "证据引用失效后正式采纳被拒",
    )
    check("不能作为证据" in ref_error, "失效引用拒绝原因明确")
    check(live_state.hypotheses == [] and live_ws.adoptions() == [], "失效引用失败不写")



def test_memory_nature_and_source_reload() -> None:
    work = PROBE / "memory"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    now = time.time()
    (work / ".vsmemory").mkdir(parents=True, exist_ok=True)
    current = {
        "version": 1,
        "entries": [
            {
                "id": "mem_infer",
                "kind": "fact",
                "text": "受体来自 4HJO 的推断结论",
                "source": "agent:literature",
                "nature": "inference",
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "mem_fact",
                "kind": "fact",
                "text": "受体路径在 receptor.pdb",
                "source": "agent:user",
                "nature": "fact",
                "created_at": now,
                "updated_at": now,
            },
        ],
    }
    (work / ".vsmemory" / "entries.json").write_text(
        json.dumps(current, ensure_ascii=False), encoding="utf-8"
    )
    store = MemoryStore(work)
    check(store.load(), "当前记忆快照可读")
    infer = store.entries["mem_infer"]
    fact = store.entries["mem_fact"]
    check(infer.nature == "inference", "当前推断性质保留")
    check(fact.nature == "fact", "当前事实性质保留")
    check("[推断]" in store.render_line(infer), "推断渲染带推断标记")
    check(not store.render_line(infer).startswith("- [事实]"), "推断不冒充事实标记")
    check("agent:literature" in store.render_line(infer), "推断渲染保留来源")
    check("[事实]" in store.render_line(fact), "普通事实渲染保持事实标记")
    check("性质 推断" in store.describe_line(infer), "记忆详情显示信息性质")
    check("来源 agent:literature" in store.describe_line(infer), "记忆详情保留来源")
    tool = RememberTool(store)
    receptor_file = work / "receptor.pdb"
    receptor_file.write_text("ATOM      1  N   ALA A   1\n", encoding="utf-8")
    result = asyncio.run(
        tool.run(
            {
                "text": "新推断：结合位点靠近铰链区 12A",
                "nature": "inference",
                "source_type": "literature",
                "refs": ["receptor.pdb"],
            }
        )
    )
    check("已记住" in result.output, "记忆工具接受信息性质")
    store.save()
    reloaded = MemoryStore(work)
    check(reloaded.load(), "记忆可重载")
    check(reloaded.entries["mem_infer"].nature == "inference", "重载后推断仍标推断")
    check(reloaded.entries["mem_infer"].source == "agent:literature", "重载后来源保留")
    tool_entry = next(item for item in reloaded.entries.values() if "12A" in item.text)
    check(tool_entry.nature == "inference", "工具写入的推断重载后仍为推断")
    check(tool_entry.source == "agent:literature", "工具写入的来源保留")
    event = Event(
        id="evt_mem",
        title="受体准备",
        summary="拿到 4HJO 结构",
        steps=[Step(seq=1, intent="取结构", result="完成 · 4HJO")],
    )
    applied = extractor.apply(
        store,
        event,
        {"memories": [{"text": "抽取结论：受体来自 4HJO 的 A 链", "kind": "fact"}]},
        session_id="ses_mem",
    )
    check(applied["written"] == 1, "抽取写入一条")
    extracted = next(
        item for item in store.entries.values() if "抽取结论" in item.text
    )
    check(extracted.nature == "inference" and extracted.source == "local-extractor", "抽取结果标为推断并保留来源")
    store.save()
    again = MemoryStore(work)
    check(again.load(), "抽取后记忆可再次重载")
    check(
        next(item for item in again.entries.values() if "抽取结论" in item.text).nature
        == "inference",
        "抽取推断重载后不变成事实",
    )


def test_trace_redaction_and_history() -> None:
    work = PROBE / "trace"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    bus = EventBus()
    writer = TraceWriter(bus, lambda _sid: "ses_trace", work)
    writer.start()
    bus.publish(
        "decision.recorded",
        {
            "session_id": "ses_trace",
            "message_id": "msg_visible",
            "decision": "选择 A 方案",
            "tool_result": {"name": "dock", "output": "score -8.2"},
            "version": 3,
            "reasoning": "私有思维过程",
            "nested": {
                "thinking": "隐藏推理",
                "api_key": "sk-secret1234567890",
                "plan": "可见计划",
            },
            "authorization": "Bearer abcdef123456",
            "file_content": "无关文件正文",
            "note": "api_key=sk-secret1234567890 其余",
        },
    )
    path = writer.current_path()
    writer.stop()
    text = path.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in text.splitlines()]
    payload = rows[-1]["payload"]
    check(payload["message_id"] == "msg_visible", "trace 保留可见消息编号")
    check(payload.get("decision") == "选择 A 方案", "trace 记录可见决策说明")
    check(payload.get("tool_result", {}).get("output") == "score -8.2", "trace 记录工具结果")
    check(payload.get("version") == 3, "trace 记录版本")
    check(payload["nested"].get("plan") == "可见计划", "trace 保留嵌套可见字段")
    check("reasoning" not in payload and "authorization" not in payload, "trace 不记录私有推演与授权字段")
    check("thinking" not in payload["nested"], "trace 递归移除私有思维字段")
    check("api_key" not in payload["nested"], "trace 递归移除密钥字段")
    check("file_content" not in payload, "trace 不记录无关文件正文")
    for forbidden in ("私有思维过程", "隐藏推理", "sk-secret1234567890", "abcdef123456", "无关文件正文"):
        check(forbidden not in text, f"trace 不出现敏感内容：{forbidden}")
    check("[已隐去]" in payload.get("note", ""), "行内密钥赋值被隐去")

    session = Session(id="ses_hist")
    session.events = [
        Event(
            id="evt_0001",
            topic_index=1,
            title="确定口袋",
            summary="口袋中心 12,8,20",
            steps=[
                Step(seq=1, intent="分析口袋", result="找到 3 个口袋", tools=["pocket"])
            ],
            step_start=1,
            step_end=3,
        )
    ]
    history = asyncio.run(
        SearchHistoryTool().run({"session": session, "query": "口袋"})
    )
    check("evt_0001" in history.output and "口袋中心 12,8,20" in history.output, "历史命中给出结论")
    check("位置：" in history.output and "recall_event" in history.output, "历史命中保留原文位置")


def main() -> None:
    PROBE.mkdir(parents=True, exist_ok=True)
    test_outcome_and_report_fields()
    test_workspace_history_and_references()
    test_lineage_invalidation_and_old_report()
    test_report_verification_and_manifest()
    asyncio.run(test_access_versus_references_and_adoption())
    asyncio.run(test_candidate_gaps_and_adoption())
    test_memory_nature_and_source_reload()
    test_trace_redaction_and_history()
    print(f"VSA5A 通过 {len(CHECKS)} 项")
    for label in CHECKS:
        print(f"- {label}")


if __name__ == "__main__":
    main()
