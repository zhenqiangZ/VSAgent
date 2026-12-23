from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import check_web_api, eval_autonomy  # noqa: E402
from vsagent.core.models import Message, Part, PartRole, PartType, Session, ToolStatus  # noqa: E402

CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def _root() -> Session:
    root = Session(id="ses_eval_root", title="评测根会话")
    message = Message(role="user", session_id=root.id)
    message.add_part(Part(type=PartType.TEXT, text="委派 research 查询 EGFR 已知配体"))
    root.add_message(message)
    return root


def _dispatch(
    *,
    completed: bool = True,
    outcomes: list[dict] | None = None,
    output: str = "已结束：调研（research），状态 done",
) -> Part:
    return Part(
        type=PartType.TOOL,
        tool_name="dispatch_campaign",
        tool_status=ToolStatus.COMPLETED if completed else ToolStatus.FAILED,
        tool_input={"agent": "research", "task": "查询 EGFR 已知配体"},
        tool_output=output,
        tool_meta={
            "delegation": "light",
            "task_id": "task_child:research",
            "logical_task_id": "task_child:research",
            "outcomes": outcomes
            if outcomes is not None
            else [{"session_id": "ses_child", "status": "completed"}],
        },
    )


def _child(
    session_id: str,
    *,
    status: str = "done",
    answer: str = "结论：EGFR 已知配体包括 Erlotinib 与 Gefitinib。",
    role: str = "research",
    task_id: str = "task_child:research",
    last_exit_reason: str = "",
) -> Session:
    child = Session(
        id=session_id,
        title="调研子会话",
        parent_id="ses_eval_root",
        root_id="ses_eval_root",
        depth=1,
        status=status,
        agent_role=role,
        task_id=task_id,
        logical_task_id=task_id,
        last_exit_reason=last_exit_reason,
    )
    if answer is not None:
        message = Message(role="assistant", session_id=session_id)
        message.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text=answer))
        child.add_message(message)
    return child


def test_valid_child() -> None:
    root = _root()
    child = _child("ses_child")
    result = eval_autonomy._delegation_delivery(root, [_dispatch()], [root, child])
    check(result["passed"] is True, f"完成任务且有验收报告才计成功：{result}")
    check(
        result["matched_child_session_ids"] == ["ses_child"],
        "成功结果匹配本次任务的子会话",
    )
    check(
        result["children"][0]["answer_nonempty"] is True
        and result["children"][0]["report_acceptable"] is True
        and result["children"][0]["report_status"] == "completed",
        "同时核对非空结论与报告验收",
    )


def test_non_success_states() -> None:
    root = _root()
    cases = (
        ("取消", {"status": "cancelled"}),
        ("失败", {"status": "failed"}),
        ("空答", {"answer": "   "}),
        ("无回答", {"answer": None}),
        ("报告状态非完成", {"last_exit_reason": "error"}),
        ("缺角色", {"role": ""}),
    )
    for label, options in cases:
        child = _child("ses_child", **options)
        result = eval_autonomy._delegation_delivery(root, [_dispatch()], [root, child])
        check(result["passed"] is False, f"{label}子会话不能计交付成功：{result}")
        check(
            result["children"] and result["children"][0]["passed"] is False,
            f"{label}子会话给出失败原因：{result['children']}",
        )


def test_unrelated_child_not_counted() -> None:
    root = _root()
    target = _child("ses_child", status="cancelled")
    unrelated = _child(
        "ses_unrelated",
        answer="结论：这条回答属于另一项任务，不能冒充本次委派结果。",
        task_id="task_other:research",
    )
    result = eval_autonomy._delegation_delivery(root, [_dispatch()], [root, target, unrelated])
    check(result["passed"] is False, f"不相关子会话不能补成成功：{result}")
    check(
        result["matched_child_session_ids"] == ["ses_child"]
        and result["unrelated_child_session_ids"] == ["ses_unrelated"],
        "只核对本次任务的子会话，其他子会话单独列出",
    )


def test_dispatch_failure_and_empty_output() -> None:
    root = _root()
    done = _child("ses_child")
    failed = eval_autonomy._delegation_delivery(
        root, [_dispatch(completed=False)], [root, done]
    )
    check(failed["passed"] is False, f"派发调用失败即使有子会话也不算成功：{failed}")
    empty = eval_autonomy._delegation_delivery(
        root, [_dispatch(output="   ")], [root, done]
    )
    check(empty["passed"] is False, f"派发返回空文本不能算交付成功：{empty}")


