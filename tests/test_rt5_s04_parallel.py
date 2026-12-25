"""RT5-S04：任务内上下文生命周期契约测试（合成数据，离线）。

覆盖 C4 字段与状态转换、证据规则、冲突保留、状态驱动折叠与最终序列化可见性、
工具调用/返回配对、恢复与权限/过期/撤权/跨任务、请求级计量与重复 request_id
追溯、TurnRecord 生命周期事实，以及旧容量裁剪分支删除后的回归。
不调用真实模型，不读取真实用户会话，不改写 P00 夹具。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution.runtime_metrics import (  # noqa: E402
    RuntimeMetrics,
    compare_request_ledgers,
    first_dynamic_change,
    prefix_version,
    segment_hashes,
)
from vsagent.core.agent.execution.turn_record import (  # noqa: E402
    LifecycleRecord,
    ReadRecord,
    TurnRecord,
)
from vsagent.core.agent.planning import context as context_module  # noqa: E402
from vsagent.core.agent.planning.context import (  # noqa: E402
    ContextAssembler,
    ContextAssemblyError,
    DEGRADE_ORDER,
    Layer,
    TOOL_ARCHIVE_MARK,
    split_turns,
)
from vsagent.core.agent.planning.context_lifecycle import (  # noqa: E402
    CONTRACT_VERSION,
    CONTEXT_ITEM_SCHEMA,
    ContextItem,
    ContextLifecycle,
    ContextTransitionError,
    EVIDENCE_EXPLICIT_SUPERSESSION,
    EVIDENCE_FORMAL_RESULT_SAVED,
    EVIDENCE_PERMISSION_REVOKED,
    EVIDENCE_SUCCESSFUL_RETRY,
    FOLD_MARK,
    ItemMeta,
    RecoveryGate,
    STATUS_ACTIVE,
    STATUS_INVALIDATED,
    STATUS_SUPERSEDED,
    lifecycle_for_session,
    prepare_context_lifecycle,
    validate_pairing,
    verify_visibility,
)
from vsagent.core.knowledge.evidence import Evidence  # noqa: E402
from vsagent.core.models import (  # noqa: E402
    Message,
    Part,
    PartType,
    Session,
    TaskState,
    ToolStatus,
)

FIXTURES = ROOT / "tests/fixtures/rt5_parallel"
STUB_PATH = FIXTURES / "rt5_contract_stubs.py"
CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def load_stubs() -> Any:
    spec = importlib.util.spec_from_file_location("rt5_contract_stubs", STUB_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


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


def base_session(sid: str = "ses_s04") -> Session:
    session = Session(id=sid, task_id="task_s04", task_attempt=1)
    session.task_state = TaskState(
        goal="完成合成任务并交付 report.md",
        constraints=["不得修改原始数据", "保留原始单位 angstrom", "未完成前不得标记完成"],
        todo=["生成并提交 report.md"],
    )
    user = Message(role="user", session_id=sid)
    user.add_part(
        Part(
            type=PartType.TEXT,
            text="请定稿分析脚本并核对来源；不得修改原始数据；保留原始单位 angstrom；未完成前不得标记完成。",
        )
    )
    session.add_message(user)
    return session


def check_contract_shape() -> None:
    stubs = load_stubs()
    check(stubs.CONTRACT_VERSION == CONTRACT_VERSION, "契约版本与 P00 冻结版本一致")
    check(CONTEXT_ITEM_SCHEMA == "C4 v1.0.0", "C4 项契约版本为 C4 v1.0.0")
    sample = ContextItem("src", "v1", "tool_result").to_dict()
    expected = set(stubs.ContextItem.__annotations__)
    check(set(sample) == expected, f"C4 字段与冻结桩完全一致：{sorted(set(sample) ^ expected)}")
    check(
        set(sample["status"] for sample in [sample]) <= {"active", "resolved", "superseded", "archived", "invalidated"},
        "状态枚举受契约约束",
    )

    lifecycle = ContextLifecycle(session_id="ses_contract", task_id="task", attempt=1)
    registered = lifecycle.register("src_a", "v1", "tool_result", meta=ItemMeta(step_no=1))
    check(registered["status"] == STATUS_ACTIVE and registered["superseded_by"] is None, "注册项默认 active")
    try:
        lifecycle.transition("src_a", "v1", "resolved", "")
    except ContextTransitionError:
        pass
    else:
        raise AssertionError("无 reason 的状态转换必须拒绝")
    before = lifecycle.item("src_a", "v1").to_dict()
    try:
        lifecycle.transition("src_a", "v1", "resolved", "没有证据")
    except ContextTransitionError:
        pass
    else:
        raise AssertionError("无证据的状态转换必须拒绝")
    check(lifecycle.item("src_a", "v1").to_dict() == before, "缺少证据时保持原状态")
    for status in ("superseded", "resolved", "archived", "invalidated"):
        try:
            lifecycle.transition(
                "src_a", "v1", status, "尝试无证据", "src_b" if status == "superseded" else None
            )
        except ContextTransitionError:
            pass
        else:
            raise AssertionError(f"{status} 无证据必须拒绝")
    lifecycle.register("src_b", "v1", "tool_result")
    try:
        lifecycle.transition(
            "src_a", "v1", "superseded", "替代", None,
            evidence=EVIDENCE_EXPLICIT_SUPERSESSION,
        )
    except ContextTransitionError:
        pass
    else:
        raise AssertionError("superseded 必须有 superseded_by")
    try:
        lifecycle.transition(
            "src_a", "v1", "resolved", "正式保存", "src_b",
            evidence=EVIDENCE_FORMAL_RESULT_SAVED,
        )
    except ContextTransitionError:
        pass
    else:
        raise AssertionError("非 superseded 状态不得填写 superseded_by")
    updated = lifecycle.transition(
        "src_a", "v1", "superseded", "同一路径新版本",
        "src_b", evidence=EVIDENCE_EXPLICIT_SUPERSESSION,
    )
    check(
        updated["status"] == STATUS_SUPERSEDED
        and updated["superseded_by"] == "src_b"
        and updated["reason"],
        "明确替代关系改变状态并记录 superseded_by",
    )
    invalidated = lifecycle.transition(
        "src_b", "v1", "invalidated", "同工具重试成功",
        evidence=EVIDENCE_SUCCESSFUL_RETRY,
    )
    check(invalidated["status"] == STATUS_INVALIDATED and invalidated["superseded_by"] is None,
          "成功重试证据允许 active→invalidated")
    lifecycle.register("src_c", "v1", "tool_result")
    revoked = lifecycle.revoke("src_c", "v1", "permission_revoked")
    check(
        revoked["status"] == STATUS_INVALIDATED
        and revoked["recoverable"] is False
        and revoked["reason"],
        "撤权转为 invalidated 且不可恢复",
    )


V1_MARK = "TEST_V1_SCRIPT_BODY_7f3a"
V2_MARK = "TEST_V2_SCRIPT_BODY_91bc"
OLD_STACK = "TEST_OLD_STACK_TAIL_a91f"
DUP_BODY = "TEST_DUPLICATE_LISTING_43c0"
UNIQUE_FACT = "TEST_UNIQUE_UNDELIVERED_OBJ_D_0"
UNRESOLVED = "TEST_UNRESOLVED_MISSING_REPORT"
CONFLICT_A = "TEST_CONFLICT_SOURCE_A_5d10"
CONFLICT_B = "TEST_CONFLICT_SOURCE_B_9e21"


def build_full_session() -> Session:
    session = base_session("ses_s04_full")
    add_step(
        session,
        1,
        tool_part(
            "prt_write_v1",
            "write",
            {
                "path": "scripts/analyze.py",
                "content": f"# v1 {V1_MARK}\n" + "# old body line\n" * 140,
            },
            "已写入 scripts/analyze.py（v1）",
        ),
    )
    add_step(
        session,
        2,
        tool_part(
            "prt_bash_fail",
            "bash",
            {"command": "python scripts/analyze.py"},
            (
                "Traceback (most recent call last):\n"
                "ValueError: 缺少列 obj_D\n"
                + "  stack frame\n" * 120
                + OLD_STACK
                + "\n"
            ),
            status=ToolStatus.FAILED,
        ),
    )
    add_step(
        session,
        3,
        tool_part(
            "prt_write_v2",
            "write",
            {
                "path": "scripts/analyze.py",
                "content": f"# v2 {V2_MARK}\n" + "# fixed body line\n" * 110,
            },
            "已写入 scripts/analyze.py（v2）",
        ),
    )
    add_step(
        session,
        4,
        tool_part(
            "prt_bash_ok",
            "bash",
            {"command": "python scripts/analyze.py"},
            (
                "obj_B distance = 5.56 angstrom (condition pH 7.4)\n"
                f"{UNIQUE_FACT}: obj_D = 0（真实零）\n"
                + "result row detail\n" * 160
                + "END_OF_RESULT_BODY\n"
            ),
            meta={
                "result_id": "result_0001",
                "version": "v2",
                "stored": True,
                "source_complete": True,
                "summary": "obj_B=5.56 angstrom；obj_D=0（真实零）",
            },
        ),
    )
    duplicate = "results.json 清单\n" + (f"{DUP_BODY}\n" + "item row\n" * 120)
    add_step(
        session,
        5,
        tool_part("prt_read_dup1", "read", {"path": "results.json"}, duplicate),
    )
    add_step(
        session,
        6,
        tool_part("prt_read_dup2", "read", {"path": "results.json"}, duplicate),
    )
    add_step(
        session,
        7,
        tool_part(
            "prt_read_srcA",
            "read",
            {"path": "inputs/source_a.json"},
            json.dumps(
                {
                    "object_key": "obj_B",
                    "field": "distance",
                    "value": 5.56,
                    "unit": "angstrom",
                    "condition": "pH 7.4",
                    "source": CONFLICT_A,
                },
                ensure_ascii=False,
            ),
        ),
    )
    add_step(
        session,
        8,
        tool_part(
            "prt_read_srcB",
            "read",
            {"path": "inputs/source_b.json"},
            json.dumps(
                {
                    "object_key": "obj_B",
                    "field": "distance",
                    "value": 3.35,
                    "unit": "angstrom",
                    "condition": "pH 7.4",
                    "source": CONFLICT_B,
                },
                ensure_ascii=False,
            ),
        ),
    )
    add_step(
        session,
        9,
        tool_part(
            "prt_bash_verify",
            "bash",
            {"command": "python scripts/verify.py"},
            f"验证失败：缺少必交项 report.md（{UNRESOLVED}）\n" + "verify detail\n" * 90,
            status=ToolStatus.FAILED,
        ),
    )
    return session


def _build(session: Session, request_no: int, **kwargs: Any):
    prefix = "系统提示（合成稳定前缀）。" * 20
    return ContextAssembler(128_000).build(
        session,
        prefix,
        task_text=session.task_state.render(),
        evidence=[
            Evidence(
                "results#1",
                "关键结果摘要：obj_B=5.56 angstrom；obj_D=0",
                "证据补充正文" * 50,
                source="prt_external",
            )
        ],
        steps_left=20 - request_no,
        **kwargs,
    )


def check_state_driven_folding_and_visibility() -> None:
    session = build_full_session()
    original = list(session.messages)
    prefix = "系统提示（合成稳定前缀）。" * 20
    check(prefix_version(prefix).startswith("sha256:"), "脱敏前缀版本为 sha256 前缀")
    check("合成稳定前缀" not in prefix_version(prefix), "前缀版本不泄露前缀正文")

    session.messages = original[:1]
    first = _build(session, 1)
    first_flat = json.dumps(first.messages, ensure_ascii=False)
    check("上下文状态提示" not in first_flat, "无折叠/替代时不注入生命周期提示")
    check(first.metrics["total"] < first.metrics["available"], "窗口远未触顶")

    session.messages = original[:3]
    second = _build(session, 2)
    second_flat = json.dumps(second.messages, ensure_ascii=False)
    check(OLD_STACK in second_flat, "未修复失败原文保持可见")
    check(second.metrics["lifecycle"]["folded"] == 0, "无解决证据时保持原状")

    session.messages = original
    final = _build(session, 6)
    flat = json.dumps(final.messages, ensure_ascii=False)
    check(final.dropped == 0 and not final.degraded, "未触顶时不靠容量降级折叠")
    check(final.metrics["total"] < final.metrics["available"] // 2, "窗口远未耗尽")
    check(V1_MARK not in flat, "被替代的旧脚本正文退出后续请求")
    check(OLD_STACK not in flat, "已修复异常的旧报错原文退出后续请求")
    check(DUP_BODY in flat, "同范围重复读取保留最新副本")
    dup1 = next(
        item["content"]
        for item in final.messages
        if item.get("role") == "tool" and item.get("tool_call_id") == "prt_read_dup1"
    )
    check(dup1.startswith(TOOL_ARCHIVE_MARK), "重复副本折叠为归档摘要行")
    check("read_turn step=5" in dup1 and "版本=" in dup1 and "结论：" in dup1,
          "折叠行保留版本、结论与恢复入口")
    v1_folded = next(
        item["content"]
        for item in final.messages
        if item.get("role") == "tool" and item.get("tool_call_id") == "prt_write_v1"
    )
    check(v1_folded.startswith(FOLD_MARK) and "已被 tool:prt_write_v2 替代" in v1_folded,
          "旧版本折叠并注明已被替代")
    v1_call = next(
        call
        for item in final.messages
        if item.get("role") == "assistant"
        for call in item.get("tool_calls") or []
        if call.get("id") == "prt_write_v1"
    )
    check(V1_MARK not in v1_call["function"]["arguments"], "旧版本工具调用参数中的正文同步缩减")
    check('"path": "scripts/analyze.py"' in v1_call["function"]["arguments"],
          "旧版本调用参数仍保留目标路径条件")
    for constraint in session.task_state.constraints:
        check(constraint in flat, f"用户约束仍可见：{constraint}")
    check(session.task_state.goal in flat, "当前任务目标仍可见")
    check("生成并提交 report.md" in flat, "未完成交付仍在任务状态")
    check(UNIQUE_FACT in flat, "尚未交付的唯一事实仍可见")
    check(UNRESOLVED in flat, "未解决异常仍可见")
    check(CONFLICT_A in flat and CONFLICT_B in flat, "两个有效冲突来源都保留")
    check(final.metrics["lifecycle"]["conflicts"] == 1, "冲突数量登记")
    check(final.metrics["lifecycle"]["folded"] == 3, "三项已解决/被替代内容折叠")
    check("上下文状态提示" in flat, "有折叠时注入一次状态原则提示")
    check(flat.count("上下文状态提示") == 1, "状态提示只出现一次")
    check(final.metrics["lifecycle_visibility"]["ok"] is True,
          f"最终序列化可见性校验通过：{final.metrics['lifecycle_visibility']}")
    pairing = validate_pairing(final.messages)
    check(pairing["ok"], f"工具调用/返回配对完整：{pairing}")
    visible = set(final.visible_parts)
    check("prt_write_v1" not in visible and "prt_read_dup1" not in visible,
          "折叠项退出可见 Part 集")
    check("prt_bash_ok" in visible and "prt_read_srcA" in visible and "prt_read_srcB" in visible,
          "当前有效结果与冲突来源仍在可见集")
    metrics_blob = json.dumps(final.metrics, ensure_ascii=False)
    check(V1_MARK not in metrics_blob and UNIQUE_FACT not in metrics_blob,
          "装配指标不写入正文")


def check_conflict_and_evidence_rules() -> None:
    v1_text = (FIXTURES / "03_abcd_mismatch/results_v1.json").read_text(encoding="utf-8")
    v2_text = (FIXTURES / "03_abcd_mismatch/results_v2.json").read_text(encoding="utf-8")
    manifest = json.loads(
        (FIXTURES / "03_abcd_mismatch/fixture_manifest.json").read_text(encoding="utf-8")
    )
    tail = manifest["long_table"]["tail_row"]
    check("TAIL_CONFLICT_ROW" in (FIXTURES / "03_abcd_mismatch/long_table.csv").read_text(encoding="utf-8"),
          "使用 P00 夹具尾行冲突标记")

    # Fixture v2 explicitly declares supersedes: v1 -> superseded (not conflict).
    explicit = base_session("ses_s04_explicit")
    add_step(explicit, 1, tool_part("prt_v1", "read", {"path": "results_v1.json"}, v1_text))
    add_step(explicit, 2, tool_part("prt_v2", "read", {"path": "results_v2.json"}, v2_text))
    lifecycle = lifecycle_for_session(explicit)
    lifecycle.observe_session(explicit)
    old = lifecycle.item("tool:prt_v1")
    new = lifecycle.item("tool:prt_v2")
    check(old is not None and old.status == STATUS_SUPERSEDED, "夹具显式 supersedes 使旧版 superseded")
    check(old.superseded_by == "tool:prt_v2", "superseded_by 指向新版本")
    check(new is not None and new.status == STATUS_ACTIVE, "显式替代后新版本保持 active")
    check(not lifecycle.conflicts(), "显式替代不算冲突")

    # Two valid sources without supersession: both stay active, conflict kept.
    conflict_session = base_session("ses_s04_conflict")
    source_a = json.dumps(
        {
            "object_key": "obj_B",
            "field": "distance",
            "value": 5.56,
            "unit": "angstrom",
            "condition": "synthetic_condition_a",
            "source": CONFLICT_A,
        },
        ensure_ascii=False,
    )
    source_b = json.dumps(
        {
            "object_key": tail["object_key"],
            "field": "distance",
            "value": tail["value"],
            "unit": "angstrom",
            "condition": "synthetic_condition_a",
            "source": CONFLICT_B,
            "conflict_marker": "TAIL_CONFLICT_ROW",
        },
        ensure_ascii=False,
    )
    add_step(conflict_session, 1, tool_part("prt_ca", "read", {"path": "source_a.json"}, source_a))
    add_step(conflict_session, 2, tool_part("prt_cb", "read", {"path": "source_b.json"}, source_b))
    conflict_lc = lifecycle_for_session(conflict_session)
    conflict_lc.observe_session(conflict_session)
    item_a = conflict_lc.item("tool:prt_ca")
    item_b = conflict_lc.item("tool:prt_cb")
    check(item_a is not None and item_a.status == STATUS_ACTIVE, "冲突来源 A 保持 active")
    check(item_b is not None and item_b.status == STATUS_ACTIVE, "冲突来源 B 保持 active")
    check(len(conflict_lc.conflicts()) == 1, "冲突登记为一条（保留差异）")
    before = (item_a.to_dict(), item_b.to_dict())
    for status, evidence, superseded in (
        ("resolved", EVIDENCE_FORMAL_RESULT_SAVED, None),
        ("invalidated", EVIDENCE_SUCCESSFUL_RETRY, None),
        ("superseded", EVIDENCE_EXPLICIT_SUPERSESSION, "tool:prt_cb"),
    ):
        try:
            conflict_lc.transition(
                "tool:prt_ca",
                item_a.version,
                status,
                "自动归为旧版",
                superseded,
                evidence=evidence,
            )
        except ContextTransitionError:
            pass
        else:
            raise AssertionError(f"冲突项被自动改为 {status}")
    check(
        (conflict_lc.item("tool:prt_ca").to_dict(), conflict_lc.item("tool:prt_cb").to_dict())
        == before,
        "冲突项在自动转换失败后状态不变",
    )
    conflict_bundle = _build(conflict_session, 1)
    conflict_flat = json.dumps(conflict_bundle.messages, ensure_ascii=False)
    check(conflict_bundle.metrics["lifecycle"]["folded"] == 0, "冲突来源不被折叠")
    check(CONFLICT_A in conflict_flat and CONFLICT_B in conflict_flat, "冲突双方原文都可见")
    check(conflict_bundle.metrics["lifecycle_visibility"]["ok"], "冲突可见性校验通过")

    # Successful retry invalidates the failed call.
    retry = base_session("ses_s04_retry")
    add_step(
        retry,
        1,
        tool_part(
            "prt_fail",
            "bash",
            {"command": "python run.py"},
            "RuntimeError: 缺参数\n" + "trace\n" * 80,
            status=ToolStatus.FAILED,
        ),
    )
    add_step(
        retry,
        2,
        tool_part(
            "prt_ok",
            "bash",
            {"command": "python run.py"},
            "修复后运行成功：结论=通过\n" + "row\n" * 60,
        ),
    )
    retry_lc = lifecycle_for_session(retry)
    retry_lc.observe_session(retry)
    failed = retry_lc.item("tool:prt_fail")
    check(failed is not None and failed.status == STATUS_INVALIDATED, "同工具同参数重试成功使旧失败 invalidated")
    check("重试成功" in failed.reason, "失败重试原因可追溯")
    check(retry_lc.item("tool:prt_ok").status == STATUS_ACTIVE, "重试成功结果保持 active")

    # Formal result saved resolves an earlier process when explicitly linked.
    formal = base_session("ses_s04_formal")
    add_step(
        formal,
        1,
        tool_part("prt_proc", "bash", {"command": "python step.py"}, "过程输出\n" * 80),
    )
    add_step(
        formal,
        2,
        tool_part(
            "prt_formal",
            "bash",
            {"command": "python step.py --report"},
            "正式结果已保存\n" * 80,
            meta={
                "result_id": "result_0042",
                "version": "v2",
                "stored": True,
                "source_complete": True,
                "summary": "正式结果 obj_D=0",
                "resolves_source": "prt_proc",
            },
        ),
    )
    formal_lc = lifecycle_for_session(formal)
    formal_lc.observe_session(formal)
    proc = formal_lc.item("tool:prt_proc")
    saved = formal_lc.item("tool:prt_formal")
    check(proc is not None and proc.status == "resolved", "正式结果保存后显式关联的过程 resolved")
    check(saved is not None and saved.status == STATUS_ACTIVE and saved.recoverable,
          "正式结果保持 active 且可恢复")
    check(formal_lc.meta("tool:prt_formal").formal_saved, "正式结果标记记录在元数据")

    # No evidence: active stays active.
    plain = base_session("ses_s04_plain")
    add_step(plain, 1, tool_part("prt_only", "bash", {"command": "echo ok"}, "ok\n" * 40))
    plain_lc = lifecycle_for_session(plain)
    plain_lc.observe_session(plain)
    check(plain_lc.item("tool:prt_only").status == STATUS_ACTIVE, "无证据项保持原状态")
    check(not plain_lc.conflicts(), "无冲突证据不登记冲突")


class FakeResultStore:
    """C3 契约桩：只验证 C4 恢复入口如何消费 result_id/version/权限/过期。"""

    def __init__(self) -> None:
        self.refs: dict[str, dict[str, Any]] = {}
        self.contents: dict[str, str] = {}
        self.read_calls: list[tuple[str, dict[str, Any]]] = []

    def add(
        self,
        result_id: str,
        content: str,
        *,
        session_id: str = "ses_s04_full",
        task_id: str = "task_s04",
        attempt: int = 1,
        version: str = "v1",
        recoverable: bool = True,
        expiry: str = "",
        source_complete: bool = True,
    ) -> None:
        self.refs[result_id] = {
            "result_id": result_id,
            "session_id": session_id,
            "task_id": task_id,
            "attempt": attempt,
            "call_id": result_id,
            "version": version,
            "status": "success",
            "format": "text",
            "source_complete": source_complete,
            "stored": True,
            "recoverable": recoverable,
            "expiry": expiry,
            "read_handle": f"handle:{result_id}",
        }
        self.contents[result_id] = content

    def project(self, result_id: str) -> dict[str, Any]:
        if result_id not in self.refs:
            raise KeyError(result_id)
        return dict(self.refs[result_id])

    def read(self, result_id: str, selector: dict[str, Any]) -> dict[str, Any]:
        self.read_calls.append((result_id, dict(selector)))
        if result_id not in self.refs:
            return {"status": "denied", "reason": "not_found", "content": ""}
        ref = self.refs[result_id]
        if not ref.get("recoverable", True):
            return {"status": "denied", "reason": "revoked", "content": ""}
        content = self.contents[result_id]
        if selector.get("kind") == "chars":
            start = int(selector.get("start", 0))
            end = int(selector.get("end", len(content)))
            content = content[start:end]
        return {
            "status": "ok",
            "result_id": result_id,
            "version": ref["version"],
            "content": content,
            "recoverable": bool(ref.get("recoverable", True)),
            "source_complete": bool(ref.get("source_complete", True)),
        }


def check_recovery_permissions_and_reexecute() -> None:
    session = build_full_session()
    lifecycle = lifecycle_for_session(session)
    lifecycle.observe_session(session)
    gate = RecoveryGate(lifecycle, session=session)
    old = lifecycle.item("tool:prt_write_v1")
    check(old is not None and old.recoverable, "被替代项可恢复")

    sliced = gate.recover(
        "tool:prt_write_v1",
        version=old.version,
        selector={"kind": "chars", "start": 0, "end": 60},
    )
    check(sliced.ok, f"旧版本可恢复指定片段：{sliced.denied_reason}")
    check("已被 tool:prt_write_v2 替代" in sliced.output, "恢复旧版本注明已被替代")
    check(V1_MARK in sliced.output, "恢复片段包含目标原文")
    check(len(sliced.output) < 250, "恢复的是指定范围而非整份长文")
    lines = gate.recover(
        "tool:prt_write_v1",
        version=old.version,
        selector={"kind": "lines", "start": 1, "end": 2},
    )
    check(lines.ok and V1_MARK in lines.output and len(lines.output.splitlines()) <= 3,
          "支持按行选择器恢复目标片段")
    whole = gate.recover("tool:prt_write_v1", version=old.version)
    check(whole.ok, "旧版本全文按恢复入口可读")

    wrong = gate.recover("tool:prt_write_v1", version="v:wrong")
    check(not wrong.ok and wrong.denied_reason == "version_mismatch" and not wrong.output,
          "旧版本号不匹配拒绝恢复")
    missing = gate.recover("tool:missing")
    check(not missing.ok and missing.denied_reason == "unknown_item" and not missing.output,
          "未知来源拒绝恢复")
    bad_selector = gate.recover("tool:prt_write_v1", selector={"kind": "chars", "start": 0, "end": 999999})
    check(not bad_selector.ok and bad_selector.denied_reason == "invalid_selector",
          "越界选择器拒绝且不返回正文")
    wrong_step = gate.recover("tool:prt_write_v1", selector={"step": 99})
    check(not wrong_step.ok and wrong_step.denied_reason == "range_mismatch",
          "步号不匹配拒绝恢复")

    denied_auth = gate.recover(
        "tool:prt_write_v1",
        authorization=lambda item, selector: False,
    )
    check(not denied_auth.ok and denied_auth.denied_reason == "permission_denied"
          and V1_MARK not in denied_auth.output, "授权拒绝不返回正文")

    cross_session = gate.recover("tool:prt_write_v1", request_session_id="ses_other")
    check(not cross_session.ok and cross_session.denied_reason == "cross_session"
          and not cross_session.output, "跨会话不可恢复")
    cross_task = gate.recover("tool:prt_write_v1", request_task_id="task_other")
    check(not cross_task.ok and cross_task.denied_reason == "cross_task"
          and not cross_task.output, "跨任务不可恢复")
    cross_attempt = gate.recover("tool:prt_write_v1", request_attempt=2)
    check(not cross_attempt.ok and cross_attempt.denied_reason == "cross_attempt"
          and not cross_attempt.output, "跨尝试不可恢复")

    revoked_item = lifecycle.revoke("tool:prt_read_dup2", reason="permission_revoked")
    check(revoked_item["recoverable"] is False, "撤权后 recoverable=false")
    revoked = gate.recover("tool:prt_read_dup2")
    check(not revoked.ok and revoked.denied_reason == "revoked" and not revoked.output,
          "撤权内容不可恢复")
    revoked_bundle = _build(session, 7)
    revoked_tool = next(
        (
            item for item in revoked_bundle.messages
            if item.get("role") == "tool" and item.get("tool_call_id") == "prt_read_dup2"
        ),
        None,
    )
    check(revoked_tool is None, "撤权内容移出当前可用视图")
    audit_denied = lifecycle.audit(authorization=lambda entry: False)
    check(audit_denied["allowed"] is False and not audit_denied["entries"],
          "撤权后历史审计受访问控制")
    audit_ok = lifecycle.audit(request_session_id="ses_s04_full")
    audit_blob = json.dumps(audit_ok["entries"], ensure_ascii=False)
    check(audit_ok["allowed"] and audit_ok["entries"], "授权审计可读元数据")
    check(V1_MARK not in audit_blob and DUP_BODY not in audit_blob and UNIQUE_FACT not in audit_blob,
          "审计记录不含正文")
    cross_audit = lifecycle.audit(request_session_id="ses_other")
    check(not cross_audit["allowed"] and not cross_audit["entries"],
          "跨会话历史审计被拒绝")


    expired_ref = json.loads(
        (FIXTURES / "06_environment_faults/expired_reference.json").read_text(encoding="utf-8")
    )
    expired_store = FakeResultStore()
    expired_store.add(
        expired_ref["result_id"],
        "EXPIRED_SECRET_BODY",
        session_id=expired_ref["session_id"],
        task_id=expired_ref["task_id"],
        attempt=expired_ref["attempt"],
        expiry=expired_ref["expiry"],
    )
    expired_lc = ContextLifecycle(
        session_id=expired_ref["session_id"],
        task_id=expired_ref["task_id"],
        attempt=expired_ref["attempt"],
    )
    expired_lc.register(
        "tool:expired",
        "v1",
        "tool_result",
        recoverable=True,
        meta=ItemMeta(
            session_id=expired_ref["session_id"],
            task_id=expired_ref["task_id"],
            attempt=expired_ref["attempt"],
            result_id=expired_ref["result_id"],
            expiry=expired_ref["expiry"],
        ),
    )
    expired_gate = RecoveryGate(expired_lc, result_store=expired_store)
    expired_answer = expired_gate.recover("tool:expired")
    check(not expired_answer.ok and expired_answer.denied_reason == "expired"
          and not expired_answer.output, "过期引用不可恢复")

    incomplete = base_session("ses_s04_incomplete")
    add_step(
        incomplete,
        1,
        tool_part(
            "prt_trunc",
            "bash",
            {"command": "echo long"},
            "PARTIAL_OUTPUT_MARKER\n" * 80,
            meta={"source_complete": False, "original_locatable": False},
        ),
    )
    incomplete_lc = lifecycle_for_session(incomplete)
    incomplete_lc.observe_session(incomplete)
    item_trunc = incomplete_lc.item("tool:prt_trunc")
    check(item_trunc is not None and item_trunc.recoverable is False,
          "采集端不完整项标记不可恢复")
    incomplete_gate = RecoveryGate(incomplete_lc, session=incomplete)
    denied_unrecoverable = incomplete_gate.recover("tool:prt_trunc")
    check(not denied_unrecoverable.ok and denied_unrecoverable.denied_reason == "unrecoverable",
          "不可恢复项拒绝恢复")

    store = FakeResultStore()
    store.add("result_0001", "STORE_SECRET_BODY_9f2c " + "x" * 120, version="v1")
    store_lc = ContextLifecycle(session_id="ses_s04_full", task_id="task_s04", attempt=1)
    store_lc.register(
        "tool:prt_store",
        "v:store1",
        "tool_result",
        recoverable=True,
        meta=ItemMeta(
            session_id="ses_s04_full",
            task_id="task_s04",
            attempt=1,
            result_id="result_0001",
        ),
    )
    store_gate = RecoveryGate(store_lc, result_store=store)
    stored = store_gate.recover(
        "tool:prt_store",
        selector={"kind": "chars", "start": 0, "end": 22},
        request_session_id="ses_s04_full",
        request_task_id="task_s04",
        request_attempt=1,
    )
    check(stored.ok and "STORE_SECRET_BODY_9f2c" in stored.output, "C3 结果引用可恢复指定片段")
    check(store.read_calls and store.read_calls[0][0] == "result_0001", "读取接口按 result_id 调用")
    cross_store = store_gate.recover("tool:prt_store", request_task_id="task_other")
    check(not cross_store.ok and cross_store.denied_reason == "cross_task",
          "C3 结果引用跨任务不可读")

    reexecute = gate.recover("tool:prt_write_v1", request_kind="re_execute")
    check(reexecute.reexecute_required and not reexecute.ok and not reexecute.output,
          "用户要求重新执行时不返回旧答案")
    check(V1_MARK not in reexecute.output and "重新执行" in reexecute.note,
          "重新执行返回明确说明")
    new_part = tool_part(
        "prt_write_v3",
        "write",
        {"path": "scripts/analyze.py", "content": "# v3 NEW_EXECUTION_BODY"},
        "已写入 scripts/analyze.py（v3）",
    )
    add_step(session, 10, new_part)
    lifecycle.observe_session(session)
    new_item = lifecycle.item("tool:prt_write_v3")
    check(new_item is not None and new_item.version != old.version,
          "实际重新执行生成新的来源/版本")
    check(new_item.status == STATUS_ACTIVE, "重新执行结果保持当前有效")


def check_metrics_and_turn_record() -> None:
    session = build_full_session()
    original = list(session.messages)
    session.messages = original[:1]
    first_bundle = _build(session, 1)
    session.messages = original
    final_bundle = _build(session, 6)

    metrics = RuntimeMetrics(session_id="ses_s04_full", task_id="task_s04", turn_id="turn_s04")
    first_row = metrics.record_from_bundle(
        "req-s04-01", bundle_metrics=first_bundle.metrics, model="fake-model",
        parameters="temperature=unknown", step=1,
    )
    final_row = metrics.record_from_bundle(
        "req-s04-06", bundle_metrics=final_bundle.metrics, model="fake-model",
        parameters="temperature=unknown", step=6,
    )
    for row in (first_row, final_row):
        check(set(row["layers"]) >= {"prefix", "task", "recent", "evidence", "history"},
              f"请求记录包含分层估算：{sorted(row['layers'])}")
        check(row["prefix_version"].startswith("sha256:"), "请求记录含脱敏前缀版本")
        check(row["provider_usage"]["input"] is None and row["provider_usage"]["cached"] is None
              and row["provider_usage"]["output"] is None, "未观测供应商读数保持 None")
        check(row["unknown"] is True, "未观测供应商读数标 unknown")
        check(row["dynamic_change"]["index"] >= 0, "记录动态段变化位置")
    check(
        final_row["layers"]["recent"] < first_row["layers"]["recent"] + 5000
        and final_row["estimated_total"] < final_bundle.metrics["available"],
        "后请求分层估算保持在窗口内",
    )
    check(final_row["lifecycle"]["folded"] == 3, "请求记录带生命周期折叠计数")

    known = metrics.record_from_bundle(
        "req-s04-known",
        bundle_metrics=final_bundle.metrics,
        model="fake-model",
        provider_usage={"input": 1000, "cached": 400, "output": 50},
        provider_source="provider",
    )
    check(
        known["provider_usage"] == {"input": 1000, "cached": 400, "output": 50, "uncached": 600}
        and known["unknown"] is False and known["provider_source"] == "provider",
        "供应商读数与本地估算分开记录",
    )

    # Duplicate request ID is traceable and not double counted.
    before_total = metrics.provider_totals()
    dup = metrics.record_request(
        "req-s04-known",
        layers={"prefix": 9999, "recent": 9999},
        provider_usage={"input": 99999, "cached": 0, "output": 1},
    )
    check(len(metrics.requests) == 3, "重复 request_id 不新增请求记录")
    check(dup["duplicates"] == 1 and len(metrics.duplicate_requests) == 1,
          "重复计量可由 request ID 追溯")
    check(metrics.duplicate_requests[0]["request_id"] == "req-s04-known",
          "重复记录保留请求 ID")
    check(metrics.request("req-s04-known")["layers"]["prefix"] == first_row["layers"]["prefix"],
          "重复记录不改写原请求估算")
    check(metrics.provider_totals()["duplicate_records"] == 1, "重复计数单独统计")
    check(metrics.provider_totals()["input"] == before_total["input"],
          "重复记录不重复累计供应商用量")
    try:
        metrics.record_request("", layers={})
    except ValueError:
        pass
    else:
        raise AssertionError("空 request_id 必须拒绝，保证重复计量可追溯")

    # Same trajectory diff table keeps unknown provider readings as None.
    before = RuntimeMetrics(session_id="ses_before")
    before.record_request(
        "r1", layers={"prefix": 420, "task": 200, "recent": 5000, "evidence": 300, "history": 0}
    )
    after = RuntimeMetrics(session_id="ses_after")
    after.record_request(
        "r1", layers={"prefix": 420, "task": 220, "recent": 2000, "evidence": 300, "history": 0}
    )
    diff = compare_request_ledgers(before, after)
    check(diff[0]["layer_delta"]["recent"] == -3000, "逐请求差异表计算 recent 变化")
    check(diff[0]["before"]["provider_usage"]["input"] is None
          and diff[0]["after"]["provider_usage"]["input"] is None,
          "差异表不把未知供应商读数为零")
    check(diff[0]["before"]["prefix_version"] == "" and diff[0]["after"]["prefix_version"] == "",
          "差异表保留前缀版本字段")

    # Segment change classification.
    seg_a = segment_hashes([{"role": "system", "content": "p"}, {"role": "user", "content": "a"}])
    seg_b = segment_hashes([{"role": "system", "content": "p"}, {"role": "user", "content": "b"}])
    change = first_dynamic_change(seg_a, seg_b)
    check(change["index"] == 1 and change["kind"] == "dynamic_header_or_block",
          "动态段变化位置定位到 header/block")
    seg_c = segment_hashes([{"role": "system", "content": "q"}, {"role": "user", "content": "b"}])
    prefix_change = first_dynamic_change(seg_b, seg_c)
    check(prefix_change["index"] == 0 and prefix_change["kind"] == "prefix_system",
          "前缀变化定位到 system 段")

    # Lifecycle metadata events never contain body content.
    metrics.record_lifecycle(
        {"source_id": "tool:prt_write_v1", "version": "v1", "status": "superseded",
         "superseded_by": "tool:prt_write_v2", "reason": "新版本"},
        "fold",
        request_id="req-s04-06",
    )
    snapshot = json.dumps(metrics.snapshot(), ensure_ascii=False)
    check("context_lifecycle" in snapshot and "tool:prt_write_v1" in snapshot,
          "生命周期事件进入运行指标")
    check(V1_MARK not in snapshot and UNIQUE_FACT not in snapshot and "STORE_SECRET_BODY" not in snapshot,
          "指标快照不含正文或敏感内容")

    # TurnRecord lifecycle facts.
    record = TurnRecord(turn_id="t", message_id="m", started_at=0, user_text="q")
    record.add_context_event(
        LifecycleRecord(
            action="fold", source_id="tool:prt_write_v1", version="v1",
            kind="tool_result", status="superseded", recoverable=True,
            superseded_by="tool:prt_write_v2", reason="新版本", request_id="req-6",
        )
    )
    record.add_context_event(
        LifecycleRecord(action="recover", source_id="tool:prt_write_v1", version="v1",
                        status="superseded", outcome="ok", request_id="req-7")
    )
    record.add_context_event(
        LifecycleRecord(action="conflict", source_id="tool:prt_ca", version="v1",
                        status="active", reason="差异", request_id="req-8")
    )
    record.add_read(ReadRecord(tool="read_turn", scope="step 1", version="v1", outcome="hit"))
    facts = record.render_facts()
    check("上下文生命周期：折叠 1 项，替代 1 项，恢复 1 次" in facts,
          f"本轮事实包含生命周期摘要：{facts}")
    check(V1_MARK not in facts, "本轮事实不抄正文")
    summary = record.lifecycle_summary()
    check(summary["folded"] == 1 and summary["recovered"] == 1 and summary["conflicts"] == 1,
          "生命周期摘要计数正确")
    record.add_context_event(
        LifecycleRecord(
            action="fold", source_id="tool:prt_write_v1", version="v1",
            kind="tool_result", status="superseded", request_id="req-6",
        )
    )
    check(len(record.context_events) == 3, "同源同版本同请求生命周期事件去重")


def check_removed_legacy_paths_and_budget_fallback() -> None:
    for removed in (
        "_clear_tool_outputs",
        "_archive_tool_item",
        "RECENT_TOOL_KEEP",
        "RECENT_TOOL_CLEAR_MIN",
        "compress_tool_output",
    ):
        check(not hasattr(context_module, removed), f"旧容量裁剪符号已删除：{removed}")
    for level in ("recent_tool_clear", "recent_output", "recent_output_body"):
        check(level not in DEGRADE_ORDER, f"旧降级级别已删除：{level}")
    check(TOOL_ARCHIVE_MARK == FOLD_MARK, "折叠前缀与 loop 计量兼容标记同源")

    # No evidence => long outputs stay visible even with ample window.
    plain = base_session("ses_s04_keep")
    for index in range(4):
        add_step(
            plain,
            index + 1,
            tool_part(
                f"prt_keep_{index}",
                "bash",
                {"command": f"echo {index}"},
                f"KEEP_BODY_{index}\n" + "data line\n" * 120,
            ),
        )
    bundle = _build(plain, 1)
    flat = json.dumps(bundle.messages, ensure_ascii=False)
    for index in range(4):
        check(f"KEEP_BODY_{index}" in flat, f"无证据的长输出不被容量阈值自动清除：{index}")
    check(bundle.metrics["lifecycle"]["folded"] == 0, "无证据时零折叠")
    check(context_module.ContextAssembler(128_000)._take_recent(
        split_turns(plain.messages), 10_000_000
    ), "容量选择器不再按条数清理工具正文")

    # True overflow still falls back to moving whole turns (recoverable via read_turn).
    long_session = Session(id="ses_s04_overflow")
    for index in range(40):
        message = Message(
            role="user" if index % 2 == 0 else "assistant",
            session_id=long_session.id,
        )
        message.add_part(Part(type=PartType.TEXT, text=f"第 {index} 条消息，" + "内" * 400))
        long_session.add_message(message)
    tight = ContextAssembler(24_000)
    built = tight.build(long_session, "前缀" * 20)
    check(built.dropped > 0, "真正装不下时仍整组移出旧交互组")
    check(sum(built.usage.values()) <= tight.available(), "容量兜底仍满足额度约束")
    check(
        built.dropped_upto <= len(long_session.messages),
        "移出边界仍按消息位置记录",
    )
    tiny = Session(id="ses_s04_tiny")
    tiny.add_message(
        Message(role="user", parts=[Part(type=PartType.TEXT, text="问" * 5000)])
    )
    try:
        ContextAssembler(2_000).build(tiny, "前缀" * 20)
    except ContextAssemblyError:
        check(True, "窗口过小时仍明确报错，不静默截断")
    else:
        raise AssertionError("极窄窗口应报 ContextAssemblyError")


def check_pinned_inputs_and_revoked_pairing() -> None:
    session = base_session("ses_s04_inputs")
    inputs = [
        {
            "ref": "artifact#1",
            "kind": "file",
            "purpose": "prior_review",
            "access": "read_only",
            "members": ["plain_input.txt"],
            "entrypoint": "",
            "version": "ver-input-1",
            "readonly": True,
            "state": "ready",
            "reason": "",
            "impact": "",
        }
    ]
    bundle = _build(session, 1, inputs=inputs)
    flat = json.dumps(bundle.messages, ensure_ascii=False)
    check("当前输入身份" in flat and "artifact#1" in flat, "输入身份固定在上下文中")
    check("ver-input-1" in flat and "state=ready" in flat and "access=read_only" in flat,
          "输入身份带版本、状态与访问方式")
    check(bundle.metrics["lifecycle"]["pinned"]["inputs"] == 1, "固定块计数包含输入身份")
    lc = lifecycle_for_session(session)
    input_items = [item for item in lc.items() if item["kind"] == "input"]
    check(len(input_items) == 1 and input_items[0]["source_id"] == "input:artifact#1",
          "输入身份注册为 C4 input 项")

    # Revoked multi-call assistant step keeps pairing and drops only the revoked pair.
    pair_session = base_session("ses_s04_pair")
    message = Message(role="assistant", session_id=pair_session.id)
    message.add_part(Part(type=PartType.STEP_START, text="1 · synthetic"))
    part_a = tool_part(
        "prt_revoke_a",
        "bash",
        {"command": "cat secret_a"},
        "REVOKE_BODY_A_7f3a " + "secret-a " * 60,
    )
    part_b = tool_part(
        "prt_keep_b",
        "bash",
        {"command": "cat results_b"},
        "KEEP_BODY_B_91bc " + "public-b " * 60,
    )
    message.add_part(part_a)
    message.add_part(part_b)
    pair_session.add_message(message)
    pair_lc = lifecycle_for_session(pair_session)
    pair_lc.observe_session(pair_session)
    pair_lc.revoke("tool:prt_revoke_a", reason="permission_revoked")
    pair_bundle = _build(pair_session, 2)
    pair_flat = json.dumps(pair_bundle.messages, ensure_ascii=False)
    check("prt_revoke_a" not in pair_flat and "REVOKE_BODY_A_7f3a" not in pair_flat,
          "撤权调用与返回一起移出当前视图")
    check("prt_keep_b" in pair_flat and "KEEP_BODY_B_91bc" in pair_flat,
          "同一步未撤权调用保留")
    check(validate_pairing(pair_bundle.messages)["ok"], "移除单个调用后配对仍完整")
    check(pair_bundle.metrics["lifecycle_visibility"]["ok"] is True,
          "撤权后最终消息可见性校验通过")
    check(
        "prt_revoke_a" not in pair_bundle.visible_parts
        and "prt_keep_b" in pair_bundle.visible_parts,
        "撤权 Part 离开可见集",
    )

    # A revoked single-call assistant message is removed rather than left empty.
    single = base_session("ses_s04_single_revoke")
    add_step(
        single,
        1,
        tool_part("prt_only_call", "bash", {"command": "cat x"}, "ONLY_CALL_BODY " * 30),
    )
    single_lc = lifecycle_for_session(single)
    single_lc.observe_session(single)
    single_lc.revoke("tool:prt_only_call", reason="permission_revoked")
    single_bundle = _build(single, 2)
    check(
        all(
            item.get("content") is not None or item.get("tool_calls")
            for item in single_bundle.messages
        ),
        "撤权后不留下空 assistant 消息",
    )
    check(validate_pairing(single_bundle.messages)["ok"], "单调用撤权后配对完整")


def main() -> None:
    check_contract_shape()
    check_state_driven_folding_and_visibility()
    check_conflict_and_evidence_rules()
    check_recovery_permissions_and_reexecute()
    check_metrics_and_turn_record()
    check_removed_legacy_paths_and_budget_fallback()
    check_pinned_inputs_and_revoked_pairing()


if __name__ == "__main__":
    main()
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
