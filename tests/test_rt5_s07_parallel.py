"""RT5-S07 parallel contract tests: programming rules, reuse and cost feedback.

All fixtures are synthetic (P00 ``tests/fixtures/rt5_parallel`` read-only plus
in-memory synthetic capability/operation data).  No real model call, no paid
call, no permission auto-approval and no filesystem scan is performed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-s07-", dir=ROOT / ".probe"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "fixtures" / "rt5_parallel"))

from vsagent.core.agent.execution import execution_feedback as ef  # noqa: E402
from vsagent.core.agent.roles.prompt import estimate_tokens, reference_files  # noqa: E402
import rt5_contract_stubs as stubs  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "rt5_parallel"
CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def fixture_manifest_entry(rel: str) -> dict:
    manifest = load_json(FIX / "MANIFEST.json")
    for row in manifest["files"]:
        if row["path"] == rel:
            return row
    raise AssertionError(f"fixture not listed: {rel}")


def check_fixture_hash(rel: str) -> None:
    row = fixture_manifest_entry(rel)
    data = (FIX / rel).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    check(len(data) == row["bytes"] and digest == row["sha256"], f"S07-C00 fixture intact: {rel}")


CAPS = {
    "interpreter": {
        "status": "verified",
        "path": "/host/private/runtime/bin/python",
        "version": "3.12.11",
        "reason": "",
    },
    "verified_packages": {"numpy": "1.26.4", "pandas": "2.2.3", "scipy": "1.14.1"},
    "unprobed_packages": ["scikit-learn"],
    "probe_failed_packages": [{"name": "rdkit", "reason": "synthetic import failure"}],
    "unavailable_packages": {"pypdf": "synthetic unavailable"},
    "isolation_backend": {
        "status": "verified",
        "backend": "bwrap",
        "version": "synthetic-1",
        "directory": True,
        "network": True,
        "process": True,
        "resources": False,
    },
    "resource_limits": {
        "cpu": "unknown",
        "memory": "unknown",
        "pids": "unknown",
        "disk_quota": "unknown",
        "runtime_timeout_seconds": 600,
    },
    "verified_at": "2026-12-24T00:00:00Z",
}


def op(
    call_id: str,
    *,
    tool: str = "bash",
    input_version: str = "v1",
    params: dict | None = None,
    scope: str = "artifact#2",
    status: str = "success",
    result_id: str = "result_01",
    result_version: str = "v1",
    published_ref: str = "artifact#2",
    command: str = "python3 run.py",
    error_kind: str = "",
    display_clipped: bool = False,
    total_chars: int | None = None,
    visible_chars: int | None = None,
) -> ef.OperationRecord:
    return ef.OperationRecord(
        call_id=call_id,
        tool=tool,
        input_version=input_version,
        params=params or {"script": "run.py"},
        scope=scope,
        status=status,
        result_id=result_id,
        result_version=result_version,
        published_ref=published_ref,
        command=command,
        error_kind=error_kind,
        display_clipped=display_clipped,
        output_total_chars=total_chars,
        output_visible_chars=visible_chars,
    )


def feedback_context(
    *,
    task_id: str = "task_x",
    attempt: int = 1,
    step_no: int = 3,
    tool_calls: int = 4,
    reason: str = ef.REASON_REPEATED_READ,
    scope: str = "artifact#2",
    version: str = "v1",
    gap: str = "missing B value",
    context_estimate: int | None = 1000,
    reusable_results: tuple[ef.ReusableResult, ...] = (
        ef.ReusableResult("result_01", "v1", "artifact#2"),
    ),
    repeated_read_count: int = 2,
    trigger_evidence: dict | None = None,
    action_reason: str = "",
    explicit_full_processing: bool = False,
) -> ef.FeedbackContext:
    return ef.FeedbackContext(
        task_id=task_id,
        attempt=attempt,
        step_no=step_no,
        tool_calls=tool_calls,
        reason=reason,
        scope=scope,
        version=version,
        gap=gap,
        context_estimate=context_estimate,
        reusable_results=reusable_results,
        repeated_read_count=repeated_read_count,
        trigger_evidence=trigger_evidence or {"call_ids": ["call_1", "call_2"]},
        action_reason=action_reason,
        explicit_full_processing=explicit_full_processing,
    )


def check_contract() -> None:
    """C00/C01: frozen C7 event shape and read-only fixture integrity."""
    check(ef.CONTRACT_VERSION == stubs.CONTRACT_VERSION == "rt5-parallel-contracts/1.0.0",
          "S07-C00 contract version matches P00 stub")
    check(set(ef.FEEDBACK_EVENT_FIELDS) == set(stubs.CostFeedbackEvent.__annotations__),
          "S07-C00 C7 event fields match CostFeedbackEvent stub")
    manifest = load_json(FIX / "MANIFEST.json")
    check(manifest["fixture_version"] == "rt5-parallel-fixtures/1.0.0"
          and manifest["contract_version"] == ef.CONTRACT_VERSION,
          "S07-C00 fixture manifest version matches contract")
    for rel in (
        "01_mixed_input/input_declaration.json",
        "02_output_boundary/boundary_manifest.json",
        "02_output_boundary/json_over.json",
        "04_five_round_replay/inputs_v1/second_input.json",
        "04_five_round_replay/inputs_v2/second_input.json",
        "06_environment_faults/expired_reference.json",
    ):
        check_fixture_hash(rel)

    controller = ef.FeedbackController()
    decision = controller.evaluate(feedback_context())
    check(decision is not None, "S07-C01 valid context emits a feedback event")
    event = decision.event
    check(ef.validate_feedback_event(event) == [], "S07-C01 emitted event passes C7 validation")
    check(tuple(event.keys()) == ef.FEEDBACK_EVENT_FIELDS,
          "S07-C01 event keys are exactly the frozen C7 fields in order")
    check(event["message_len"] == len(decision.message) == decision.message_len,
          "S07-C01 message_len equals rendered message length")
    check(decision.blocking is False, "S07-C01 feedback is non-blocking")

    broken = dict(event)
    broken.pop("dedupe_key")
    check(ef.validate_feedback_event(broken), "S07-C01 missing field is rejected")
    broken = dict(event, extra_field=1)
    check(ef.validate_feedback_event(broken), "S07-C01 extra field is rejected")
    broken = dict(event, attempt=True)
    check(ef.validate_feedback_event(broken), "S07-C01 boolean attempt is rejected")
    broken = dict(event, tool_calls=-1)
    check(ef.validate_feedback_event(broken), "S07-C01 negative tool_calls is rejected")
    broken = dict(event, reusable_results="result_01")
    check(ef.validate_feedback_event(broken), "S07-C01 malformed reusable_results is rejected")
    broken = dict(event, dedupe_key="")
    check(ef.validate_feedback_event(broken), "S07-C01 empty dedupe_key is rejected")


def check_capabilities_and_rules() -> None:
    """C10-C14: capability-aware rules, relevant display, method limitations."""
    check(ef.programming_available("pocket", CAPS, bash_available=True),
          "S07-C10 Pocket with bash+verified interpreter gets programming rule")
    check(ef.programming_available("prepare", CAPS, bash_available=True),
          "S07-C10 Prepare with bash+verified interpreter gets programming rule")
    check(not ef.programming_available("pocket", CAPS, bash_available=False),
          "S07-C10 no-tool role does not get programming rule")
    check(not ef.programming_available("pocket", {"interpreter": {"status": "unprobed"}}, bash_available=True),
          "S07-C10 unprobed interpreter does not get programming rule")
    check(not ef.programming_available(
        "pocket", {"interpreter": {"status": "unavailable", "reason": "missing"}}, bash_available=True
    ), "S07-C10 unavailable interpreter does not get programming rule")
    check(ef.programming_available("any_role_with_bash", CAPS, bash_available=True),
          "S07-C10 applicability is capability-based, not role-name keyword based")
    guidance = ef.programming_guidance("pocket", CAPS, bash_available=True)
    check(guidance == ef.PROGRAMMING_RULES_TEXT,
          "S07-C10 capable role receives exact general programming rule text")
    check(ef.programming_guidance("pocket", CAPS, bash_available=False) == "",
          "S07-C10 no-tool role receives empty programming guidance")
    check("/host/private" not in guidance,
          "S07-C10 guidance does not expose host interpreter path")
    for phrase in (
        "现有数据能够直接满足要求时优先复用。",
        "已有成熟的软件能力能够可靠完成通用处理时，可以直接使用。",
        "需要特殊处理时，可以在授权范围内自行编写程序。",
        "选择方法时考虑正确性、适用范围、运行成本、",
        "实现复杂度和结果可验证性。",
        "不需要为了使用某个软件而增加额外工作。",
        "也不需要为了体现自主编程能力而重复实现已有功能。",
        "不要例行扫描安装目录或遍历软件环境。",
        "确实缺少必要能力时，说明这一限制对任务的影响。",
    ):
        check(phrase in guidance, f"S07-C10 rule keeps phrase: {phrase[:18]}")
    check("必须使用" not in guidance and "numpy" not in guidance,
          "S07-C10 rule never forces a specific library")
    check("{" not in guidance and "}" not in guidance,
          "S07-C10 guidance has no unresolved placeholders")


    brief = ef.capability_brief(CAPS)
    check("解释器：已验证（Python 3.12.11）" in brief, "S07-C11 brief shows verified interpreter")
    check("已验证库：numpy 1.26.4" in brief and "pandas 2.2.3" in brief,
          "S07-C11 brief lists verified packages with versions")
    check("未探测库：scikit-learn" in brief, "S07-C11 brief separates unprobed packages")
    check("探测失败库：rdkit（synthetic import failure）" in brief,
          "S07-C11 brief separates probe-failed packages with reason")
    check("明确不可用库：pypdf（synthetic unavailable）" in brief,
          "S07-C11 brief separates unavailable packages with reason")
    check("/host/private" not in brief, "S07-C11 brief hides host paths")
    filtered = ef.capability_brief(CAPS, relevant_packages=["numpy", "rdkit", "pypdf", "gemmi"])
    check("numpy 1.26.4" in filtered and "rdkit" in filtered and "pypdf" in filtered,
          "S07-C11 relevant filter keeps requested packages")
    check("pandas" not in filtered and "scipy" not in filtered and "scikit-learn" not in filtered,
          "S07-C11 relevant filter hides unrelated packages")
    check("未在能力清单中（状态未知）：gemmi" in filtered,
          "S07-C11 unknown package is reported unknown, not unavailable")
    full = ef.full_capability_list(CAPS)
    check("pandas 2.2.3" in full and "scipy 1.14.1" in full and "scikit-learn" in full,
          "S07-C11 full list available on demand")
    install_only = {
        "packages": [{"name": "numpy", "module": "numpy", "version": "1.26.4"}],
        "python_version": "3.12.11",
    }
    view = ef.capability_view(install_only)
    check(view.interpreter_status == "unknown" and view.verified_packages == {},
          "S07-C11 installation metadata is not promoted to functional verification")
    check(not ef.programming_available("pocket", install_only, bash_available=True),
          "S07-C11 install metadata alone does not unlock programming rule")
    check(ef.capability_brief(install_only) == "运行能力未提供（状态未知）",
          "S07-C11 missing capability object renders honest unknown")
    guided = ef.programming_guidance("pocket", CAPS, bash_available=True,
                                     relevant_packages=["numpy", "rdkit"])
    check("numpy 1.26.4" in guided and "rdkit" in guided and "pandas" not in guided,
          "S07-C11 programming guidance appends only relevant capability brief")

    check(ef.specified_method_status("numpy", CAPS)["status"] == "verified",
          "S07-C12 verified method reported verified")
    check(ef.method_notice("numpy", CAPS) == "",
          "S07-C12 verified method has no limitation notice")
    unavailable = ef.method_notice("pypdf", CAPS, task_impact="无法生成 PDF 文本")
    check("明确不可用" in unavailable and "synthetic unavailable" in unavailable
          and "无法生成 PDF 文本" in unavailable and "不擅自替换" in unavailable,
          "S07-C12 unavailable method states limitation, impact and no silent replacement")
    failed = ef.method_notice("rdkit", CAPS, task_impact="无法生成三维构象")
    check("探测失败" in failed and "无法生成三维构象" in failed and "不擅自替换" in failed,
          "S07-C12 probe-failed method states limitation and impact")
    unprobed = ef.method_notice("scikit-learn", CAPS)
    check("尚未探测" in unprobed and "不能确认可用" in unprobed,
          "S07-C12 unprobed method is not claimed usable")
    unknown = ef.method_notice("gemmi", CAPS)
    check("无法据此判定可用或不可用" in unknown and "不要例行扫描安装目录" in unknown,
          "S07-C12 unknown method is not guessed and no scan is requested")
    check("明确不可用" not in unknown and "探测失败" not in unknown,
          "S07-C12 unknown method is not mislabeled unavailable/probe_failed")

    # No routine scanning / installing: patch filesystem enumeration and call.
    original_listdir = os.listdir
    original_walk = os.walk
    original_iterdir = Path.iterdir
    original_glob = Path.glob

    def forbidden(*args, **kwargs):
        raise AssertionError("routine filesystem scan attempted")

    os.listdir = forbidden
    os.walk = forbidden
    Path.iterdir = forbidden
    Path.glob = forbidden
    try:
        ef.programming_guidance("pocket", CAPS, bash_available=True, relevant_packages=["numpy"])
        ef.capability_brief(CAPS)
        ef.full_capability_list(CAPS)
        ef.specified_method_status("gemmi", CAPS)
        ef.method_notice("gemmi", CAPS)
    finally:
        os.listdir = original_listdir
        os.walk = original_walk
        Path.iterdir = original_iterdir
        Path.glob = original_glob
    check(True, "S07-C14 capability/rule helpers perform no directory scan")


def check_goal_scenarios() -> None:
    """C13: five structured control scenarios (no keyword matching)."""
    direct = ef.assess_objective(ef.GoalContext(
        evidence_sufficient=True, scope="artifact#2", version="v1"))
    local = ef.assess_objective(ef.GoalContext(
        local_gap="missing B value", scope="artifact#2", version="v1"))
    batch = ef.assess_objective(ef.GoalContext(batch=True, batch_size=12))
    batch_size = ef.assess_objective(ef.GoalContext(batch_size=2))
    redo = ef.assess_objective(ef.GoalContext(
        user_requested_recompute=True, batch=True, full_review=True))
    review = ef.assess_objective(ef.GoalContext(
        full_review=True, local_gap="check every row", scope="artifact#2", version="v1"))
    check(direct.mode == ef.MODE_DIRECT_EXPLAIN and not direct.allow_script
          and direct.allow_reuse and "直接解释" in direct.advice,
          "S07-C13 existing evidence is sufficient -> direct explanation, no script required")
    check(local.mode == ef.MODE_LOCAL_GAP and local.allow_script
          and local.required_gap == "missing B value" and local.allow_reuse,
          "S07-C13 local gap -> only fill the gap, reuse existing results")
    check(batch.mode == ef.MODE_BATCH and batch_size.mode == ef.MODE_BATCH
          and batch.allow_script and batch.allow_reuse,
          "S07-C13 batch task allows autonomous script and mature library reuse")
    check("成熟库" in batch.advice and "正确性、适用范围、运行成本" in batch.advice
          and "实现复杂度和结果可验证性" in batch.advice,
          "S07-C13 batch advice names the five method-choice criteria")
    check(redo.mode == ef.MODE_USER_RECOMPUTE and not redo.allow_reuse
          and redo.explicit_full_processing and redo.non_blocking
          and "不能复用旧结果" in redo.advice,
          "S07-C13 user-requested recompute forbids reusing old result")
    check(review.mode == ef.MODE_FULL_REVIEW and review.explicit_full_processing
          and review.non_blocking and review.allow_reuse,
          "S07-C13 full review is explicit and non-blocking")
    check(len({direct.mode, local.mode, batch.mode, redo.mode, review.mode}) == 5,
          "S07-C13 five control scenarios are distinct")
    check(not direct.explicit_full_processing and local.non_blocking
          and batch.non_blocking,
          "S07-C13 normal scenarios are non-blocking")


def check_reuse_judgement() -> None:
    """C20-C26: objective reuse judgement, no command-string similarity."""
    history = [op("call_1", params={"script": "run.py", "seed": 1},
                  command="python3 run.py --seed 1")]
    current = op("call_2", params={"script": "run.py", "seed": 1},
                 command="python ./run.py --seed 1")
    decision = ef.judge_reuse(current, history)
    check(decision.reusable and decision.reason == ef.REASON_REUSABLE,
          "S07-C20 same structured conditions are reusable despite different command text")
    check(decision.reusable_result is not None
          and decision.reusable_result.result_id == "result_01"
          and decision.reusable_result.version == "v1"
          and decision.reusable_result.scope == "artifact#2",
          "S07-C20 reusable result reference is returned")
    check(decision.matched is not None and decision.matched.call_id == "call_1",
          "S07-C20 matched call id is retained as evidence")
    check(decision.evidence.get("command_compared") is False,
          "S07-C20 judgement records that command strings were not compared")

    same_command = "python3 run.py --seed 1"
    changed_input = ef.judge_reuse(
        op("call_2", input_version="v2", params={"script": "run.py", "seed": 1}, command=same_command),
        history,
    )
    check(not changed_input.reusable and changed_input.reason == ef.REUSE_MODIFIED_CONDITION
          and "input_version" in changed_input.changed_fields,
          "S07-C21 same command with changed input version is not reusable")
    changed_params = ef.judge_reuse(
        op("call_2", params={"script": "run.py", "seed": 2}, command=same_command),
        history,
    )
    check(not changed_params.reusable and changed_params.reason == ef.REUSE_MODIFIED_CONDITION
          and "params" in changed_params.changed_fields,
          "S07-C21 same command with changed params is not reusable")
    changed_scope = ef.judge_reuse(
        op("call_2", scope="artifact#3", params={"script": "run.py", "seed": 1}, command=same_command),
        history,
    )
    check(not changed_scope.reusable and changed_scope.reason == ef.REUSE_MODIFIED_CONDITION
          and "scope" in changed_scope.changed_fields,
          "S07-C21 same command with changed scope is not reusable")
    version_mismatch = ef.judge_reuse(current, history, requested_version="v2")
    check(not version_mismatch.reusable
          and version_mismatch.reason == ef.REUSE_MODIFIED_CONDITION
          and "result_version" in version_mismatch.changed_fields,
          "S07-C21 requested result version mismatch is not reusable")

    # P00 five-round fixture: v1 -> v2 changes only second_input.json (B 5.56 -> 5.90).
    v1_data = load_json(FIX / "04_five_round_replay/inputs_v1/second_input.json")
    v2_data = load_json(FIX / "04_five_round_replay/inputs_v2/second_input.json")
    v1_b = next(row["value"] for row in v1_data["objects"] if row["object_key"] == "obj_B")
    v2_b = next(row["value"] for row in v2_data["objects"] if row["object_key"] == "obj_B")
    check(v1_data["input_version"] == "v1" and v2_data["input_version"] == "v2"
          and v1_b == 5.56 and v2_b == 5.9,
          "S07-C22 fixture v1/v2 input version and B change are as declared")
    check((FIX / "04_five_round_replay/inputs_v1/report_dir/report.md").read_bytes()
          == (FIX / "04_five_round_replay/inputs_v2/report_dir/report.md").read_bytes(),
          "S07-C22 unaffected fixture files remain byte-identical")
    v1_op = op("call_v1", input_version="v1", params={"dataset": "second_input"},
               scope="second_input", result_id="result_replay_0001", result_version="v1",
               command="python analyze.py second_input.json")
    v2_current = op("call_v2", input_version="v2", params={"dataset": "second_input"},
                    scope="second_input", result_id="", result_version="",
                    command="python analyze.py second_input.json")
    v2_decision = ef.judge_reuse(v2_current, [v1_op])
    check(not v2_decision.reusable and v2_decision.reason == ef.REUSE_MODIFIED_CONDITION
          and "input_version" in v2_decision.changed_fields
          and v2_decision.evidence.get("previous_input_version") == "v1",
          "S07-C22 input v1 result is not reused after input changes to v2")
    v2_done = op("call_v2", input_version="v2", params={"dataset": "second_input"},
                 scope="second_input", result_id="result_replay_0002", result_version="v2",
                 command="python analyze.py second_input.json")
    v2_next = op("call_v3", input_version="v2", params={"dataset": "second_input"},
                 scope="second_input", result_id="", result_version="",
                 command="python analyze.py second_input.json")
    v2_reuse = ef.judge_reuse(v2_next, [v1_op, v2_done])
    check(v2_reuse.reusable and v2_reuse.reusable_result.result_id == "result_replay_0002",
          "S07-C22 new v2 result is reusable for same v2 conditions")
    other_scope = ef.judge_reuse(
        op("call_other", input_version="v1", params={"dataset": "report_dir"},
           scope="report_dir", result_id="", result_version=""),
        [op("call_report", input_version="v1", params={"dataset": "report_dir"},
            scope="report_dir", result_id="result_report_1", result_version="v1")],
    )
    check(other_scope.reusable and other_scope.reusable_result.result_id == "result_report_1",
          "S07-C22 unaffected scope keeps its reusable result")

    for reason in ef.NON_REUSE_REASONS:
        explicit = ef.judge_reuse(op("call_2"), history, requested_reason=reason)
        check(not explicit.reusable and explicit.reason == reason,
              f"S07-C23 explicit reason {reason} is not misclassified as reusable")
        check(explicit.evidence.get("requested_reason") == reason
              and explicit.evidence.get("command_compared") is False,
              f"S07-C23 explicit reason {reason} retains evidence")
    failed_history = [op("call_fail", status="error", error_kind="syntax",
                         result_id="", result_version="")]
    fixed = op("call_fix", params={"script": "run_fixed.py"})
    fix_decision = ef.judge_reuse(fixed, failed_history, requested_reason=ef.REUSE_FAILURE_FIX)
    check(not fix_decision.reusable and fix_decision.reason == ef.REUSE_FAILURE_FIX,
          "S07-C23 failure fix is marked with its own reason")
    plain_retry = ef.judge_reuse(fixed, failed_history)
    check(not plain_retry.reusable and plain_retry.reason == ef.REASON_FAILED_RESULT,
          "S07-C24 failed execution result is not reusable")
    unpublished = ef.judge_reuse(
        op("call_2", result_id="", result_version=""),
        [op("call_1", result_id="", result_version="")],
    )
    check(not unpublished.reusable and unpublished.reason == ef.REASON_UNPUBLISHED_RESULT,
          "S07-C24 result without published reference is not reusable")
    no_history = ef.judge_reuse(op("call_2"), [])
    check(not no_history.reusable and no_history.reason == ef.REASON_NO_REUSABLE_RESULT,
          "S07-C24 missing history reports no reusable result")


    expired_ref = load_json(FIX / "06_environment_faults/expired_reference.json")
    check(expired_ref["recoverable"] is True
          and expired_ref["expiry"] == "2000-01-01T00:00:00Z",
          "S07-C25 expired fixture keeps declared fields")
    check(ef.reusable_from_result_ref(expired_ref, scope="artifact#2") is None,
          "S07-C25 expired C3 reference is not advertised as reusable")
    good_ref = {
        "result_id": "result_ok",
        "version": "v1",
        "status": "success",
        "source_complete": True,
        "stored": True,
        "recoverable": True,
        "expiry": "",
    }
    built = ef.reusable_from_result_ref(good_ref, scope="artifact#2")
    check(built is not None and built.result_id == "result_ok"
          and built.version == "v1" and built.scope == "artifact#2",
          "S07-C25 valid C3 reference builds reusable result")
    check(ef.reusable_from_result_ref(dict(good_ref, source_complete=False)) is None
          and ef.reusable_from_result_ref(dict(good_ref, stored=False)) is None
          and ef.reusable_from_result_ref(dict(good_ref, recoverable=False)) is None
          and ef.reusable_from_result_ref(dict(good_ref, status="error")) is None,
          "S07-C25 incomplete/revoked/error references are not reusable")

    boundary = load_json(FIX / "02_output_boundary/boundary_manifest.json")
    rows = {row["path"]: row for row in boundary["files"]}
    over_text = (FIX / "02_output_boundary/json_over.json").read_text(encoding="utf-8")
    check(len(over_text) == rows["json_over.json"]["chars"] == 12000,
          "S07-C26 boundary fixture json_over has 12,000 chars")
    clipped_ref = {
        "result_id": "result_clip",
        "version": "v1",
        "status": "success",
        "source_complete": True,
        "stored": True,
        "total_chars": len(over_text),
        "visible_chars": 4000,
        "visible_ranges": [[0, 4000]],
        "omitted_ranges": [[4000, len(over_text)]],
        "recoverable": True,
        "expiry": "",
    }
    check(ef.result_ref_clipped(clipped_ref),
          "S07-C26 C3 reference with omitted ranges is clipped")
    check(not ef.result_ref_clipped({
        "total_chars": rows["json_3999.json"]["chars"],
        "visible_chars": rows["json_3999.json"]["chars"],
        "omitted_ranges": [],
    }) and not ef.result_ref_clipped({
        "total_chars": rows["json_4000.json"]["chars"],
        "visible_chars": rows["json_4000.json"]["chars"],
        "omitted_ranges": [],
    }), "S07-C26 3,999/4,000 char references are not clipped")
    check(ef.result_ref_clipped({
        "total_chars": rows["csv_4001.csv"]["chars"],
        "visible_chars": 4000,
        "omitted_ranges": [[4000, rows["csv_4001.csv"]["chars"]]],
    }), "S07-C26 4,001 char reference is clipped")


def check_triggers() -> None:
    """C30-C35: trigger conditions only fire on objective, useful facts."""
    read_ops = [
        op(f"call_{i}", tool="read", params={"path": "meta.json"},
           result_id=f"result_read_{i}", result_version="v1", command="")
        for i in (1, 2, 3)
    ]
    finding = ef.detect_trigger(read_ops, gap="missing B value", scope="artifact#2", version="v1")
    check(finding is not None and finding.reason == ef.REASON_REPEATED_READ,
          "S07-C30 repeated reads of the same acquired scope trigger repeated_read")
    check(finding.repeated_read_count == 2
          and finding.evidence.get("call_ids") == ["call_2", "call_3"],
          "S07-C30 repeated_read_count counts repeats after acquisition")
    check(finding.evidence.get("tools") == ["read", "read"],
          "S07-C30 trigger evidence includes objective call facts")
    new_ops = [
        op("call_1", tool="read", params={"path": "a.json"}, result_id="r1", command=""),
        op("call_2", tool="read", params={"path": "b.json"}, result_id="r2", command=""),
    ]
    check(ef.detect_trigger(new_ops, gap="missing B", scope="artifact#2", version="v1") is None,
          "S07-C30 reads of new scope do not trigger a repeat hint")

    rerun_ops = [
        op("call_1", params={"script": "run.py"}, result_id="result_01", result_version="v1"),
        op("call_2", params={"script": "run.py"}, result_id="result_02", result_version="v1"),
    ]
    finding = ef.detect_trigger(rerun_ops, gap="missing B", scope="artifact#2", version="v1")
    check(finding is not None and finding.reason == ef.REASON_UNCHANGED_RERUN,
          "S07-C31 unchanged rerun of same program triggers unchanged_rerun")
    check(finding.evidence.get("call_ids") == ["call_1", "call_2"]
          and finding.evidence.get("result_ids") == ["result_01", "result_02"],
          "S07-C31 unchanged_rerun evidence keeps call and result ids")
    changed = [
        rerun_ops[0],
        op("call_2", params={"script": "run.py", "seed": 2},
           result_id="result_02", result_version="v1"),
    ]
    check(ef.detect_trigger(changed, gap="missing B", scope="artifact#2", version="v1") is None,
          "S07-C31 changed program parameters do not trigger unchanged_rerun")

    clipped_ops = [
        op("call_1", params={"script": "dump.py"}, result_id="result_clip",
           result_version="v1", display_clipped=True, total_chars=12000, visible_chars=4000),
        op("call_2", tool="read", params={"path": "result_clip"},
           result_id="result_clip", result_version="v1", command=""),
    ]
    finding = ef.detect_trigger(clipped_ops, gap="missing B", scope="artifact#2", version="v1")
    check(finding is not None and finding.reason == ef.REASON_DISPLAY_TRUNCATED_REREAD,
          "S07-C32 reread of display-clipped result triggers display_truncated_reread")
    check(finding.evidence.get("result_id") == "result_clip"
          and finding.evidence.get("total_chars") == 12000
          and finding.evidence.get("visible_chars") == 4000
          and finding.evidence.get("call_ids") == ["call_1", "call_2"],
          "S07-C32 clipped trigger evidence keeps ranges and call ids")
    sustained = [
        op("call_a", display_clipped=True, total_chars=12000, visible_chars=4000,
           result_id="result_a"),
        op("call_b", display_clipped=True, total_chars=12000, visible_chars=4000,
           result_id="result_b"),
    ]
    sustained_finding = ef.detect_trigger(
        sustained, gap="missing B", scope="artifact#2", version="v1")
    check(sustained_finding is not None
          and sustained_finding.reason == ef.REASON_DISPLAY_TRUNCATED_REREAD
          and sustained_finding.evidence.get("sustained_clipped_outputs") == 2,
          "S07-C32 sustained outputs over visible range trigger format/recovery hint")
    sustained_hint = ef.FeedbackController().evaluate(ef.FeedbackContext(
        task_id="task_sus", attempt=1, step_no=2, tool_calls=2,
        reason=sustained_finding.reason, scope=sustained_finding.scope,
        version=sustained_finding.version, gap=sustained_finding.gap,
        trigger_evidence=sustained_finding.evidence,
    ))
    check(sustained_hint is not None and "调整输出形式" in sustained_hint.message,
          "S07-C32 sustained clipped output hint suggests output form or recovery")

    failure_ops = [
        op("call_1", status="error", error_kind="nonzero", result_id="", result_version=""),
        op("call_2", status="error", error_kind="nonzero", result_id="", result_version=""),
    ]
    finding = ef.detect_trigger(failure_ops, gap="missing B", scope="artifact#2", version="v1")
    check(finding is not None and finding.reason == ef.REASON_REPEATED_FAILURE_SAME_CONDITION,
          "S07-C33 repeated failure under unchanged condition triggers failure hint")
    check(finding.evidence.get("error_kinds") == ["nonzero", "nonzero"]
          and finding.evidence.get("call_ids") == ["call_1", "call_2"],
          "S07-C33 repeated failure evidence keeps error kinds and call ids")
    changed_failure = [
        failure_ops[0],
        op("call_2", status="error", params={"script": "other.py"},
           error_kind="nonzero", result_id="", result_version=""),
    ]
    check(ef.detect_trigger(changed_failure, gap="missing B", scope="artifact#2", version="v1") is None,
          "S07-C33 changed failure condition does not trigger failure hint")


    growth_ops = [
        op("call_1", tool="read", params={"path": "a.json"}, result_id="r1", command=""),
        op("call_2", tool="read", params={"path": "b.json"}, result_id="r2", command=""),
    ]
    finding = ef.detect_trigger(
        growth_ops,
        gap="missing B",
        scope="artifact#2",
        version="v1",
        context_estimates=[1000, 1800, 4500],
        growth_source="tool_output",
    )
    check(finding is not None and finding.reason == ef.REASON_CONTEXT_GROWTH,
          "S07-C34 large context growth with unchanged gap triggers context_growth")
    check(finding.evidence.get("baseline_context") == 1000
          and finding.evidence.get("current_context") == 4500
          and finding.evidence.get("growth_tokens") == 3500
          and finding.evidence.get("growth_source") == "tool_output",
          "S07-C34 context_growth evidence keeps baseline, current and source")

    cost_ops = [
        op(f"call_{i}", tool="read", params={"path": "meta.json"},
           result_id=f"result_read_{i}", result_version="v1", command="")
        for i in range(1, 6)
    ]
    finding = ef.detect_trigger(
        cost_ops,
        gap="missing B",
        scope="artifact#2",
        version="v1",
        cost_estimates=[100, 300, 700, 1200, 1800],
    )
    check(finding is not None and finding.reason == ef.REASON_COST_GROWTH_NO_GAP_CHANGE,
          "S07-C34 cost growth over acquired scope triggers cost_growth_no_gap_change")
    check(finding.evidence.get("cost_source") == "cost_estimates"
          and finding.evidence.get("cost_growth") == 1700
          and finding.evidence.get("operations") == 5,
          "S07-C34 cost growth evidence keeps source and growth")
    check(ef.detect_trigger(
        cost_ops,
        gap="missing B",
        scope="artifact#2",
        version="v1",
        cost_estimates=[100, 150, 200, 250, 300],
        policy=ef.FeedbackPolicy(min_repeated_reads=10, min_cost_growth_tokens=1000),
    ) is None, "S07-C34 small cost growth does not trigger cost_growth hint")

    ready = ef.detect_trigger([], gap="", scope="artifact#2", version="v1",
                              required_outputs_ready=True)
    check(ready is not None and ready.reason == ef.REASON_DELIVERY_READY and ready.gap == "",
          "S07-C35 ready outputs with empty gap trigger delivery_ready")
    check(ef.detect_trigger([], gap="", scope="", version="v1",
                            required_outputs_ready=True) is None,
          "S07-C35 no reliable scope never injects a hint")
    check(ef.detect_trigger([], gap="missing B", scope="artifact#2", version="v1",
                            required_outputs_ready=True) is None,
          "S07-C35 non-empty gap is not treated as delivery ready")
    check(ef.detect_trigger(read_ops, gap="missing B", scope="", version="v1") is not None,
          "S07-C35 reliable operation scope can supply scope when explicit scope empty")
    check(ef.detect_trigger([], gap="missing B", scope="artifact#2", version="v1") is None,
          "S07-C35 empty operation history without delivery readiness emits nothing")
    ready_controller = ef.FeedbackController()
    ready_decision = ready_controller.evaluate(feedback_context(
        task_id="task_ready", attempt=1, step_no=5, tool_calls=6,
        reason=ef.REASON_DELIVERY_READY, scope="artifact#2", version="v1",
        gap="", reusable_results=(), repeated_read_count=0,
    ))
    check(ready_decision is not None and "可直接交付" in ready_decision.message
          and "已有可复用结果" not in ready_decision.message,
          "S07-C35 delivery_ready without reusable refs does not claim a reusable result")


def check_controller() -> None:
    """C36-C41: dedupe, stale clearing, audit, context accounting, no limits."""
    controller = ef.FeedbackController()
    context = feedback_context()
    first = controller.evaluate(context)
    second = controller.evaluate(context)
    check(first is not None and second is None,
          "S07-C36 same task/attempt/reason/version/scope is deduped")
    expected_key = ef.make_dedupe_key("task_x", 1, ef.REASON_REPEATED_READ, "v1", "artifact#2")
    check(first.dedupe_key == expected_key == first.event["dedupe_key"],
          "S07-C36 dedupe key contains task, attempt, reason, version and scope")
    check("task_x" in expected_key and "|1|" in expected_key
          and ef.REASON_REPEATED_READ in expected_key and "v1" in expected_key
          and "artifact#2" in expected_key,
          "S07-C36 dedupe key components are readable and deterministic")
    check(first.message.startswith("已有 result_01（v1） 覆盖 artifact#2，本次缺口为 missing B value。可按需复用。"),
          "S07-C36 message uses the objective reusable-result template")
    check("最近 2 次操作均为已有结果的再次读取。" in first.message,
          "S07-C36 repeated_read message states objective repeat count")
    check("剩余" not in first.message and "remaining" not in first.message.lower(),
          "S07-C36 message is not a remaining-quota prompt")

    new_attempt = controller.evaluate(feedback_context(attempt=2))
    check(new_attempt is not None and new_attempt.dedupe_key != first.dedupe_key,
          "S07-C36 retry attempt does not inherit previous attempt dedupe")
    new_reason = controller.evaluate(feedback_context(reason=ef.REASON_CONTEXT_GROWTH))
    check(new_reason is not None and new_reason.dedupe_key != first.dedupe_key,
          "S07-C36 different reason emits a separate hint")
    new_version = controller.evaluate(feedback_context(version="v2"))
    check(new_version is not None and new_version.dedupe_key != first.dedupe_key,
          "S07-C36 different version emits a separate hint")
    new_scope = controller.evaluate(feedback_context(scope="artifact#3"))
    check(new_scope is not None and new_scope.dedupe_key != first.dedupe_key,
          "S07-C36 different scope emits a separate hint")
    mapping_ref = controller.evaluate(ef.FeedbackContext(
        task_id="task_map", attempt=1, step_no=1, tool_calls=1,
        reason=ef.REASON_REPEATED_READ, scope="artifact#2", version="v1",
        gap="missing B", context_estimate=None,
        reusable_results=({"result_id": "result_map", "version": "v1", "scope": "artifact#2"},),
        repeated_read_count=1,
    ))
    check(mapping_ref is not None
          and mapping_ref.event["reusable_results"][0]["result_id"] == "result_map",
          "S07-C36 C3-style reusable mapping is accepted as input")
    monotonic = ef.FeedbackController()
    check(monotonic.evaluate(feedback_context(task_id="task_mono", step_no=5)) is not None,
          "S07-C36 monotonic step event emits")
    try:
        monotonic.evaluate(feedback_context(task_id="task_mono", step_no=4,
                                            reason=ef.REASON_CONTEXT_GROWTH))
    except ValueError:
        pass
    else:
        raise AssertionError("S07-C36 decreasing step_no must be rejected")
    check(True, "S07-C36 decreasing step_no is rejected within an attempt")

    stale = ef.FeedbackController()
    old = stale.evaluate(feedback_context())
    check(old is not None and len(stale.active_reminders("task_x", 1)) == 1,
          "S07-C37 emitted reminder is active before new evidence")
    cleared = stale.note_evidence(
        "task_x", 1, scope="artifact#2", version="v2",
        result_id="result_02", gap="new gap",
    )
    check(cleared == [old.dedupe_key] and stale.active_reminders("task_x", 1) == [],
          "S07-C37 new evidence clears the stale active reminder")
    records = stale.audit_records("task_x", 1)
    check(len(records) == 1 and records[0]["active"] is False
          and records[0]["cleared_reason"] == "new_evidence",
          "S07-C37 cleared reminder is marked in the audit trail")
    check(stale.evaluate(feedback_context()) is None,
          "S07-C37 stale version reminder is not re-emitted after new evidence")
    fresh = stale.evaluate(feedback_context(version="v2", gap="new gap",
                                            context_estimate=1200))
    check(fresh is not None and fresh.dedupe_key != old.dedupe_key,
          "S07-C37 new version can emit one new reminder")
    check(stale.evaluate(feedback_context(version="v2", gap="new gap")) is None,
          "S07-C37 new version reminder is deduped on repeat")
    check(stale.note_evidence(
        "task_x", 1, scope="artifact#2", version="v2",
        result_id="result_02", gap="new gap",
    ) == [] and len(stale.active_reminders("task_x", 1)) == 1,
          "S07-C37 identical evidence is not treated as new evidence")
    check(stale.note_choice(fresh.dedupe_key, "reused_result") is True,
          "S07-C37 subsequent choice can be recorded")
    check(stale.audit_records("task_x", 1)[-1]["subsequent_choice"] == "reused_result",
          "S07-C37 recorded choice is stored in the audit trail")
    check(stale.note_choice("missing-key", "continued") is False,
          "S07-C37 unknown dedupe key does not create an audit record")


    unlimited = ef.FeedbackController()
    big = unlimited.evaluate(feedback_context(
        task_id="task_big", attempt=7, step_no=999, tool_calls=10000,
        reason=ef.REASON_REPEATED_READ, version="v1", scope="artifact#2",
    ))
    check(big is not None and big.blocking is False,
          "S07-C38 large objective call/step counts never block or suppress a useful hint")
    check(not hasattr(unlimited, "max_steps") and not hasattr(unlimited, "max_calls"),
          "S07-C38 controller exposes no hard step/call limit")
    for reason in ef.TRIGGER_REASONS:
        event = {
            "task_id": "task_r", "attempt": 1, "step_no": 5, "tool_calls": 9,
            "context_estimate": 47000,
            "reusable_results": [{"result_id": "result_01", "version": "v1", "scope": "artifact#2"}],
            "repeated_read_count": 2, "reason": reason, "scope": "artifact#2",
            "gap": "" if reason == ef.REASON_DELIVERY_READY else "missing B",
            "dedupe_key": "k", "message_len": 0,
        }
        rendered = ef.render_feedback_message(event, growth_source="tool_output")
        check(bool(rendered) and "剩余" not in rendered and "remaining" not in rendered.lower(),
              f"S07-C38 rendered hint has no quota wording: {reason}")
        check(len(rendered) <= 280, f"S07-C38 rendered hint stays bounded: {reason}")

    blocked = ef.FeedbackController()
    blocked_ops = [
        op("call_1", tool="read", params={"path": "meta.json"}, result_id="r1", command=""),
        op("call_2", tool="read", params={"path": "meta.json"}, result_id="r2", command=""),
        op("call_3", tool="read", params={"path": "meta.json"}, result_id="r3", command=""),
    ]
    check(blocked.observe(
        "task_full", 1, step_no=5, tool_calls=8, gap="missing B",
        operations=blocked_ops, scope="artifact#2", version="v1",
        explicit_full_processing=True,
    ) is None, "S07-C39 explicit full processing suppresses optional hint")
    for action_reason in ef.NON_REUSE_REASONS:
        check(blocked.observe(
            "task_action", 1, step_no=5, tool_calls=8, gap="missing B",
            operations=blocked_ops, scope="artifact#2", version="v1",
            action_reason=action_reason,
        ) is None, f"S07-C39 action reason {action_reason} suppresses duplicate hint")
    check(blocked.evaluate(feedback_context(explicit_full_processing=True)) is None
          and blocked.evaluate(feedback_context(action_reason=ef.REUSE_USER_REDO)) is None,
          "S07-C39 evaluate also honors explicit full processing / user redo")
    check(blocked.evaluate(feedback_context(
        scope="", reason=ef.REASON_REPEATED_READ)) is None,
          "S07-C39 no reliable scope injects nothing")

    accounting = ef.FeedbackController()
    first = accounting.evaluate(feedback_context(
        task_id="task_ctx", attempt=1, step_no=1, tool_calls=1,
        context_estimate=1000, reason=ef.REASON_REPEATED_READ, version="v1",
    ))
    check(first is not None and first.event["context_estimate"] == 1000,
          "S07-C40 first feedback estimate uses caller base")
    feedback_tokens = estimate_tokens(first.message)
    check(feedback_tokens > 0, "S07-C40 feedback text has a positive token estimate")
    check(accounting.context_estimate("task_ctx", 1, 1000) == 1000 + feedback_tokens,
          "S07-C40 injected feedback text counts in later context estimates")
    second = accounting.evaluate(feedback_context(
        task_id="task_ctx", attempt=1, step_no=2, tool_calls=2,
        context_estimate=1000, reason=ef.REASON_UNCHANGED_RERUN, version="v2",
    ))
    check(second is not None
          and second.event["context_estimate"] == 1000 + feedback_tokens,
          "S07-C40 second event includes previous feedback tokens")
    unknown = accounting.evaluate(feedback_context(
        task_id="task_ctx", attempt=2, step_no=1, tool_calls=1,
        context_estimate=None, reason=ef.REASON_REPEATED_READ, version="v1",
    ))
    check(unknown is not None and unknown.event["context_estimate"] is None,
          "S07-C40 unknown context estimate stays None, not zero")

    sink = ef.FeedbackLog()
    audited = ef.FeedbackController(sink=sink)
    decision = audited.observe(
        "task_audit", 1, step_no=4, tool_calls=6, gap="missing B",
        operations=blocked_ops, scope="artifact#2", version="v1",
        context_estimate=2000, growth_source="tool_output",
    )
    check(decision is not None, "S07-C41 observe emits audited reminder")
    records = audited.audit_records("task_audit", 1)
    check(len(records) == 1 and records[0]["message"] == decision.message
          and records[0]["message_len"] == len(decision.message) == decision.event["message_len"],
          "S07-C41 audit record saves message, message_len and event")
    check(records[0]["subsequent_choice"] == "unknown",
          "S07-C41 subsequent choice starts unknown")
    evidence = records[0]["trigger_evidence"]
    check(isinstance(evidence, dict) and bool(evidence.get("call_ids")),
          "S07-C41 audit record saves trigger evidence")
    check(sink.events() == audited.events() == [decision.event],
          "S07-C41 sink receives the same C7 event as controller")
    check(audited.note_choice(decision.dedupe_key, "continued", note="simulated") is True
          and audited.audit_records("task_audit", 1)[0]["subsequent_choice"] == "continued",
          "S07-C41 subsequent choice update is persisted")


def check_cost_meter() -> None:
    """C50-C52: timing separation, I/O unknowns, supplier cost unknowns."""
    meter = ef.CostMeter()
    meter.record_timing("execution", 0, 10)
    meter.record_timing("execution", 8, 12)
    meter.record_timing("queue", 5, 8)
    meter.record_timing("approval", 7, 12)
    timing = meter.timing_summary()
    check(timing["execution_seconds"] == 12.0,
          "S07-C50 overlapping execution intervals are unioned")
    check(timing["queue_seconds"] == 3.0 and timing["approval_seconds"] == 5.0,
          "S07-C50 queue and approval are metered separately")
    check(timing["total_wall_seconds"] == 12.0,
          "S07-C50 total wall time is the union, not a sum")
    check(timing["sum_category_seconds"] == 20.0 and timing["overlap_seconds"] == 8.0,
          "S07-C50 overlapping periods are reported, not directly added")
    check(timing["overlaps"]["execution_queue"] == 3.0
          and timing["overlaps"]["execution_approval"] == 5.0
          and timing["overlaps"]["queue_approval"] == 1.0,
          "S07-C50 pairwise overlaps are reported separately")
    for bad in (lambda: meter.record_timing("other", 0, 1),
                lambda: meter.record_timing("execution", 2, 1),
                lambda: meter.record_timing("execution", float("nan"), 1)):
        try:
            bad()
        except ValueError:
            pass
        else:
            raise AssertionError("S07-C50 invalid timing must raise ValueError")
    check(True, "S07-C50 invalid timing inputs are rejected")

    approval_meter = ef.CostMeter()
    event = approval_meter.record_approval(
        "approval_1", 20, 23, decision="once", reason="bash")
    approval_summary = approval_meter.timing_summary()
    check(event["decision"] == "once" and event["wait_seconds"] == 3.0
          and approval_summary["approval_seconds"] == 3.0
          and approval_summary["approval_events"][0]["approval_id"] == "approval_1",
          "S07-C50 approval events and wait time are recorded without auto-approval")

    meter.record_io("read_result", read_bytes=100, write_bytes=20)
    meter.record_io("unknown_result", read_bytes=None, write_bytes=5)
    io = meter.io_summary()
    check(io["records"] == 2 and io["read_bytes"] == 100 and io["write_bytes"] == 25,
          "S07-C51 known I/O bytes are summed")
    check(io["unknown_read_records"] == 1 and io["unknown_records"] == 1,
          "S07-C51 unknown I/O stays unknown and is counted, not silently zeroed")

    requests = ef.CostMeter()
    requests.record_request(ef.RequestUsage(
        "req_1", input_tokens=1000, output_tokens=200, cached_tokens=600,
        supplier_available=False,
    ))
    summary = requests.request_summary()
    check(summary["requests"] == 1 and summary["input_tokens"] == 1000
          and summary["output_tokens"] == 200 and summary["cached_tokens"] == 600,
          "S07-C52 known provider tokens are recorded")
    check(summary["supplier_cost"] == "unknown" and summary["supplier_cost_unknown"] is True
          and summary["price_basis"] == "unknown"
          and summary["price_derived_from_cache_hits"] is False,
          "S07-C52 unavailable supplier cost stays unknown; cache hits do not imply price")
    requests.record_request(ef.RequestUsage(
        "req_2", input_tokens=None, output_tokens=None, cached_tokens=None,
        supplier_available=False, local_estimate=True,
    ))
    summary = requests.request_summary()
    check(summary["input_tokens"] == "unknown" and summary["output_tokens"] == "unknown"
          and summary["cached_tokens"] == "unknown"
          and summary["known_input_tokens"] == 1000 and summary["known_output_tokens"] == 200,
          "S07-C52 unknown provider tokens are not converted to zero")
    check(summary["unknown_token_requests"] == 1 and summary["provider_tokens_complete"] is False
          and summary["local_estimate_requests"] == 1,
          "S07-C52 local estimates are tracked separately from provider usage")
    paid = ef.CostMeter()
    paid.record_request(ef.RequestUsage(
        "req_paid", input_tokens=10, output_tokens=5, cached_tokens=2,
        supplier_cost=0.25, currency="USD", supplier_available=True,
    ))
    paid_summary = paid.request_summary()
    check(paid_summary["supplier_cost"] == 0.25 and paid_summary["currency"] == "USD"
          and paid_summary["price_basis"] == "supplier_usage"
          and paid_summary["price_derived_from_cache_hits"] is False,
          "S07-C52 supplier-provided cost is used as provided")
    snapshot = meter.snapshot()
    check(snapshot["contract_version"] == ef.CONTRACT_VERSION
          and set(snapshot) == {"contract_version", "timing", "io", "requests"},
          "S07-C52 cost snapshot carries contract version and sections")


def check_rules_reference() -> None:
    """C60-C61: reference file content, loading entry, old-instruction scan."""
    ref_path = ROOT / "dist" / "rules" / "references" / "programming.md"
    check(ref_path.is_file(), "S07-C60 programming.md reference exists")
    content = ref_path.read_text(encoding="utf-8")
    check(ef.PROGRAMMING_RULES_TEXT in content,
          "S07-C60 reference contains exact general programming rule text")
    check(ef.PROGRAMMING_REFERENCE_NAME == "programming.md"
          and ef.PROGRAMMING_REFERENCE_TOPIC[0] == "programming.md",
          "S07-C60 reference topic constant points to programming.md")
    for phrase in (
        "未探测、探测失败、明确不可用分别记录",
        "不把安装版本当作功能验证",
        "命令字符串相似不能证明等价",
        "修改条件、独立复核、主动刷新、用户重做和失败修正分别标记原因",
        "不设固定调用次数或步骤上限",
        "重叠时段不直接相加",
        "供应商数据不可得时标为未知",
        "反馈文本自身也计入上下文",
    ):
        check(phrase in content, f"S07-C60 reference keeps principle: {phrase[:16]}")
    check("剩余步数" not in content and "优先将这些工作组织为一个可执行脚本" not in content
          and "避免例行执行 pwd、ls、find" not in content,
          "S07-C60 reference has no quota or old script-order/environment reminder text")
    check("必须使用 numpy" not in content and "必须使用" not in content.replace("不因为某个库可用就要求必须使用它", ""),
          "S07-C60 reference does not force a specific library")
    names = reference_files(ROOT)
    check("programming.md" in names,
          "S07-C60 programming.md is discoverable by the existing reference loader")
    for preserved in ("pocket_evidence.md", "structure_computing.md", "pocket_overview.md"):
        check(preserved in names and (ROOT / "dist/rules/references" / preserved).read_text(encoding="utf-8").strip(),
              f"S07-C60 professional evidence reference preserved: {preserved}")

    owned = [
        ROOT / "vsagent/core/agent/execution/execution_feedback.py",
        ref_path,
    ]
    old_strings = (
        "优先将这些工作组织为一个可执行脚本",
        "避免例行执行 pwd、ls、find",
        "需要新增计算时，优先编写和执行可复核的 Python 程序",
        "剩余步数",
    )
    for file in owned:
        text = file.read_text(encoding="utf-8")
        for old in old_strings:
            check(old not in text,
                  f"S07-C61 owned file has no replaced old instruction: {file.name} / {old[:12]}")


def main() -> None:
    check_contract()
    check_capabilities_and_rules()
    check_goal_scenarios()
    check_reuse_judgement()
    check_triggers()
    check_controller()
    check_cost_meter()
    check_rules_reference()
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print("  - " + label)


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