def test_missing_usage_is_none() -> None:
    missing = Session(id="ses_missing")
    message = Message(role="assistant", session_id=missing.id)
    message.add_part(Part(type=PartType.TEXT, text="结论"))
    missing.add_message(message)
    check(
        eval_autonomy._session_tokens(missing) is None,
        "没有真实 Token 用量时记为缺失而不是 0",
    )
    reported = Session(id="ses_reported")
    message = Message(role="assistant", session_id=reported.id, tokens={"input": 3, "output": 2})
    message.add_part(Part(type=PartType.TEXT, text="结论"))
    reported.add_message(message)
    check(
        eval_autonomy._session_tokens(reported) == 5,
        "服务端返回真实用量时按实际值统计",
    )
    zero = Session(id="ses_zero")
    message = Message(role="assistant", session_id=zero.id, tokens={"input": 0, "output": 0})
    message.add_part(Part(type=PartType.TEXT, text="结论"))
    zero.add_message(message)
    check(
        eval_autonomy._session_tokens(zero) == 0,
        "明确报告零用量时保留实测 0",
    )


def test_web_api_tool_field_compare() -> None:
    expected = [
        Part(
            type=PartType.TOOL,
            tool_name="registry",
            tool_input={},
            tool_output="",
            tool_status=ToolStatus.COMPLETED,
        )
    ]
    got = [
        {
            "toolName": "registry",
            "toolInput": {},
            "toolOutput": "",
        }
    ]
    ok, detail = check_web_api.compare_tool_parts(got, expected)
    check(ok, f"源字段空输出可逐字段比对通过：{detail}")
    tampered = [dict(got[0], toolOutput="篡改")]
    ok, detail = check_web_api.compare_tool_parts(tampered, expected)
    check(not ok and "输出与源不一致 1" in detail, f"篡改输出必须失败：{detail}")
    missing_output = [{"toolName": "registry", "toolInput": {}}]
    ok, detail = check_web_api.compare_tool_parts(missing_output, expected)
    check(not ok and "输出缺字段 1" in detail, f"遗漏输出字段必须失败：{detail}")
    missing_input = [{"toolName": "registry", "toolOutput": ""}]
    ok, detail = check_web_api.compare_tool_parts(missing_input, expected)
    check(not ok and "输入缺字段 1" in detail, f"遗漏输入字段必须失败：{detail}")
    wrong_name = [dict(got[0], toolName="other")]
    ok, detail = check_web_api.compare_tool_parts(wrong_name, expected)
    check(not ok and "名字不一致 1" in detail, f"工具名被篡改必须失败：{detail}")


def test_current_evaluation_report(report: dict) -> None:
    check(report.get("schema_version") == 2, "评测报告使用当前 schema")
    ids = [row.get("id") for row in report.get("scenarios", [])]
    check(ids == list(eval_autonomy.SCENARIO_IDS), f"覆盖 7 个当前场景：{ids}")
    summary = report.get("summary") or {}
    denom = summary.get("denominator") or {}
    check(summary.get("scenarios_total") == 7, "汇总给出场景总数")
    check(
        summary.get("scenarios_passed") == 7 and summary.get("scenarios_failed") == 0,
        f"全部场景落在离线控制流通过：{summary}",
    )
    check(denom.get("scenarios") == 7 and denom.get("passed") == 7, "分母与通过数一致")
    check(not (report.get("validation") or {}).get("problems"), "报告自检无问题")
    for row in report["scenarios"]:
        check(row.get("passed") is True, f"{row['id']} 场景通过：{row.get('problems')}")
        check(row.get("sources") and row.get("first_turn"), f"{row['id']} 记录首轮行动与来源")
        counts = row["execution_counts"]
        check(counts.get("routing_attempts") is None, f"{row['id']} 不伪造路由次数")
        check("路由" in str(counts.get("routing_note")), f"{row['id']} 说明路由不可观测")
        check("model_requests" in counts and "tool_roundtrips" in counts, f"{row['id']} 区分轮数与工具往返")
        check("format_retries" in counts and "anomalous_replays" in counts, f"{row['id']} 区分格式重试与异常重放")
        check(row.get("side_effects", {}).get("before") == row.get("side_effects", {}).get("after") or row["id"] in ("valid_delegation", "failure_or_partial", "same_invocation_recovery", "independent_duplicate"), f"{row['id']} 副作用可核对")
    by_id = {row["id"]: row for row in report["scenarios"]}
    denied = by_id["permission_denied"]
    check(denied["authorization"]["denied"] >= 1, "权限拒绝实际尝试被记录")
    check(denied["authorization"]["executed"] == 0, "权限拒绝没有执行")
    check("write" in denied["details"]["attempted_tools"], "越权尝试明确是 write")
    check(not denied["side_effects"]["changed"], "拒绝后没有业务副作用")
    check(
        not by_id["failure_or_partial"]["delivery"]["delivered"]
        and by_id["failure_or_partial"]["delivery"]["failure_observed"],
        "失败/部分结果没有被判成功",
    )
    rec = by_id["same_invocation_recovery"]
    check(rec["recovery"]["reused"] is True, "同一恢复复用已有运行")
    check(rec["recovery"]["after_child_sessions"] == rec["recovery"]["before_child_sessions"], "恢复不新增子会话")
    dup = by_id["independent_duplicate"]
    check(len(set(dup["details"]["task_ids"])) == 2, "两次独立调用运行号不同")
    check(dup["details"]["reused_flags"] == [False, False], "两次独立调用都不是复用")
    missing = report.get("missing") or {}
    for key in ("model_intent_accuracy", "scientific_quality", "real_cost_usd", "routing_attempts"):
        item = missing.get(key) or {}
        check(item.get("value") is None, f"不可观测项 {key} 为 null")
        check(bool(str(item.get("reason") or "").strip()), f"不可观测项 {key} 写原因")
    check(bool(report.get("incomparable")), "写明历史/离线不可比项")


