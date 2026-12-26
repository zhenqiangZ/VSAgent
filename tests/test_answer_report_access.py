"""回归：SAR 过程段不截断正式回答；父会话可读本家族子报告；任务环境提示登记路径可读性。"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.domain.listing import RegistryTool  # noqa: E402
from vsagent.core.agent.execution import reports as reports_module  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.pocket_scope import scope_for  # noqa: E402
from vsagent.core.agent.execution.workspace import workspace_for  # noqa: E402
from vsagent.core.agent.roles.profiles import profile  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.tools import ReadTool  # noqa: E402
from vsagent.core.models import Message, Part, PartRole, PartType, Session  # noqa: E402


def _rmtree(path: Path) -> None:
    def _onerror(func, name, _exc):
        try:
            os.chmod(name, 0o755)
            func(name)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_onerror)


def _message(*parts: Part) -> Message:
    message = Message(role="assistant", session_id="ses_probe")
    for part in parts:
        message.add_part(part)
    return message


def check_mark_answer_skips_sar() -> None:
    message = _message(
        Part(type=PartType.TEXT, text="过程草稿"),
        Part(type=PartType.STEP_FINISH, role=PartRole.RUNTIME, text="1 · 1 tok"),
        Part(type=PartType.TOOL, tool_name="bash", tool_output="ok"),
        Part(type=PartType.TEXT, text="最终正文"),
        Part(type=PartType.SAR, text="检索 · 轮末整理"),
        Part(type=PartType.SAR, text="核对 · 通过"),
        Part(type=PartType.STEP_FINISH, role=PartRole.RUNTIME, text="2 · 2 tok"),
    )
    AgentLoop._mark_answer(message)
    roles = [part.role for part in message.parts if part.type is PartType.TEXT]
    if roles != [PartRole.PROGRESS, PartRole.FINAL_ANSWER]:
        raise AssertionError(f"SAR 之后的正文应标成最终回答，草稿仍是过程：{roles}")

    session = Session(id="ses_probe_answer", title="调研", agent_role="research")
    session.add_message(
        _message(
            Part(type=PartType.TEXT, text="完整结论。"),
            Part(type=PartType.SAR, text="检索 · 轮末整理"),
            Part(type=PartType.STEP_FINISH, role=PartRole.RUNTIME, text="1 · 1 tok"),
        )
    )
    AgentLoop._mark_answer(session.messages[-1])
    built = reports_module.build(session, profile("research"), task_id="task_probe")
    if built.report.answer != "完整结论。" or built.report.task_status != "completed":
        raise AssertionError(
            f"最终正文应进入报告且任务完成：{built.report.answer!r} / {built.report.task_status}"
        )


def check_parent_scope_reads_report() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="vsa-report-access-", dir=str(ROOT / ".probe")))
    old_root = reports_module.report_root
    old_workspaces = os.environ.get("VSA_WORKSPACES_ROOT")
    try:
        reports_module.report_root = lambda: tmp / "reports"
        os.environ["VSA_WORKSPACES_ROOT"] = str(tmp / "workspaces")
        root = Session(
            id="ses_probe_root",
            title="根",
            workspace_mode="task",
            task_id="task_root",
            task_attempt=1,
        )
        child = Session(
            id="ses_probe_child",
            title="子",
            parent_id=root.id,
            root_id=root.id,
            depth=1,
            workspace_mode="task",
            task_id="task_child",
            task_attempt=1,
            agent_role="research",
        )
        report = reports_module.report_root() / root.id / "ses_probe_child.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# 子报告\n\n结论行\n", encoding="utf-8")

        root_scope = scope_for(root, ROOT)
        if not root_scope.permitted("read", {"path": str(report)})[0]:
            raise AssertionError("父会话应能读取本家族子报告目录")
        other = reports_module.report_root() / "ses_other" / "x.md"
        if root_scope.permitted("read", {"path": str(other)})[0]:
            raise AssertionError("不能读取其他家族报告目录")
        child_scope = scope_for(child, ROOT)
        if child_scope.permitted("read", {"path": str(report)})[0]:
            raise AssertionError("子会话不继承父会话的报告读取范围")

        read = asyncio.run(ReadTool().execute({"path": str(report)}, session=root))
        if read.failed or "结论行" not in read.output:
            raise AssertionError(f"父会话应能直接 read 报告：{read.failed} {read.output[:80]}")
    finally:
        reports_module.report_root = old_root
        if old_workspaces is None:
            os.environ.pop("VSA_WORKSPACES_ROOT", None)
        else:
            os.environ["VSA_WORKSPACES_ROOT"] = old_workspaces
        _rmtree(tmp)


def check_registry_path_display() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="vsa-registry-path-", dir=str(ROOT / ".probe")))
    old_workspaces = os.environ.get("VSA_WORKSPACES_ROOT")
    try:
        os.environ["VSA_WORKSPACES_ROOT"] = str(tmp / "workspaces")
        root = Session(
            id="ses_probe_registry",
            title="根",
            workspace_mode="task",
            task_id="task_registry",
            task_attempt=1,
        )
        source = tmp / "host-input.csv"
        source.write_text("a,1\n", encoding="utf-8")
        ledger = SessionLedger(
            session_id=root.family_id, snapshot_path=tmp / "ledger.json"
        )
        entry = ledger.add(
            "artifact",
            path=source,
            summary="输入表",
            fingerprint="fp-probe",
            link_current_receptor=False,
        )
        host_only = tmp / "host-only.json"
        host_only.write_text("{}\n", encoding="utf-8")
        hidden = ledger.add(
            "artifact",
            path=host_only,
            summary="仅登记对象",
            fingerprint="fp-hidden",
            link_current_receptor=False,
        )
        root.input_refs = {"table": str(entry.handle)}
        root.input_specs = {"table": {"description": "输入表", "assets": ["source"], "required": True}}
        workspace_for(root, ledger=ledger)
        tool = RegistryTool()
        mapped = asyncio.run(
            tool.execute(
                {"handles": [str(entry.handle)]}, context=ledger, session=root
            )
        )
        if mapped.failed or "本次输入副本，只读" not in mapped.output:
            raise AssertionError(f"任务输入应显示 inputs 下的副本：{mapped.output}")
        if str(source) in mapped.output:
            raise AssertionError(f"已挂载输入不应再提示宿主路径：{mapped.output}")
        annotated = asyncio.run(
            tool.execute(
                {"handles": [str(hidden.handle)]}, context=ledger, session=root
            )
        )
        if annotated.failed or "当前任务环境不可直接读取" not in annotated.output:
            raise AssertionError(f"未挂载的登记路径应标注不可读：{annotated.output}")
    finally:
        if old_workspaces is None:
            os.environ.pop("VSA_WORKSPACES_ROOT", None)
        else:
            os.environ["VSA_WORKSPACES_ROOT"] = old_workspaces
        _rmtree(tmp)


def main() -> None:
    (ROOT / ".probe").mkdir(parents=True, exist_ok=True)
    check_mark_answer_skips_sar()
    check_parent_scope_reads_report()
    check_registry_path_display()
    print("通过 3 组回归检查")


if __name__ == "__main__":
    main()
