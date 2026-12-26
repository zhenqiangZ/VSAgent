"""RT5-P10：并行包接入主循环后的回归测试（合成数据，离线）。

覆盖：
- 工具结果写入 ResultStore 后 observe_session 读取嵌套引用，stored 不再等于
  pinned/formal_saved；
- 正式结果通过显式 derived_from/resolves_source 解决上游过程；
- 模型侧 read result_id=... 通过 ReadTool → ResultReadService → ResultStore.read；
- AgentLoop 的 inputs 固定块、请求账本、TurnRecord 生命周期事件、重启绑定；
- verify_visibility 对短输出摘要、unresolved 渲染、outside_window 的边界；
- 复刻 ses_0093 的工具形态：多次不同 bash/load_structure 保持 active，
  同路径新旧版本/重复读取/显式来源链被折叠，固定信息始终可见。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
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
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import (  # noqa: E402
    Message,
    Part,
    PartType,
    Session,
    TaskState,
    ToolStatus,
)
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.read_cache import ReadCache  # noqa: E402
from vsagent.core.agent.execution.result_store import ResultStore  # noqa: E402
from vsagent.core.agent.execution.runtime_metrics import RuntimeMetrics  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy  # noqa: E402
from vsagent.core.agent.planning.context import ContextAssembler, ContextBundle  # noqa: E402
from vsagent.core.agent.planning.context_lifecycle import (  # noqa: E402
    ContextLifecycle,
    FoldPlan,
    LifecycleContext,
    PinnedContext,
    STATUS_ACTIVE,
    STATUS_RESOLVED,
    explicit_derived_sources,
    lifecycle_for_session,
    pinned_block,
    verify_visibility,
)
from vsagent.core.agent.provider import (  # noqa: E402
    OpenAICompatProvider,
    ProviderConfig,
)
from vsagent.core.agent.tools import (  # noqa: E402
    ReadTool,
    Tool,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    WriteTool,
    argument_error,
)

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def base_session(sid: str) -> Session:
    session = Session(id=sid, task_id="task_p10", task_attempt=1)
    session.task_state = TaskState(
        goal="完成合成任务并交付 report.md",
        constraints=["不得修改原始数据", "保留原始单位 angstrom", "未完成前不得标记完成"],
        todo=["生成并提交 report.md"],
    )
    user = Message(role="user", session_id=sid)
    user.add_part(
        Part(
            type=PartType.TEXT,
            text="请定稿分析脚本并核对来源；不得修改原始数据；保留原始单位 angstrom。",
        )
    )
    session.add_message(user)
    return session


def add_step(session: Session, step_no: int, *parts: Part) -> Message:
    message = Message(role="assistant", session_id=session.id)
    message.add_part(Part(type=PartType.STEP_START, text=f"{step_no} · synthetic"))
    for part in parts:
        message.add_part(part)
    session.add_message(message)
    return message


def tool_part(
    part_id: str,
    tool_name: str,
    input_data: dict[str, Any],
    output: str,
    *,
    status: ToolStatus = ToolStatus.COMPLETED,
    meta: dict[str, Any] | None = None,
) -> Part:
    return Part(
        id=part_id,
        type=PartType.TOOL,
        tool_name=tool_name,
        tool_status=status,
        tool_input=input_data,
        tool_output=output,
        tool_meta=dict(meta or {}),
    )


def build_bundle(session: Session, request_no: int, **kwargs: Any):
    prefix = "系统提示（合成稳定前缀）。" * 20
    return ContextAssembler(128_000).build(
        session,
        prefix,
        task_text=session.task_state.render(),
        steps_left=30 - request_no,
        **kwargs,
    )


class EchoTool(Tool):
    spec = ToolSpec(
        name="echo",
        description="把参数原样返回",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return ToolResult(output=str(arguments.get("text") or ""))


def check_visibility_boundaries() -> None:
    # 1) 短输出 == 摘要，不应被判为“隐藏正文仍然可见”。
    session = base_session("ses_p10_vis_short")
    add_step(
        session,
        1,
        tool_part(
            "prt_patch_v1",
            "patch",
            {"path": "work/a.py", "old": "a" * 140, "new": "b" * 160},
            "已改 work/a.py，这次 +8 -4，现在有 386 行",
        ),
    )
    add_step(
        session,
        2,
        tool_part(
            "prt_patch_v2",
            "patch",
            {"path": "work/a.py", "old": "c" * 140, "new": "d" * 160},
            "已改 work/a.py，这次 +1 -1，现在有 386 行",
        ),
    )
    bundle = build_bundle(session, 1)
    check(bundle.metrics["lifecycle"]["folded"] == 1, "同路径 patch 新版本折叠旧版本")
    check(
        bundle.metrics["lifecycle_visibility"]["ok"] is True,
        f"短输出摘要重合不误报 hidden_body：{bundle.metrics['lifecycle_visibility']}",
    )

    # 2) unresolved 超过 4 条也全部渲染，校验不再漏报。
    unresolved_session = base_session("ses_p10_vis_unresolved")
    for index in range(6):
        add_step(
            unresolved_session,
            index + 1,
            tool_part(
                f"prt_fail_{index}",
                "bash",
                {"command": f"python fail_{index}.py"},
                f"ValueError: 缺少列 obj_{index}",
                status=ToolStatus.FAILED,
            ),
        )
    pinned = PinnedContext(
        unresolved_exceptions=[f"step {i + 1} bash：ValueError: 缺少列 obj_{i}" for i in range(6)]
    )
    block = pinned_block(pinned)
    check("obj_5" in block and "obj_4" in block, "未解决异常全部进入固定块，不只前四条")
    unresolved_bundle = build_bundle(unresolved_session, 1)
    check(
        unresolved_bundle.metrics["lifecycle_visibility"]["ok"] is True,
        f"多条未解决异常可见性校验通过：{unresolved_bundle.metrics['lifecycle_visibility']}",
    )

    # 2b) 收束阶段的临时拒绝提示不算未解决异常，也不进入 missing_required；
    # 真正的失败调用仍留在固定块里保持可见。
    closing_session = base_session("ses_p10_vis_closing")
    add_step(
        closing_session,
        1,
        tool_part(
            "prt_real_fail",
            "bash",
            {"command": "python check.py"},
            "ValueError: 缺少列 obj_D",
            status=ToolStatus.FAILED,
        ),
    )
    add_step(
        closing_session,
        2,
        tool_part(
            "prt_closing_legacy",
            "bash",
            {"command": "python late.py"},
            "本轮步数快用完了，不再取新数据、不再开新计算。把已经做出来的登记好。",
            status=ToolStatus.FAILED,
            meta={"closing": True},
        ),
    )
    add_step(
        closing_session,
        3,
        tool_part(
            "prt_closing_text",
            "bash",
            {"command": "python late2.py"},
            "最近连续多步只有查询、没有新产物，本轮收束：不再取新数据。",
            status=ToolStatus.FAILED,
        ),
    )
    closing_lifecycle = lifecycle_for_session(closing_session)
    closing_lifecycle.observe_session(closing_session)
    closing_ctx = closing_lifecycle.pinned_context(closing_session)
    closing_block = pinned_block(closing_ctx)
    check(
        "缺少列 obj_D" in closing_block,
        "真正的失败调用仍作为未解决异常固定可见",
    )
    check(
        "本轮步数快用完了" not in closing_block
        and "最近连续多步只有查询" not in closing_block,
        "临时收束提示不进入固定块",
    )
    closing_bundle = build_bundle(closing_session, 1)
    check(
        closing_bundle.metrics["lifecycle_visibility"]["ok"] is True,
        f"临时收束提示不触发 missing_required：{closing_bundle.metrics['lifecycle_visibility']}",
    )

    # 3) 已移出当前窗口的折叠项标记 outside_window，不判 folded_visibility 失败。
    plan = FoldPlan(
        source_id="tool:prt_gone",
        version="v1",
        kind="tool_result",
        status="superseded",
        relevance="historical",
        part_id="prt_gone",
        step_no=1,
        status_reason="已被替代",
        superseded_by="tool:prt_new",
        summary="旧输出",
        conditions="同原调用范围",
        recovery_entry="read_turn step=1",
        content_line="（旧工具输出已折叠：step 1）",
        hidden_body="X" * 100,
    )
    ctx = LifecycleContext(
        lifecycle=ContextLifecycle(),
        pinned=PinnedContext(),
        fold_by_part_id={},
        remove_part_ids=set(),
        folded_plans=[plan],
        conflicts=[],
        status_counts={},
    )
    result = verify_visibility([{"role": "user", "content": "hi"}], lifecycle_context=ctx)
    check(result["ok"] is True, "窗口外折叠项不判可见性失败")
    check(
        result["checks"].get("folded:prt_gone", {}).get("outside_window") is True,
        "窗口外折叠项标记 outside_window",
    )


def build_real_shape_session() -> Session:
    """复刻 ses_0093 的形态：大量不同探索调用 + 同路径迭代 + 重复读取 + 冲突。"""
    session = base_session("ses_p10_shape")
    step_no = 0
    for index in range(19):
        step_no += 1
        add_step(
            session,
            step_no,
            tool_part(
                f"prt_bash_{index}",
                "bash",
                {"command": f"python work/probe_{index}.py"},
                f"BASH_UNIQUE_{index}\n" + f"row {index}\n" * 6,
            ),
        )
    for index in range(10):
        step_no += 1
        add_step(
            session,
            step_no,
            tool_part(
                f"prt_struct_{index}",
                "load_structure",
                {"source": "pdb", "pdb_id": f"1T{index:02d}"},
                f"已载入结构 {index}\n" + "atom line\n" * 6,
                meta={"handle": f"receptor#{index + 1}", "pdb_id": f"1T{index:02d}"},
            ),
        )

    step_no += 1
    add_step(
        session,
        step_no,
        tool_part(
            "prt_write_v1",
            "write",
            {"path": "work/analyze.py", "content": "V1_BODY\n" * 80},
            "已写入 work/analyze.py（v1）",
        ),
    )
    step_no += 1
    add_step(
        session,
        step_no,
        tool_part(
            "prt_write_v2",
            "write",
            {"path": "work/analyze.py", "content": "V2_BODY\n" * 80},
            "已写入 work/analyze.py（v2）",
        ),
    )
    step_no += 1
    add_step(
        session,
        step_no,
        tool_part(
            "prt_patch_v3",
            "patch",
            {"path": "work/analyze.py", "old": "V2_" * 40, "new": "V3_" * 40},
            "已改 work/analyze.py，这次 +8 -4，现在有 386 行",
        ),
    )

    duplicate = "results.json 清单\n" + "DUP_BODY_43c0\n" * 30
    step_no += 1
    add_step(
        session,
        step_no,
        tool_part("prt_read_dup1", "read", {"path": "work/results.json"}, duplicate),
    )
    step_no += 1
    add_step(
        session,
        step_no,
        tool_part("prt_read_dup2", "read", {"path": "work/results.json"}, duplicate),
    )

    step_no += 1
    add_step(
        session,
        step_no,
        tool_part(
            "prt_src_a",
            "read",
            {"path": "work/source_a.json"},
            json.dumps(
                {
                    "object_key": "obj_B",
                    "field": "distance",
                    "value": 5.56,
                    "condition": "pH 7.4",
                }
            ),
        ),
    )
    step_no += 1
    add_step(
        session,
        step_no,
        tool_part(
            "prt_src_b",
            "read",
            {"path": "work/source_b.json"},
            json.dumps(
                {
                    "object_key": "obj_B",
                    "field": "distance",
                    "value": 3.35,
                    "condition": "pH 7.4",
                }
            ),
        ),
    )
    step_no += 1
    add_step(
        session,
        step_no,
        tool_part(
            "prt_fail",
            "bash",
            {"command": "python work/verify.py"},
            "ValueError: 缺少列 obj_D",
            status=ToolStatus.FAILED,
        ),
    )

    step_no += 1
    add_step(
        session,
        step_no,
        tool_part(
            "prt_formal",
            "write",
            {"path": "outputs/report.md", "content": "FINAL_REPORT_CONTENT\n" * 10},
            "已写入 outputs/report.md",
            meta={
                "derived_from": [
                    "tool:prt_bash_0",
                    "tool:prt_struct_0",
                    "tool:prt_fail",
                    "tool:prt_src_a",
                ],
            },
        ),
    )
    return session


def check_shape_trajectory_and_recovery() -> None:
    session = build_real_shape_session()
    # 所有工具结果都经过 ResultStore：嵌套引用进入 tool_meta.result。
    store = ResultStore()
    for message in session.messages:
        for part in message.parts:
            if part.type is PartType.TOOL:
                ref = store.record_part(session, part)
                check(
                    isinstance(part.tool_meta.get("result"), dict)
                    and part.tool_meta["result"]["result_id"] == ref["result_id"],
                    f"结果引用写入嵌套 tool_meta.result：{part.id}",
                )
    lifecycle = lifecycle_for_session(session)
    bundle = build_bundle(session, 1, result_store=store)
    metrics = bundle.metrics["lifecycle"]
    check(metrics["pinned"]["inputs"] == 0, "无任务工作区时不凭空造输入身份")

    # 大量无显式来源的探索调用保持 active，不能硬折叠。
    lc = lifecycle_for_session(session)
    active_bash = [
        item for item in lc.items()
        if item["source_id"].startswith("tool:prt_bash_")
        and item["status"] == STATUS_ACTIVE
    ]
    check(len(active_bash) == 18, "无来源证据的 18 条 bash 探索结果保持 active")
    check(lc.item("tool:prt_bash_18").status == STATUS_ACTIVE, "独立结果保持 active")
    active_struct = [
        item for item in lc.items()
        if item["source_id"].startswith("tool:prt_struct_")
        and item["status"] == STATUS_ACTIVE
    ]
    check(len(active_struct) == 9, "无来源证据的 load_structure 结果保持 active")

    # 同路径旧版本、重复读取、显式来源链折叠；冲突/未解决不折叠。
    check(lc.item("tool:prt_write_v1").status == "superseded", "同路径写 v1 被替代")
    check(lc.item("tool:prt_write_v2").status == "superseded", "同路径写 v2 被替代")
    check(lc.item("tool:prt_read_dup1").status == "superseded", "重复读取旧副本被折叠")
    check(lc.item("tool:prt_bash_0").status == STATUS_RESOLVED, "显式来源链的探索项 resolved")
    check(lc.item("tool:prt_struct_0").status == STATUS_RESOLVED, "显式来源链的结构项 resolved")
    check(lc.item("tool:prt_fail").status == STATUS_ACTIVE, "未解决失败调用保持 active")
    check(lc.item("tool:prt_src_a").status == STATUS_ACTIVE, "冲突来源 A 保持 active")
    check(lc.item("tool:prt_src_b").status == STATUS_ACTIVE, "冲突来源 B 保持 active")
    check(lc.meta("tool:prt_formal").formal_saved, "交付文件写被识别为正式结果")

    flat = json.dumps(bundle.messages, ensure_ascii=False)
    for text in session.task_state.constraints:
        check(text in flat, f"用户约束始终可见：{text}")
    check(session.task_state.goal in flat, "当前目标始终可见")
    check("BASH_UNIQUE_18" in flat, "没有来源证据的唯一事实保持可见")
    check("ValueError: 缺少列 obj_D" in flat, "未解决异常保持可见")
    check("5.56" in flat and "3.35" in flat, "两个冲突来源都保持可见")
    check(metrics["conflicts"] == 1, "冲突数量 1")
    check(metrics["folded"] == 5, f"折叠项数量符合预期：{metrics['folded']}")
    check(
        bundle.metrics["lifecycle_visibility"]["ok"] is True,
        f"最终序列化可见性通过：{bundle.metrics['lifecycle_visibility']}",
    )

    # 折叠项可通过 ResultStore 按片段恢复，并受任务/版本/撤权约束。
    folded_meta = lc.meta("tool:prt_bash_0")
    folded_ref = store.project(folded_meta.result_id)
    check(folded_ref["result_id"] == folded_meta.result_id, "结果引用可按 result_id 核验")
    sliced = store.read(
        folded_meta.result_id,
        {"kind": "lines", "start": 1, "end": 1},
        caller_session_id=session.id,
        caller_task_id=session.task_id,
        attempt=session.task_attempt,
    )
    check(
        sliced.get("status") == "ok" and "BASH_UNIQUE_0" in str(sliced.get("content") or ""),
        "折叠项按行片段恢复原文",
    )
    cross = store.read(folded_meta.result_id, {"kind": "full"}, caller_task_id="task_other")
    check(not cross.get("allowed", True) or cross.get("status") == "denied",
          "跨任务读取被拒绝")
    stale = store.read(
        folded_meta.result_id, {"kind": "full"}, expected_version="v:wrong"
    )
    check(stale.get("status") == "denied" and stale.get("reason") == "stale_version",
          "版本不匹配拒绝恢复")

    # 请求级账本能看到 folded/active/recent 随装配变化。
    metrics_ledger = RuntimeMetrics(session_id=session.id, task_id=session.task_id)
    row_a = metrics_ledger.record_from_bundle(
        "req-a", bundle_metrics=bundle.metrics, model="fake-model", step=1
    )
    check(row_a["lifecycle"]["folded"] == 5, "请求账本记录 folded 计数")
    check(row_a["lifecycle"]["status_counts"]["active"] > 0, "请求账本记录 active 计数")
    check("recent" in row_a["layers"], "请求账本记录 recent 分层")

    # 模型侧恢复：ReadTool 接受 result_id，经 ResultReadService 读取。
    cache = ReadCache()
    cache.result_store = store
    reader = ReadTool(cwd=ROOT)
    check(argument_error(ReadTool.spec, {"result_id": "result_x"}) == "", "read 接受 result_id 参数")
    read_result = asyncio.run(
        reader.execute(
            {"result_id": folded_meta.result_id, "selector": {"kind": "chars", "start": 0, "end": 12}},
            session=session,
            cache=cache,
        )
    )
    check(not read_result.failed and "BASH_UNIQUE_" in read_result.output, "read(result_id) 取回片段")
    check(read_result.meta.get("read_result") is True, "read(result_id) 标记恢复来源")
    flat = asyncio.run(
        reader.execute(
            {"result_id": folded_meta.result_id, "lines": 1},
            session=session,
            cache=cache,
        )
    )
    check(not flat.failed and "BASH_UNIQUE_0" in flat.output, "接受 lines=1 简写提示")
    chars = asyncio.run(
        reader.execute(
            {"result_id": folded_meta.result_id, "chars": "0-12"},
            session=session,
            cache=cache,
        )
    )
    check(not chars.failed and chars.output.startswith("BASH_UNIQUE_"), "接受 chars=0-12 简写提示")


def check_derived_helpers() -> None:
    prior_struct = tool_part(
        "prt_struct_x",
        "load_structure",
        {"source": "file", "path": "inputs/a.pdb"},
        "已载入结构",
        meta={"handle": "receptor#7"},
    )
    prior_write = tool_part(
        "prt_write_x",
        "write",
        {"path": "work/a.py", "content": "x"},
        "已写入",
    )
    artifact = tool_part(
        "prt_reg_x",
        "register_artifact",
        {"path": "outputs/report.md", "summary": "s", "parents": ["receptor#7"]},
        "已登记",
    )
    derived = explicit_derived_sources(artifact, [prior_struct, prior_write])
    check("tool:prt_struct_x" in derived, "register_artifact.parents 解析为显式来源")
    reader = tool_part("prt_read_x", "read", {"path": "work/a.py"}, "文件内容")
    derived_read = explicit_derived_sources(reader, [prior_write])
    check("tool:prt_write_x" in derived_read, "同路径 read 解析为显式来源")


def check_loop_wiring() -> None:
    async def run() -> None:
        server = FakeModelServer()
        server.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "ws"
                root.mkdir(parents=True)
                state = Path(tmp) / "state"
                state.mkdir(parents=True)
                registry = ToolRegistry()
                registry.register(WriteTool(cwd=root))
                registry.register(EchoTool())
                config = ProviderConfig(
                    base_url=server.base_url, api_key="offline-fixture", model="fake-model"
                )
                policy = PermissionPolicy(workspace_root=root, default_ask=frozenset())
                loop = AgentLoop(
                    EventBus(),
                    OpenAICompatProvider(config),
                    registry,
                    config,
                    context_window=200_000,
                    workspace_root=root,
                    state_dir=state,
                    policy=policy,
                )

                def call(name: str, args: dict[str, Any], call_id: str) -> Reply:
                    return Reply(
                        chunks=[
                            delta_chunk(
                                tool_calls=[
                                    tool_call_delta(
                                        0,
                                        call_id=call_id,
                                        name=name,
                                        arguments=json.dumps(args),
                                    )
                                ]
                            ),
                            delta_chunk(finish_reason="tool_calls"),
                            usage_chunk(40, 8),
                        ]
                    )

                server.script(
                    call("write", {"path": "work/a.py", "content": "V1\n" * 60}, "c1"),
                    call("write", {"path": "work/a.py", "content": "V2\n" * 60}, "c2"),
                    Reply(
                        chunks=[
                            *text_chunks("完成", 2),
                            delta_chunk(finish_reason="stop"),
                            usage_chunk(60, 10),
                        ]
                    ),
                )
                session = Session(id="ses_p10_loop", task_id="task_p10", task_attempt=1)
                user = session.add_message(Message(role="user", session_id=session.id))
                user.add_part(Part(type=PartType.TEXT, text="写脚本并交付"))
                message = await loop.stream_reply(session, "")
                check(message is not None, "循环完成一轮")
                write_parts = [
                    part for part in message.parts
                    if part.type is PartType.TOOL and part.tool_name == "write"
                ]
                check(len(write_parts) == 2, "两次写调用执行成功")
                check(
                    all(
                        isinstance(part.tool_meta.get("result"), dict)
                        and part.tool_meta["result"].get("result_id")
                        for part in write_parts
                    ),
                    "工具完成后写入嵌套结果引用",
                )
                check(
                    "tool:" + write_parts[0].id
                    in (write_parts[1].tool_meta.get("derived_from") or []),
                    "同路径第二次写记录显式 derived_from",
                )
                first_id = write_parts[0].tool_meta["result"]["result_id"]
                second_id = write_parts[1].tool_meta["result"]["result_id"]

                rows = loop.runtime_metrics.request_ledger()
                check(len(rows) == 3, f"三次真实请求各记一行：{len(rows)}")
                check(
                    rows[-1]["lifecycle"]["folded"] == 1
                    and rows[-1]["lifecycle"]["status_counts"]["superseded"] == 1,
                    "请求账本记录折叠与状态计数",
                )
                check(
                    rows[-1]["provider_usage"]["input"] == 60
                    and rows[-1]["provider_source"] == "provider",
                    "请求账本记录供应商用量",
                )
                check("recent" in rows[-1]["layers"], "请求账本包含 recent 分层")
                summary = loop.turn_record.lifecycle_summary() if loop.turn_record else {}
                check(summary.get("folded") == 1, f"TurnRecord 记录新增折叠：{summary}")
                events = loop.turn_record.context_events if loop.turn_record else []
                check(
                    any(e.action == "fold" and e.source_id == f"tool:{write_parts[0].id}" for e in events),
                    "TurnRecord 的折叠事件带来源与状态",
                )

                visible_cache = loop.read_cache._result_visible
                check(
                    second_id in visible_cache and first_id not in visible_cache,
                    "结果可见区间同步：保留当前可见项、移除折叠项",
                )

                loop._record_tool_result(session, write_parts[1])
                check(
                    write_parts[1].tool_meta["result"]["result_id"] == second_id,
                    "重复 record_part 不改写 result_id",
                )

                restart_store = ResultStore(root=state)
                loaded = restart_store.load_metadata()
                bound = restart_store.bind_session(session)
                check(loaded >= 2 and bound >= 2, "重启可加载并绑定已保存结果")
                recovered = restart_store.read(
                    second_id,
                    {"kind": "chars", "start": 0, "end": 6},
                    caller_session_id=session.id,
                    caller_task_id=session.task_id,
                    attempt=session.task_attempt,
                )
                expected = write_parts[1].tool_output[:6]
                check(
                    recovered.get("status") == "ok"
                    and expected in str(recovered.get("content") or ""),
                    "重启后按 result_id 恢复原文片段",
                )

                bad_bundle = ContextBundle(
                    metrics={
                        "lifecycle_visibility": {
                            "ok": False,
                            "failures": ["folded_visibility:tool:prt_bad"],
                        }
                    }
                )
                loop._record_step_metrics(session, 99, bad_bundle, 0, 0, 0)
                check(
                    any(
                        event.kind == "context_visibility"
                        and event.status == "failed"
                        for event in loop.runtime_metrics.events
                    ),
                    "可见性失败写入运行时事件",
                )
                audit = lifecycle_for_session(session).audit()
                check(
                    any(
                        entry.get("action") == "visibility"
                        and entry.get("outcome") == "failed"
                        for entry in audit.get("entries", [])
                    ),
                    "可见性失败写入生命周期审计",
                )
        finally:
            server.stop()

    asyncio.run(run())


def check_lifecycle_inputs() -> None:
    from vsagent.core.agent.execution.input_contract import InputObject

    obj = InputObject(
        ref="artifact#1",
        kind="file",
        purpose="prior_review",
        access="read_only",
        version="ver-1",
        state="ready",
    )

    class FakeWorkspace:
        def input_bindings(self):
            return ({"ref": "artifact#1", "object": obj, "row": {"slot": "a"}},)

    session = base_session("ses_p10_inputs")
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="m")
    loop = AgentLoop(EventBus(), None, ToolRegistry(), config)  # type: ignore[arg-type]
    rows = loop._lifecycle_inputs(session, FakeWorkspace())
    check(len(rows) == 1 and rows[0]["ref"] == "artifact#1", "工作区输入转换为生命周期输入")
    check(
        rows[0]["version"] == "ver-1" and rows[0]["state"] == "ready",
        "输入身份带版本与状态",
    )
    bundle = build_bundle(session, 1, inputs=rows)
    flat = json.dumps(bundle.messages, ensure_ascii=False)
    check("当前输入身份" in flat and "artifact#1" in flat, "固定块出现输入身份")
    check(bundle.metrics["lifecycle"]["pinned"]["inputs"] == 1, "pinned.inputs 不再恒为 0")
    # 没有工作区时退回 session.input_refs / input_specs。
    session.input_refs = {"slot": "artifact#2"}
    session.input_specs = {"slot": {"description": "legacy", "kind": "file"}}
    fallback = loop._lifecycle_inputs(session, None)
    check(fallback and fallback[0]["ref"] == "artifact#2", "无工作区时回退会话输入声明")


def main() -> None:
    check_visibility_boundaries()
    check_shape_trajectory_and_recovery()
    check_derived_helpers()
    check_loop_wiring()
    check_lifecycle_inputs()
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")


if __name__ == "__main__":
    main()