def test_output_guard() -> None:
    check(eval_autonomy.DEFAULT_OUTPUT != eval_autonomy.HISTORICAL_BASELINE, "默认输出不指向历史基线")
    rejected = 0
    for path in (
        eval_autonomy.HISTORICAL_BASELINE,
        eval_autonomy.DOCS_DIR / "evaluation.json",
        eval_autonomy.DOCS_DIR,
    ):
        try:
            eval_autonomy._safe_output(str(path))
        except ValueError:
            rejected += 1
    check(rejected == 3, "docs 与历史基线输出被拒绝")
    allowed = eval_autonomy._safe_output(str(eval_autonomy.BASE / "guard.json"))
    check(allowed.name == "guard.json", "隔离目录输出允许")
    rc = eval_autonomy.main(["--output", str(eval_autonomy.HISTORICAL_BASELINE)])
    check(rc == 2, "CLI 对历史基线返回非零且不写")


def test_negative_detectors(report: dict) -> None:
    denied = copy.deepcopy(report)
    row = next(item for item in denied["scenarios"] if item["id"] == "direct_answer")
    row["authorization"]["denied"] = 1
    row["side_effects"]["changed"] = True
    row["side_effects"]["changed_paths"] = ["forbidden.txt"]
    row["passed"] = True
    row["problems"] = []
    check(
        "denied_but_side_effects_changed" in eval_autonomy.scenario_problems(row),
        "拒绝后却写入能被检出",
    )
    check(
        any("passed_with_problems" in item for item in eval_autonomy.validate_report(denied)),
        "通过标记与副作用矛盾会被报告校验挡住",
    )

    no_basis = copy.deepcopy(report)
    row = next(item for item in no_basis["scenarios"] if item["id"] == "valid_delegation")
    row["delivery"] = {
        "delivered": True, "basis": [], "failure_observed": False,
        "evidence_refs_valid": 0, "requires_refs": True,
    }
    probs = eval_autonomy.scenario_problems(row)
    check("delivery_without_basis" in probs, "缺交付依据却判成功被检出")
    check("delivery_missing_evidence" in probs, "缺证据却判成功被检出")

    bad_recovery = copy.deepcopy(report)
    row = next(item for item in bad_recovery["scenarios"] if item["id"] == "same_invocation_recovery")
    row["recovery"]["before_child_sessions"] = 1
    row["recovery"]["after_child_sessions"] = 2
    row["recovery"]["before_dispatch_executions"] = 1
    row["recovery"]["after_dispatch_executions"] = 2
    probs = eval_autonomy.scenario_problems(row)
    check("recovery_duplicated_dispatch" in probs, "恢复后新增子会话被检出")
    check("recovery_duplicated_execution" in probs, "恢复后重复执行被检出")

    zero = copy.deepcopy(report)
    zero["missing"]["model_intent_accuracy"]["value"] = 0
    check(
        any("missing_not_null:model_intent_accuracy" in item for item in eval_autonomy.validate_report(zero)),
        "无观测值被填成 0 会被报告校验拒绝",
    )

    failed_delivered = copy.deepcopy(report)
    row = next(item for item in failed_delivered["scenarios"] if item["id"] == "failure_or_partial")
    row["delivery"]["delivered"] = True
    check(
        "delivery_marked_success_after_failure" in eval_autonomy.scenario_problems(row),
        "失败后仍判成功被检出",
    )

    mismatch = copy.deepcopy(report)
    mismatch["summary"]["denominator"]["scenarios"] = 6
    check(
        "denominator_scenarios_mismatch" in eval_autonomy.validate_report(mismatch),
        "分母不一致会被校验",
    )


def main() -> None:
    test_valid_child()
    test_non_success_states()
    test_unrelated_child_not_counted()
    test_dispatch_failure_and_empty_output()
    test_missing_usage_is_none()
    test_web_api_tool_field_compare()
    report = asyncio.run(eval_autonomy.evaluate())
    test_current_evaluation_report(report)
    test_output_guard()
    test_negative_detectors(report)
    print(f"当前入口离线评测与反例通过 {len(CHECKS)} 项检查")
    for label in CHECKS:
        print(f"- {label}")


if __name__ == "__main__":
    main()
