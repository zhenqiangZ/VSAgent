"""bash 文件证据、生命周期路径折叠、元数据压缩与收尾提示回归（离线）。"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import (  # noqa: E402
    Message,
    Part,
    PartRole,
    PartType,
    Session,
    TOOL_META_LIMIT,
    ToolStatus,
)
from vsagent.core.agent.execution.loop import (  # noqa: E402
    AgentLoop,
    closing_bash_alternative,
    closing_delivery_notice,
    closing_hint,
)
from vsagent.core.agent.execution.pocket_scope import (  # noqa: E402
    PocketScope,
    scope_for,
    workspace_snapshot,
)
from vsagent.core.agent.execution.read_cache import ReadCache  # noqa: E402
from vsagent.core.agent.execution.result_projection import (  # noqa: E402
    ResultMeta,
    build_recovery_notice,
    project_text,
)
from vsagent.core.agent.execution.result_store import ResultStore  # noqa: E402
from vsagent.core.agent.execution import reports  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy  # noqa: E402
from vsagent.core.agent.planning.context import ContextBundle  # noqa: E402
from vsagent.core.agent.planning.context_lifecycle import (  # noqa: E402
    lifecycle_for_session,
    prepare_context_lifecycle,
)
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.roles.profiles import profile  # noqa: E402
from vsagent.core.agent.roles.prompt import program_execution_discipline  # noqa: E402
from vsagent.core.agent.tools import BashTool, ToolRegistry  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def make_session(sid: str) -> Session:
    session = Session(id=sid, task_id="task_bash_life", task_attempt=1)
    user = Message(role="user", session_id=sid)
    user.add_part(Part(type=PartType.TEXT, text="请分析并交付结果"))
    session.add_message(user)
    return session


def add_tool(
    session: Session,
    part_id: str,
    tool_name: str,
    *,
    output: str = "done",
    status: ToolStatus = ToolStatus.COMPLETED,
    meta: dict[str, Any] | None = None,
    input_data: dict[str, Any] | None = None,
) -> Part:
    message = Message(role="assistant", session_id=session.id)
    message.add_part(Part(type=PartType.STEP_START, text="1 · test"))
    part = Part(
        id=part_id,
        type=PartType.TOOL,
        tool_name=tool_name,
        tool_status=status,
        tool_input=dict(input_data or {}),
        tool_output=output,
        tool_meta=dict(meta or {}),
    )
    message.add_part(part)
    session.add_message(message)
    return part


def check_metadata_compaction() -> None:
    part = Part(
        type=PartType.TOOL,
        tool_name="bash",
        tool_status=ToolStatus.COMPLETED,
        tool_output="x",
    )
    part.tool_meta = {
        "sandbox": "s" * 5000,
        "runtime": "r" * 5000,
        "summary": "好" * 1200,
        "work_paths": [f"work/file_{i}.py" for i in range(80)],
        "output_paths": [f"outputs/out_{i}.md" for i in range(80)],
        "result": {
            "result_id": "result_compact_1",
            "version": "v1:abcd",
            "status": "success",
            "stored": True,
            "recoverable": True,
            "source_complete": True,
            "total_chars": 9000,
            "visible_chars": 4000,
            "read_handle": "result://ses/result_compact_1",
            "format": "text",
            "expiry": "",
            "visible_ranges": [[i, i + 1] for i in range(20)],
            "omitted_ranges": [[i, i + 1] for i in range(20)],
        },
    }
    stored = part.meta_for_state()
    encoded = json.dumps(stored, ensure_ascii=False).encode("utf-8")
    check(len(encoded) <= TOOL_META_LIMIT, f"压缩后元数据不超限：{len(encoded)}")
    check(stored.get("meta_compacted") is True, "超限元数据带压缩标记")
    check(stored.get("result", {}).get("result_id") == "result_compact_1", "压缩后 result_id 仍保留")
    check(stored.get("result", {}).get("recoverable") is True, "压缩后恢复能力字段保留")
    check(stored.get("result", {}).get("ranges_compacted") is True, "超限区间标记 ranges_compacted")
    check(len(stored.get("result", {}).get("visible_ranges", [])) <= 4, "可见区间被截断")
    check("sandbox" not in stored and "runtime" not in stored, "先丢弃低价值大字段")
    small = Part(
        type=PartType.TOOL,
        tool_name="bash",
        tool_status=ToolStatus.COMPLETED,
        tool_output="x",
        tool_meta={"exit_code": 0, "summary": "短"},
    )
    check(small.meta_for_state() == {"exit_code": 0, "summary": "短"}, "未超限元数据原样返回")

    session = make_session("ses_sync_fallback")
    source = add_tool(
        session,
        "prt_sync_big",
        "bash",
        output="\n".join(f"row {i} value {i * 2}" for i in range(300)),
        meta={"result_id": "result_sync", "stored": True, "source_complete": True},
    )
    store = ResultStore()
    ref = store.record_part(session, source)
    source.tool_meta = {
        "result": {
            **ref,
            "visible_ranges": [[0, 2]],
            "omitted_ranges": [[2, 9000]],
            "ranges_compacted": True,
        }
    }
    projection = store.projection(ref["result_id"])
    expected = [list(item) for item in projection.visible_ranges] if projection else []
    loop = object.__new__(AgentLoop)
    loop.read_cache = ReadCache()
    loop.result_store = store
    AgentLoop._sync_result_visibility(
        loop, session, ContextBundle(visible_parts=frozenset({source.id}))
    )
    cached = loop.read_cache._result_visible.get(ref["result_id"])
    check(cached is not None, "可见性同步写入缓存")
    check(
        bool(expected) and cached[0] == expected and cached[0] != [[0, 2]],
        f"range 被压缩时从 ResultStore 兜底取投影区间：{cached}",
    )


def check_snapshot_and_diff() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        work = root / "work"
        outputs = root / "outputs"
        tmp_dir = root / "tmp"
        refs = root / "references"
        for folder in (work, outputs, tmp_dir, refs):
            folder.mkdir(parents=True)
        (work / "run.py").write_text("print(1)\n", encoding="utf-8")
        (outputs / "report.md").write_text("# report\n", encoding="utf-8")
        (tmp_dir / "scratch.txt").write_text("tmp\n", encoding="utf-8")
        outside = root / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        (work / "link.txt").symlink_to(outside)
        scope = PocketScope(
            workspace=root,
            writable=work,
            references=refs,
            inputs=(),
            outputs=outputs,
            tmp=tmp_dir,
        )
        cache: dict[str, tuple[int, int, str]] = {}
        first = workspace_snapshot(scope, cache)
        check(set(first) == {"work/run.py", "outputs/report.md"}, f"快照覆盖 work 与 outputs：{sorted(first)}")
        check("tmp/scratch.txt" not in first and "work/link.txt" not in first, "快照排除 tmp 与符号链接")
        check(bool(cache), "快照写入摘要缓存")
        (outputs / "report.md").write_text("# report v2\n", encoding="utf-8")
        second = workspace_snapshot(scope, cache)
        check(first["outputs/report.md"] != second["outputs/report.md"], "文件改动后摘要更新")

    before = {"work/a.py": "x", "work/old.py": "o"}
    after = {"work/a.py": "y", "work/new.py": "n", "outputs/r.md": "r"}
    meta, suffix = AgentLoop._workspace_diff_fields(before, after, failed=False)
    check(meta["changed_paths"] == ["outputs/r.md", "work/a.py", "work/new.py"], "新增/修改路径进入 changed_paths")
    check(meta["work_paths"] == ["work/a.py", "work/new.py"], "work_paths 为 work 子集")
    check(meta["output_paths"] == ["outputs/r.md"], "output_paths 为 outputs 子集")
    check(meta["created_files"] == ["new.py"], "旧 created_files 保持 work 相对路径")
    check(meta["modified_files"] == ["a.py"], "旧 modified_files 保持 work 相对路径")
    check(meta["deleted_paths"] == ["work/old.py"], "记录删除路径")
    check("本次任务目录新增或修改" in suffix and "outputs/r.md" in suffix, "快照说明写入模型输出")
    _, failed_suffix = AgentLoop._workspace_diff_fields({}, {}, failed=True)
    check(failed_suffix == "", "失败 bash 的无变化不追加成功提示")


def check_lifecycle_bash_rules() -> None:
    session = make_session("ses_life_path")
    add_tool(
        session,
        "prt_b1",
        "bash",
        output="ok",
        meta={
            "work_paths": ["work/a.py"],
            "output_paths": [],
            "changed_paths": ["work/a.py"],
            "result_id": "result_b1",
            "stored": True,
            "source_complete": True,
        },
    )
    add_tool(
        session,
        "prt_b2",
        "bash",
        output="ok",
        meta={
            "work_paths": ["work/a.py"],
            "output_paths": [],
            "changed_paths": ["work/a.py"],
            "result_id": "result_b2",
            "stored": True,
            "source_complete": True,
        },
    )
    lifecycle = lifecycle_for_session(session)
    lifecycle.observe_session(session)
    first = lifecycle.item("tool:prt_b1")
    second = lifecycle.item("tool:prt_b2")
    check(first is not None and first.status == "superseded", "bash 同路径新版本替代旧调用")
    check(second is not None and second.status == "active", "bash 最新版本保持 active")
    first_meta = lifecycle.meta("tool:prt_b1")
    check(first_meta is not None and first_meta.target_paths == ["work/a.py"], "ItemMeta 保留 target_paths")
    check(first_meta is not None and first_meta.fold_reason == "same_path", "旧版本记录 same_path 折叠原因")
    second_meta = lifecycle.meta("tool:prt_b2")
    check(
        second_meta is not None and "写入/修改：work/a.py" in second_meta.summary,
        f"bash 折叠摘要包含写入路径：{second_meta.summary if second_meta else ''}",
    )
    context = prepare_context_lifecycle(session, lifecycle=lifecycle)
    check(context.metrics().get("fold_reasons", {}).get("same_path") == 1, "metrics 统计折叠原因")
    bundle_metrics = context.metrics()
    check(context.fold_by_part_id and "prt_b1" in context.fold_by_part_id, "同路径旧调用进入折叠计划")
    check(bundle_metrics["folded"] == 1, "折叠计划数量正确")

    multi = make_session("ses_life_multi")
    add_tool(
        multi,
        "prt_m1",
        "bash",
        output="first",
        meta={
            "work_paths": ["work/a.py", "work/b.py"],
            "result_id": "result_m1",
            "stored": True,
            "source_complete": True,
        },
    )
    add_tool(
        multi,
        "prt_m2",
        "bash",
        output="second",
        meta={
            "work_paths": ["work/a.py"],
            "result_id": "result_m2",
            "stored": True,
            "source_complete": True,
        },
    )
    multi_lifecycle = lifecycle_for_session(multi)
    multi_lifecycle.observe_session(multi)
    check(multi_lifecycle.item("tool:prt_m1").status == "active", "多路径仅覆盖一个文件时旧项保持 active")
    add_tool(
        multi,
        "prt_m3",
        "bash",
        output="third",
        meta={
            "work_paths": ["work/b.py"],
            "result_id": "result_m3",
            "stored": True,
            "source_complete": True,
        },
    )
    multi_lifecycle.observe_session(multi)
    check(multi_lifecycle.item("tool:prt_m1").status == "superseded", "多路径全部被覆盖后才整体替代")
    check(
        "work/a.py" in multi_lifecycle.item("tool:prt_m1").reason
        and "work/b.py" in multi_lifecycle.item("tool:prt_m1").reason,
        "多路径替代说明列出所有被覆盖路径",
    )

    closed = make_session("ses_life_no_close")
    add_tool(
        closed,
        "prt_prior",
        "bash",
        output="UNIQUE_BASH_FACT",
        meta={
            "work_paths": ["work/probe.py"],
            "result_id": "result_prior",
            "stored": True,
            "source_complete": True,
        },
    )
    add_tool(
        closed,
        "prt_bash_output",
        "bash",
        output="已生成报告",
        meta={
            "work_paths": [],
            "output_paths": ["outputs/report.md"],
            "changed_paths": ["outputs/report.md"],
            "result_id": "result_bash_output",
            "stored": True,
            "source_complete": True,
        },
    )
    closed_lifecycle = lifecycle_for_session(closed)
    closed_lifecycle.observe_session(closed)
    check(closed_lifecycle.item("tool:prt_prior").status == "active", "bash 写 outputs 不自动折叠无关旧结果")
    out_meta = closed_lifecycle.meta("tool:prt_bash_output")
    check(out_meta is not None and out_meta.formal_saved is False, "bash 写 outputs 不自动等同正式结果")
    check(
        out_meta is not None and "写入/修改：outputs/report.md" in out_meta.summary,
        "bash 输出文件路径进入摘要",
    )
    check(
        out_meta is not None and out_meta.target_paths == ["outputs/report.md"],
        "bash 目标路径优先保留 outputs 路径",
    )

    explicit = make_session("ses_life_explicit")
    add_tool(
        explicit,
        "prt_exp_prior",
        "bash",
        output="UNIQUE_SOURCE",
        meta={
            "work_paths": ["work/probe.py"],
            "result_id": "result_exp_prior",
            "stored": True,
            "source_complete": True,
        },
    )
    add_tool(
        explicit,
        "prt_exp_formal",
        "write",
        input_data={"path": "outputs/report.md"},
        output="已写入报告",
        meta={
            "derived_from": ["tool:prt_exp_prior"],
            "result_id": "result_exp_formal",
            "stored": True,
            "source_complete": True,
        },
    )
    explicit_lifecycle = lifecycle_for_session(explicit)
    explicit_lifecycle.observe_session(explicit)
    check(explicit_lifecycle.item("tool:prt_exp_prior").status == "resolved", "显式 derived_from 才解决上游来源")
    explicit_meta = explicit_lifecycle.meta("tool:prt_exp_prior")
    check(
        explicit_meta is not None and explicit_meta.fold_reason == "formal_result",
        "显式来源解决记录 fold_reason",
    )


def check_presentation_and_closing() -> None:
    meta = ResultMeta(
        result_id="result_notice",
        version="v1:fff",
        recoverable=True,
        read_interface_available=True,
        source_complete=True,
    )
    notice = build_recovery_notice(
        meta, [[0, 10]], [[10, 100]], selector_hint="chars=10-100"
    )
    check("不是任务上下文折叠" in notice, "恢复提示明确不是上下文折叠")
    check("read result_id=result_notice chars=10-100" in notice, "恢复提示给出可执行读取入口")
    check("只有结果不可恢复或缺少关键字段时才重跑" in notice, "提示限制重跑条件")
    locator = project_text("甲" * 9000, format="text", budget=100, meta=meta)
    check("不是任务上下文折叠" in locator.text, "定位提示同样区分展示裁剪与上下文折叠")

    discipline = program_execution_discipline(
        "pocket",
        bash_available=True,
        python_available=False,
        read_available=True,
    )
    check("read result_id=" in discipline and "展示裁剪" in discipline, "工具纪律说明 result_id 恢复入口")
    no_read = program_execution_discipline(
        "pocket",
        bash_available=True,
        python_available=False,
        read_available=False,
    )
    check("read result_id=" not in no_read, "没有 read 工具时不承诺 result_id 读取")

    pocket_session = Session(
        id="ses_close_notice",
        agent_role="pocket",
        depth=1,
        task_id="task_close",
        task_attempt=1,
    )
    delivery = closing_delivery_notice(pocket_session, 2, root=ROOT)
    check("bash" in delivery and "write" in delivery, "提前收尾提示说明 bash 停用与 write 路径")
    check("register_artifact" in delivery, "提前收尾提示列出已有产物登记入口")
    check("finish_task" in delivery, "子会话提前收尾提示列出 finish_task")
    root_session = Session(id="ses_close_root", agent_role="principal", depth=0)
    root_delivery = closing_delivery_notice(root_session, 2, root=ROOT)
    check("finish_task" not in root_delivery, "主控收尾提示不要求 finish_task")
    worker_hint = closing_hint(pocket_session)
    check("bash 已停用" in worker_hint, "收尾拒绝文案明确 bash 已停用")
    check("register_artifact" in worker_hint, "收尾拒绝文案保留登记入口")
    alternative = closing_bash_alternative(pocket_session, root=ROOT)
    check("register_artifact" in alternative and "write" in alternative, "bash 被拦截时给出替代路径")

    report_session = Session(
        id="ses_report_nofinish",
        agent_role="pocket",
        depth=1,
        status="done",
        task_id="task_report",
        invocation_id="root/msg_1/prt_1",
        task_attempt=1,
    )
    user = Message(role="user", session_id=report_session.id)
    user.add_part(Part(type=PartType.TEXT, text="完成任务"))
    report_session.add_message(user)
    assistant = Message(role="assistant", session_id=report_session.id)
    assistant.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text="已完成。"))
    report_session.add_message(assistant)
    built = reports.build(report_session, profile("pocket"))
    check(
        any("未声明完成情况" in item for item in built.report.limitations),
        f"子任务 completed 但未声明时报告留下说明：{built.report.limitations}",
    )
    report_session.finish_declaration = {
        "status": "completed",
        "summary": "已完成",
        "invocation_id": report_session.invocation_id,
        "attempt": report_session.task_attempt,
    }
    declared = reports.build(report_session, profile("pocket"))
    check(
        not any("未声明完成情况" in item for item in declared.report.limitations),
        "已调用 finish_task 时报告不追加未声明说明",
    )


def check_loop_bash_snapshot() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("VSA_WORKSPACES_ROOT")
            os.environ["VSA_WORKSPACES_ROOT"] = str(Path(tmp) / "workspaces")
            try:
                root = Path(tmp) / "project"
                root.mkdir(parents=True)
                state = Path(tmp) / "state"
                state.mkdir(parents=True)
                session = Session(
                    id="ses_bash_loop",
                    agent_role="pocket",
                    depth=1,
                    agent_name="Build",
                    task_id="task_bash_loop",
                    task_attempt=1,
                )
                user = Message(role="user", session_id=session.id)
                user.add_part(Part(type=PartType.TEXT, text="分析并交付"))
                session.add_message(user)
                scope = scope_for(session, root)
                config = ProviderConfig(
                    base_url="http://127.0.0.1:1", api_key="", model="offline"
                )
                registry = ToolRegistry()
                registry.register(BashTool(cwd=root, timeout=30))
                policy = PermissionPolicy(workspace_root=root)
                policy.allow_all()
                loop = AgentLoop(
                    EventBus(),
                    OpenAICompatProvider(config),
                    registry,
                    config,
                    workspace_root=root,
                    state_dir=state,
                    policy=policy,
                )
                script = scope.writable / "run.py"
                output = scope.outputs / "report.md"
                parts: list[Part] = []
                for index in range(2):
                    cmd = (
                        f"printf '%s\\n' 'print({index})' > {shlex.quote(str(script))} && "
                        f"printf '%s\\n' 'report {index}' > {shlex.quote(str(output))}"
                    )
                    message = Message(role="assistant", session_id=session.id)
                    session.add_message(message)
                    part = Part(
                        type=PartType.TOOL,
                        tool_name="bash",
                        tool_input={"command": cmd},
                    )
                    message.add_part(part)
                    await loop._execute_tool(session, message, part)
                    check(part.tool_status is ToolStatus.COMPLETED, f"bash 调用完成：{index}")
                    parts.append(part)
                first, second = parts
                check(
                    first.tool_meta.get("work_paths") == ["work/run.py"]
                    and first.tool_meta.get("output_paths") == ["outputs/report.md"],
                    f"loop 将 bash 写入路径写入 tool_meta：{first.tool_meta.get('work_paths')} / {first.tool_meta.get('output_paths')}",
                )
                check("outputs/report.md" in first.tool_output, "bash 输出说明包含交付目录路径")
                check(
                    isinstance(first.tool_meta.get("result"), dict)
                    and first.tool_meta["result"].get("result_id"),
                    "bash 结果写入 ResultStore 引用",
                )
                stored = first.meta_for_state()
                encoded = json.dumps(stored, ensure_ascii=False).encode("utf-8")
                check(len(encoded) <= TOOL_META_LIMIT, "bash 元数据压缩后不超限")
                check(
                    stored.get("result", {}).get("result_id")
                    == first.tool_meta["result"]["result_id"],
                    "bash 元数据压缩后保留 result_id",
                )
                artifacts = loop._new_artifacts(first, None)
                check(
                    any(item.path == "outputs/report.md" for item in artifacts),
                    "bash 写入 outputs 的文件进入产物记录",
                )
                lifecycle = lifecycle_for_session(session)
                lifecycle.observe_session(session)
                check(
                    lifecycle.item(f"tool:{first.id}").status == "superseded"
                    and lifecycle.item(f"tool:{second.id}").status == "active",
                    "loop 产生的 bash 同路径迭代被生命周期识别",
                )
                context = prepare_context_lifecycle(session, lifecycle=lifecycle)
                check(
                    context.metrics().get("fold_reasons", {}).get("same_path", 0) >= 1,
                    "真实 loop 路径写入 same_path 折叠原因",
                )
            finally:
                if previous is None:
                    os.environ.pop("VSA_WORKSPACES_ROOT", None)
                else:
                    os.environ["VSA_WORKSPACES_ROOT"] = previous

    asyncio.run(run())


def main() -> None:
    check_metadata_compaction()
    check_snapshot_and_diff()
    check_lifecycle_bash_rules()
    check_presentation_and_closing()
    check_loop_bash_snapshot()
    print(f"PASS {len(CHECKS)} checks")
    for label in CHECKS:
        print(f"  - {label}")


if __name__ == "__main__":
    main()
