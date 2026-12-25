"""RT5-S07: capability-aware programming rules, result reuse and cost feedback.

Contract version: ``rt5-parallel-contracts/1.0.0`` (C7 v1.0.0).

This module is the S07 producer for C7.  It does **not** own capability probing
(C1/C2), result storage/projection (C3), context lifecycle (C4), fact
consistency (C5), delegation scope (C6) or permissions.  It consumes those
interfaces as structured inputs, judges reuse from objective execution facts
(never from command-string similarity), renders short optional hints at real
choice points, and records an audit trail for every emitted reminder.

Nothing here blocks an explicit full review, independent verification, user
redo, active refresh or failure fix, and nothing here sets a hard tool-call or
step limit.  Offline tests prove the mechanism, not real model adoption or a
real cost decrease.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

CONTRACT_VERSION = "rt5-parallel-contracts/1.0.0"
CONTRACT_SECTION = "C7"
PROGRAMMING_REFERENCE_NAME = "programming.md"
PROGRAMMING_REFERENCE_TOPIC = (
    PROGRAMMING_REFERENCE_NAME,
    "通用编程规则、能力选择、结果复用与执行反馈",
)

# ---------------------------------------------------------------------------
# Product texts (RT5-S07 runtime prompt proposal)
# ---------------------------------------------------------------------------

PROGRAMMING_RULES_TEXT = """根据当前任务和已经验证的运行环境选择实现方法。

现有数据能够直接满足要求时优先复用。
已有成熟的软件能力能够可靠完成通用处理时，可以直接使用。
需要特殊处理时，可以在授权范围内自行编写程序。

选择方法时考虑正确性、适用范围、运行成本、
实现复杂度和结果可验证性。

不需要为了使用某个软件而增加额外工作。
也不需要为了体现自主编程能力而重复实现已有功能。

不要例行扫描安装目录或遍历软件环境。
确实缺少必要能力时，说明这一限制对任务的影响。"""

DYNAMIC_FEEDBACK_TEXT = """当前已经获得部分可复用结果。

继续操作前，判断下一项工作能够补足什么明确的信息缺口、
解决什么重要矛盾、验证哪项关键结果，
或者完成哪项尚未满足的用户要求。

已经获得的数据可以直接复用。
如果需要的是已有结果中的部分内容，
优先恢复必要片段，避免重复执行已有计算。

如果当前结果已经能够满足用户要求，
完成必要的一致性检查后直接交付。

执行成本仅作为方法选择的参考。
不要因为调用次数较多而放弃用户明确要求的必要工作。"""

HINT_TEMPLATE = "已有 {ref} 覆盖 {scope}，本次缺口为 {gap}。可按需复用。"

# Trigger reason codes frozen in C7.1 (extensible in future contract versions).
REASON_REPEATED_READ = "repeated_read"
REASON_UNCHANGED_RERUN = "unchanged_rerun"
REASON_DISPLAY_TRUNCATED_REREAD = "display_truncated_reread"
REASON_CONTEXT_GROWTH = "context_growth"
REASON_COST_GROWTH_NO_GAP_CHANGE = "cost_growth_no_gap_change"
REASON_DELIVERY_READY = "delivery_ready"
REASON_REPEATED_FAILURE_SAME_CONDITION = "repeated_failure_same_condition"
TRIGGER_REASONS = (
    REASON_REPEATED_READ,
    REASON_UNCHANGED_RERUN,
    REASON_DISPLAY_TRUNCATED_REREAD,
    REASON_CONTEXT_GROWTH,
    REASON_COST_GROWTH_NO_GAP_CHANGE,
    REASON_DELIVERY_READY,
    REASON_REPEATED_FAILURE_SAME_CONDITION,
)

# Non-reuse / explicit action reason codes frozen in C7.2.
REUSE_MODIFIED_CONDITION = "modified_condition"
REUSE_INDEPENDENT_REVIEW = "independent_review"
REUSE_ACTIVE_REFRESH = "active_refresh"
REUSE_USER_REDO = "user_redo"
REUSE_FAILURE_FIX = "failure_fix"
NON_REUSE_REASONS = (
    REUSE_MODIFIED_CONDITION,
    REUSE_INDEPENDENT_REVIEW,
    REUSE_ACTIVE_REFRESH,
    REUSE_USER_REDO,
    REUSE_FAILURE_FIX,
)
REASON_REUSABLE = "reusable"
REASON_NO_REUSABLE_RESULT = "no_reusable_result"
REASON_FAILED_RESULT = "failed_result"
REASON_UNPUBLISHED_RESULT = "unpublished_result"

CAPABILITY_STATUSES = ("verified", "unprobed", "probe_failed", "unavailable")
TIMING_CATEGORIES = ("execution", "queue", "approval")

# Objective modes derived from structured goal context (never from keywords).
MODE_DIRECT_EXPLAIN = "direct_explain"
MODE_LOCAL_GAP = "local_gap"
MODE_BATCH = "batch"
MODE_USER_RECOMPUTE = "user_recompute"
MODE_FULL_REVIEW = "full_review"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


# ---------------------------------------------------------------------------
# Capability view and general programming rules (C2 consumer)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CapabilityView:
    """Normalized view of the C2.2 capability object.

    Only ``verified`` entries are claimed usable.  ``unprobed``,
    ``probe_failed`` and ``unavailable`` stay separate; installation metadata
    is never promoted to functional verification.
    """

    interpreter_status: str = "unknown"
    interpreter_version: str = ""
    interpreter_reason: str = ""
    verified_packages: dict[str, str] = field(default_factory=dict)
    unprobed_packages: tuple[str, ...] = ()
    probe_failed_packages: dict[str, str] = field(default_factory=dict)
    unavailable_packages: dict[str, str] = field(default_factory=dict)
    isolation_backend: dict[str, Any] = field(default_factory=dict)
    resource_limits: dict[str, Any] = field(default_factory=dict)
    verified_at: str = ""

    def package_status(self, name: str) -> str:
        """Return one of verified/unprobed/probe_failed/unavailable/unknown."""
        key = str(name or "").strip()
        if not key:
            return "unknown"
        if key in self.verified_packages:
            return "verified"
        if key in self.unprobed_packages:
            return "unprobed"
        if key in self.probe_failed_packages:
            return "probe_failed"
        if key in self.unavailable_packages:
            return "unavailable"
        return "unknown"


def capability_view(capabilities: Mapping[str, Any] | None) -> CapabilityView:
    """Parse the canonical C2.2 capability object without probing anything."""
    if capabilities is None:
        return CapabilityView()
    if not isinstance(capabilities, Mapping):
        raise TypeError("capabilities must be a mapping or None")

    interpreter = capabilities.get("interpreter")
    if not isinstance(interpreter, Mapping):
        interpreter = {}
    status = str(interpreter.get("status") or "unknown")
    if status not in CAPABILITY_STATUSES:
        status = "unknown"

    verified_raw = capabilities.get("verified_packages")
    verified: dict[str, str] = {}
    if isinstance(verified_raw, Mapping):
        for name, version in verified_raw.items():
            key = str(name or "").strip()
            if key:
                verified[key] = str(version or "")

    unprobed_raw = capabilities.get("unprobed_packages")
    unprobed: list[str] = []
    if isinstance(unprobed_raw, Iterable) and not isinstance(unprobed_raw, (str, bytes, Mapping)):
        for item in unprobed_raw:
            name = str(item or "").strip()
            if name and name not in unprobed:
                unprobed.append(name)

    failed_raw = capabilities.get("probe_failed_packages")
    failed: dict[str, str] = {}
    if isinstance(failed_raw, Iterable) and not isinstance(failed_raw, (str, bytes, Mapping)):
        for item in failed_raw:
            if isinstance(item, Mapping):
                name = str(item.get("name") or "").strip()
                if name:
                    failed[name] = str(item.get("reason") or "")

    unavailable_raw = capabilities.get("unavailable_packages")
    unavailable: dict[str, str] = {}
    if isinstance(unavailable_raw, Mapping):
        for name, reason in unavailable_raw.items():
            key = str(name or "").strip()
            if key:
                unavailable[key] = str(reason or "")

    isolation = capabilities.get("isolation_backend")
    limits = capabilities.get("resource_limits")
    return CapabilityView(
        interpreter_status=status,
        interpreter_version=str(interpreter.get("version") or ""),
        interpreter_reason=str(interpreter.get("reason") or ""),
        verified_packages=verified,
        unprobed_packages=tuple(unprobed),
        probe_failed_packages=failed,
        unavailable_packages=unavailable,
        isolation_backend=dict(isolation) if isinstance(isolation, Mapping) else {},
        resource_limits=dict(limits) if isinstance(limits, Mapping) else {},
        verified_at=str(capabilities.get("verified_at") or ""),
    )


def _interpreter_line(view: CapabilityView) -> str:
    if view.interpreter_status == "verified":
        if view.interpreter_version:
            return f"解释器：已验证（Python {view.interpreter_version}）"
        return "解释器：已验证"
    labels = {
        "unprobed": "未探测",
        "probe_failed": "探测失败",
        "unavailable": "明确不可用",
        "unknown": "状态未知",
    }
    label = labels.get(view.interpreter_status, "状态未知")
    if view.interpreter_reason:
        return f"解释器：{label}（{view.interpreter_reason}）"
    return f"解释器：{label}"


def _package_lines(
    view: CapabilityView,
    names: Sequence[str] | None = None,
) -> list[str]:
    """Render capability categories separately; only requested names if given."""
    if names is not None:
        selected = []
        for name in names:
            key = str(name or "").strip()
            if key and key not in selected:
                selected.append(key)
        verified = [n for n in selected if view.package_status(n) == "verified"]
        unprobed = [n for n in selected if view.package_status(n) == "unprobed"]
        failed = [n for n in selected if view.package_status(n) == "probe_failed"]
        unavailable = [n for n in selected if view.package_status(n) == "unavailable"]
        unknown = [n for n in selected if view.package_status(n) == "unknown"]
    else:
        verified = list(view.verified_packages)
        unprobed = list(view.unprobed_packages)
        failed = list(view.probe_failed_packages)
        unavailable = list(view.unavailable_packages)
        unknown = []

    lines: list[str] = []
    if verified:
        parts = [
            f"{name} {view.verified_packages.get(name, '')}".strip()
            for name in verified
        ]
        lines.append("已验证库：" + "、".join(parts))
    if unprobed:
        lines.append("未探测库：" + "、".join(unprobed))
    if failed:
        parts = [
            f"{name}（{view.probe_failed_packages.get(name) or '原因未知'}）"
            for name in failed
        ]
        lines.append("探测失败库：" + "、".join(parts))
    if unavailable:
        parts = [
            f"{name}（{view.unavailable_packages.get(name) or '原因未知'}）"
            for name in unavailable
        ]
        lines.append("明确不可用库：" + "、".join(parts))
    if unknown:
        lines.append("未在能力清单中（状态未知）：" + "、".join(unknown))
    return lines


def capability_brief(
    capabilities: Mapping[str, Any] | None,
    *,
    relevant_packages: Iterable[str] | None = None,
    full: bool = False,
) -> str:
    """Compact capability view for the model; full list only on demand.

    ``relevant_packages`` filters to the structured package names needed by
    the current task.  With no filter and ``full=False``, a concise summary of
    all categories is returned.  Host paths are never rendered.
    """
    view = capability_view(capabilities)
    names = None if relevant_packages is None else list(relevant_packages)
    if full:
        names = None
    lines = [_interpreter_line(view)]
    lines.extend(_package_lines(view, names))
    if len(lines) == 1 and view.interpreter_status == "unknown" and not (
        view.verified_packages
        or view.unprobed_packages
        or view.probe_failed_packages
        or view.unavailable_packages
    ):
        return "运行能力未提供（状态未知）"
    return "\n".join(lines)


def full_capability_list(capabilities: Mapping[str, Any] | None) -> str:
    """Complete verified/unprobed/probe_failed/unavailable list on demand."""
    return capability_brief(capabilities, full=True)


def programming_available(
    role: str,
    capabilities: Mapping[str, Any] | None,
    *,
    bash_available: bool,
) -> bool:
    """Whether the general programming rule applies to this role right now.

    The gate is capability-based: Bash must be available and the controlled
    interpreter must be verified.  Role names are not used as keywords.
    """
    if not bash_available:
        return False
    view = capability_view(capabilities)
    return view.interpreter_status == "verified"


def programming_guidance(
    role: str,
    capabilities: Mapping[str, Any] | None,
    *,
    bash_available: bool,
    relevant_packages: Iterable[str] | None = None,
) -> str:
    """General programming rule text, only for capable roles.

    Returns an empty string when Bash is unavailable or the interpreter is not
    verified.  When ``relevant_packages`` is supplied, only those packages are
    shown, separated by verified/unprobed/probe_failed/unavailable status.
    """
    if not programming_available(role, capabilities, bash_available=bash_available):
        return ""
    text = PROGRAMMING_RULES_TEXT
    if relevant_packages is not None:
        brief = capability_brief(capabilities, relevant_packages=relevant_packages)
        if brief:
            text = f"{text}\n\n{brief}"
    return text


def specified_method_status(
    method: str,
    capabilities: Mapping[str, Any] | None,
) -> dict[str, str]:
    """Report availability of a user-specified method/library without guessing."""
    name = str(method or "").strip()
    view = capability_view(capabilities)
    status = view.package_status(name)
    if status == "verified":
        return {
            "method": name,
            "status": "verified",
            "version": view.verified_packages.get(name, ""),
            "reason": "",
        }
    if status == "unprobed":
        return {
            "method": name,
            "status": "unprobed",
            "version": "",
            "reason": "尚未探测",
        }
    if status == "probe_failed":
        return {
            "method": name,
            "status": "probe_failed",
            "version": "",
            "reason": view.probe_failed_packages.get(name, "") or "探测失败",
        }
    if status == "unavailable":
        return {
            "method": name,
            "status": "unavailable",
            "version": "",
            "reason": view.unavailable_packages.get(name, "") or "明确不可用",
        }
    return {
        "method": name,
        "status": "unknown",
        "version": "",
        "reason": "不在当前已验证能力清单中",
    }


def method_notice(
    method: str,
    capabilities: Mapping[str, Any] | None,
    *,
    task_impact: str = "",
) -> str:
    """Limitation and impact notice for an unavailable/unknown specified method.

    Verified methods return an empty string.  Unknown methods are reported as
    unknown rather than unavailable, and never trigger a scan or install.
    """
    info = specified_method_status(method, capabilities)
    name = info["method"] or "（未命名方法）"
    impact = str(task_impact or "").strip() or "依赖该方法的步骤无法确认可完成，其余独立工作可继续"
    status = info["status"]
    if status == "verified":
        return ""
    if status == "unavailable":
        return (
            f"用户指定的方法 {name} 当前明确不可用（{info['reason']}）。"
            f"对任务的影响：{impact}。不擅自替换方法；请说明限制或由用户决定。"
        )
    if status == "probe_failed":
        return (
            f"用户指定的方法 {name} 探测失败（{info['reason']}），不能确认可用。"
            f"对任务的影响：{impact}。不擅自替换方法或猜测可用。"
        )
    if status == "unprobed":
        return (
            f"用户指定的方法 {name} 尚未探测，不能确认可用。"
            f"对任务的影响：{impact}。不要例行扫描安装目录或自行安装；先说明限制。"
        )
    return (
        f"用户指定的方法 {name} 不在当前已验证能力清单中，无法据此判定可用或不可用。"
        f"对任务的影响：{impact}。不要例行扫描安装目录或自行安装；不要擅自替换。"
    )


# ---------------------------------------------------------------------------
# Structured goal scenarios (no keyword matching)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GoalContext:
    """Structured objective facts supplied by the caller, not user keywords."""

    evidence_sufficient: bool = False
    local_gap: str = ""
    batch: bool = False
    batch_size: int = 0
    user_requested_recompute: bool = False
    full_review: bool = False
    required_outputs_ready: bool = False
    scope: str = ""
    version: str = ""


@dataclass(frozen=True)
class GoalAssessment:
    mode: str
    allow_script: bool
    allow_reuse: bool
    required_gap: str
    explicit_full_processing: bool
    non_blocking: bool
    advice: str


def assess_objective(context: GoalContext) -> GoalAssessment:
    """Map structured goal facts to one of the five control scenarios."""
    gap = str(context.local_gap or "").strip()
    if context.user_requested_recompute:
        return GoalAssessment(
            mode=MODE_USER_RECOMPUTE,
            allow_script=True,
            allow_reuse=False,
            required_gap=gap,
            explicit_full_processing=True,
            non_blocking=True,
            advice="用户明确要求重新执行，不能复用旧结果冒充本次结果。",
        )
    if context.full_review:
        return GoalAssessment(
            mode=MODE_FULL_REVIEW,
            allow_script=True,
            allow_reuse=True,
            required_gap=gap,
            explicit_full_processing=True,
            non_blocking=True,
            advice="完整审查与全量覆盖不得被成本提示阻断；已有结果可引用但需覆盖约定范围。",
        )
    if context.batch or int(context.batch_size or 0) > 1:
        return GoalAssessment(
            mode=MODE_BATCH,
            allow_script=True,
            allow_reuse=True,
            required_gap=gap,
            explicit_full_processing=False,
            non_blocking=True,
            advice=(
                "批量任务允许自主脚本并复用已验证成熟库；按正确性、适用范围、"
                "运行成本、实现复杂度和结果可验证性选择方法。"
            ),
        )
    if gap:
        return GoalAssessment(
            mode=MODE_LOCAL_GAP,
            allow_script=True,
            allow_reuse=True,
            required_gap=gap,
            explicit_full_processing=False,
            non_blocking=True,
            advice="只补足局部缺口，复用已有结果。",
        )
    return GoalAssessment(
        mode=MODE_DIRECT_EXPLAIN,
        allow_script=False,
        allow_reuse=True,
        required_gap="",
        explicit_full_processing=False,
        non_blocking=True,
        advice="已有证据足够，直接解释；不要求调用工具或生成脚本。",
    )


# ---------------------------------------------------------------------------
# Result reuse judgement (C3 result references + objective execution facts)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReusableResult:
    result_id: str
    version: str
    scope: str

    def as_dict(self) -> dict[str, str]:
        return {
            "result_id": str(self.result_id),
            "version": str(self.version),
            "scope": str(self.scope),
        }


def params_digest(params: Mapping[str, Any] | None) -> str:
    """Deterministic digest of structured parameters (not a command string)."""
    if params is None:
        payload: Any = {}
    elif isinstance(params, Mapping):
        payload = dict(params)
    else:
        raise TypeError("params must be a mapping or None")
    canonical = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OperationRecord:
    """Objective execution facts for one tool call / program run.

    ``command`` is kept only as caller-side evidence and is never compared by
    :func:`judge_reuse` or any detector.
    """

    call_id: str
    tool: str
    input_version: str
    params: Mapping[str, Any] = field(default_factory=dict)
    scope: str = ""
    status: str = "success"
    result_id: str = ""
    result_version: str = ""
    published_ref: str = ""
    command: str = ""
    error_kind: str = ""
    display_clipped: bool = False
    output_total_chars: int | None = None
    output_visible_chars: int | None = None


def _operation_key(record: OperationRecord) -> tuple[str, str, str, str]:
    return (
        str(record.tool),
        str(record.input_version),
        params_digest(record.params),
        str(record.scope),
    )


@dataclass(frozen=True)
class ReuseDecision:
    reusable: bool
    reason: str
    matched: OperationRecord | None = None
    reusable_result: ReusableResult | None = None
    changed_fields: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)


def _compare_fields(current: OperationRecord, previous: OperationRecord) -> tuple[str, ...]:
    changed: list[str] = []
    if current.input_version != previous.input_version:
        changed.append("input_version")
    if params_digest(current.params) != params_digest(previous.params):
        changed.append("params")
    if current.scope != previous.scope:
        changed.append("scope")
    if current.status != previous.status:
        changed.append("status")
    return tuple(changed)


def judge_reuse(
    current: OperationRecord,
    history: Sequence[OperationRecord],
    *,
    requested_reason: str = "",
    requested_version: str = "",
) -> ReuseDecision:
    """Decide whether an existing result can be reused for ``current``.

    Equivalence uses tool, input version, structured parameters, target scope,
    execution status and published result reference.  Command strings are
    never compared.  Explicit action reasons (user redo, independent review,
    active refresh, failure fix, modified condition) are preserved as the
    non-reuse reason instead of being misclassified as duplicate work.
    """
    records = [item for item in history if isinstance(item, OperationRecord)]
    reason = str(requested_reason or "").strip()
    same_tool = [item for item in records if item.tool == current.tool]
    current_key = _operation_key(current)
    exact_success = [
        item for item in same_tool
        if _operation_key(item) == current_key and item.status == "success"
    ]

    if reason in NON_REUSE_REASONS:
        matched = exact_success[-1] if exact_success else (same_tool[-1] if same_tool else None)
        changed = _compare_fields(current, matched) if matched is not None else ()
        return ReuseDecision(
            reusable=False,
            reason=reason,
            matched=matched,
            reusable_result=None,
            changed_fields=changed,
            evidence={
                "requested_reason": reason,
                "same_scope_success_matches": len(exact_success),
                "call_ids": [current.call_id, matched.call_id] if matched else [current.call_id],
                "input_version": current.input_version,
                "params_digest": params_digest(current.params),
                "scope": current.scope,
                "command_compared": False,
            },
        )

    if exact_success:
        matched = exact_success[-1]
        if requested_version and matched.result_version != requested_version:
            return ReuseDecision(
                reusable=False,
                reason=REUSE_MODIFIED_CONDITION,
                matched=matched,
                changed_fields=("result_version",),
                evidence={
                    "requested_version": requested_version,
                    "matched_version": matched.result_version,
                    "call_ids": [current.call_id, matched.call_id],
                    "input_version": current.input_version,
                    "params_digest": params_digest(current.params),
                    "scope": current.scope,
                    "command_compared": False,
                },
            )
        if not matched.result_id or not matched.result_version:
            return ReuseDecision(
                reusable=False,
                reason=REASON_UNPUBLISHED_RESULT,
                matched=matched,
                changed_fields=(),
                evidence={
                    "call_ids": [current.call_id, matched.call_id],
                    "input_version": current.input_version,
                    "params_digest": params_digest(current.params),
                    "scope": current.scope,
                    "command_compared": False,
                },
            )
        result = ReusableResult(
            result_id=matched.result_id,
            version=matched.result_version,
            scope=matched.scope or current.scope,
        )
        return ReuseDecision(
            reusable=True,
            reason=REASON_REUSABLE,
            matched=matched,
            reusable_result=result,
            changed_fields=(),
            evidence={
                "call_ids": [current.call_id, matched.call_id],
                "input_version": current.input_version,
                "params_digest": params_digest(current.params),
                "scope": current.scope,
                "result_id": result.result_id,
                "result_version": result.version,
                "command_compared": False,
            },
        )

    # No exact success: explain why an older result cannot be reused.
    same_scope = [item for item in same_tool if item.scope == current.scope]
    candidates = same_scope or same_tool
    if not candidates:
        return ReuseDecision(
            reusable=False,
            reason=REASON_NO_REUSABLE_RESULT,
            evidence={
                "call_ids": [current.call_id],
                "input_version": current.input_version,
                "params_digest": params_digest(current.params),
                "scope": current.scope,
                "command_compared": False,
            },
        )
    matched = candidates[-1]
    changed = list(_compare_fields(current, matched))
    if requested_version and matched.result_version != requested_version:
        changed.append("result_version")
    changed_tuple = tuple(dict.fromkeys(changed))
    evidence = {
        "call_ids": [current.call_id, matched.call_id],
        "input_version": current.input_version,
        "previous_input_version": matched.input_version,
        "params_digest": params_digest(current.params),
        "previous_params_digest": params_digest(matched.params),
        "scope": current.scope,
        "changed_fields": list(changed_tuple),
        "command_compared": False,
    }
    if matched.status == "error":
        return ReuseDecision(
            reusable=False,
            reason=REASON_FAILED_RESULT,
            matched=matched,
            changed_fields=changed_tuple,
            evidence=evidence,
        )
    if changed_tuple:
        return ReuseDecision(
            reusable=False,
            reason=REUSE_MODIFIED_CONDITION,
            matched=matched,
            changed_fields=changed_tuple,
            evidence=evidence,
        )
    if not matched.result_id or not matched.result_version:
        return ReuseDecision(
            reusable=False,
            reason=REASON_UNPUBLISHED_RESULT,
            matched=matched,
            changed_fields=(),
            evidence=evidence,
        )
    return ReuseDecision(
        reusable=False,
        reason=REASON_NO_REUSABLE_RESULT,
        matched=matched,
        changed_fields=(),
        evidence=evidence,
    )


def _expiry_passed(expiry: Any, now: float | None = None) -> bool:
    """Return True when a non-empty C3 expiry is in the past or unparseable."""
    text = str(expiry or "").strip()
    if not text:
        return False
    from datetime import datetime, timezone

    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    current = time.time() if now is None else float(now)
    return stamp.timestamp() <= current


def reusable_from_result_ref(
    ref: Mapping[str, Any] | None,
    *,
    scope: str = "",
) -> ReusableResult | None:
    """Build a C7 reusable reference from a C3 ``ToolResultRef`` mapping.

    Only successful, complete, stored, currently recoverable and unexpired
    references are returned; expired/revoked/incomplete references are not
    advertised as reusable.
    """
    if not isinstance(ref, Mapping):
        return None
    result_id = str(ref.get("result_id") or "").strip()
    version = str(ref.get("version") or "").strip()
    if not result_id or not version:
        return None
    if str(ref.get("status") or "") != "success":
        return None
    if ref.get("source_complete") is False or ref.get("stored") is False:
        return None
    if ref.get("recoverable") is False:
        return None
    if _expiry_passed(ref.get("expiry")):
        return None
    return ReusableResult(result_id=result_id, version=version, scope=str(scope or ""))


def result_ref_clipped(ref: Mapping[str, Any] | None) -> bool:
    """Whether a C3 result reference has content omitted from display."""
    if not isinstance(ref, Mapping):
        return False
    total = ref.get("total_chars")
    visible = ref.get("visible_chars")
    if _is_int(total) and _is_int(visible) and visible < total:
        return True
    omitted = ref.get("omitted_ranges")
    return isinstance(omitted, Sequence) and not isinstance(omitted, (str, bytes)) and bool(omitted)


# ---------------------------------------------------------------------------
# Trigger detection and feedback rendering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeedbackPolicy:
    """Thresholds for optional hints only; never a hard call/step limit."""

    min_repeated_reads: int = 2
    min_unchanged_reruns: int = 2
    min_repeated_failures: int = 2
    min_context_growth_tokens: int = 2000
    min_cost_growth_tokens: int = 1000
    min_operations_for_cost_growth: int = 4
    max_message_chars: int = 280


@dataclass(frozen=True)
class TriggerFinding:
    reason: str
    scope: str
    version: str
    gap: str
    repeated_read_count: int
    evidence: dict[str, Any] = field(default_factory=dict)


def _trailing_acquired_count(operations: Sequence[OperationRecord]) -> int:
    seen_keys: set[tuple[str, str, str, str]] = set()
    seen_results: set[str] = set()
    flags: list[bool] = []
    for op in operations:
        key = _operation_key(op)
        acquired = key in seen_keys or (bool(op.result_id) and op.result_id in seen_results)
        flags.append(acquired)
        seen_keys.add(key)
        if op.result_id:
            seen_results.add(op.result_id)
    count = 0
    for flag in reversed(flags):
        if flag:
            count += 1
        else:
            break
    return count


def _numeric_series(values: Sequence[Any] | None) -> list[int]:
    if not values:
        return []
    out: list[int] = []
    for value in values:
        if _is_int(value) and value >= 0:
            out.append(int(value))
    return out


def detect_trigger(
    operations: Sequence[OperationRecord],
    *,
    gap: str,
    scope: str = "",
    version: str = "",
    required_outputs_ready: bool = False,
    context_estimates: Sequence[int | None] | None = None,
    cost_estimates: Sequence[int | None] | None = None,
    growth_source: str = "",
    policy: FeedbackPolicy | None = None,
) -> TriggerFinding | None:
    """Detect an objective, optional feedback trigger from operation facts.

    Returns ``None`` when there is no reliable scope, no gap (except delivery
    readiness), or when consecutive operations are still producing new
    evidence.  No fixed step/call limit is consulted.
    """
    rules = policy or FeedbackPolicy()
    ops = list(operations)
    effective_scope = str(scope or "").strip()
    if not effective_scope and ops:
        effective_scope = str(ops[-1].scope or "").strip()
    if not effective_scope:
        return None

    effective_gap = str(gap or "").strip()
    repeated_read_count = _trailing_acquired_count(ops)

    if required_outputs_ready and not effective_gap:
        return TriggerFinding(
            reason=REASON_DELIVERY_READY,
            scope=effective_scope,
            version=str(version or (ops[-1].input_version if ops else "")),
            gap="",
            repeated_read_count=repeated_read_count,
            evidence={
                "required_outputs_ready": True,
                "operations": len(ops),
                "call_ids": [op.call_id for op in ops[-3:]],
            },
        )
    if not effective_gap or not ops:
        return None

    # 1. A clipped result was requested again (or output keeps exceeding the
    # visible range): point to recovery/format adjustment, not rerun.
    last = ops[-1]
    clipped_ops: list[OperationRecord] = []
    for item in ops:
        clipped = bool(item.display_clipped)
        if not clipped and (
            _is_int(item.output_total_chars)
            and _is_int(item.output_visible_chars)
        ):
            clipped = int(item.output_visible_chars) < int(item.output_total_chars)
        if clipped:
            clipped_ops.append(item)
    last_clipped = last in clipped_ops
    if last_clipped and len(clipped_ops) >= 2:
        return TriggerFinding(
            reason=REASON_DISPLAY_TRUNCATED_REREAD,
            scope=effective_scope,
            version=str(version or last.input_version),
            gap=effective_gap,
            repeated_read_count=repeated_read_count,
            evidence={
                "call_ids": [op.call_id for op in clipped_ops],
                "sustained_clipped_outputs": len(clipped_ops),
                "total_chars": last.output_total_chars,
                "visible_chars": last.output_visible_chars,
                "display_clipped": True,
            },
        )
    for earlier in ops[:-1]:
        same_result = bool(last.result_id) and last.result_id == earlier.result_id
        same_operation = _operation_key(last) == _operation_key(earlier)
        clipped = bool(earlier.display_clipped)
        if not clipped and (
            _is_int(earlier.output_total_chars)
            and _is_int(earlier.output_visible_chars)
        ):
            clipped = int(earlier.output_visible_chars) < int(earlier.output_total_chars)
        if (same_result or same_operation) and clipped:
            return TriggerFinding(
                reason=REASON_DISPLAY_TRUNCATED_REREAD,
                scope=effective_scope,
                version=str(version or last.input_version),
                gap=effective_gap,
                repeated_read_count=max(1, repeated_read_count),
                evidence={
                    "call_ids": [earlier.call_id, last.call_id],
                    "result_id": earlier.result_id or last.result_id,
                    "result_version": earlier.result_version or last.result_version,
                    "total_chars": earlier.output_total_chars,
                    "visible_chars": earlier.output_visible_chars,
                    "display_clipped": True,
                },
            )

    # 2. Same program / call signature rerun without changed conditions.
    last_key = _operation_key(last)
    same_success = [
        op for op in ops
        if _operation_key(op) == last_key and op.status == "success"
    ]
    if (
        last.tool not in {"read", "grep"}
        and last.status == "success"
        and len(same_success) >= max(2, rules.min_unchanged_reruns)
    ):
        return TriggerFinding(
            reason=REASON_UNCHANGED_RERUN,
            scope=effective_scope,
            version=str(version or last.input_version),
            gap=effective_gap,
            repeated_read_count=max(1, repeated_read_count),
            evidence={
                "call_ids": [op.call_id for op in same_success],
                "result_ids": [op.result_id for op in same_success if op.result_id],
                "input_version": last.input_version,
                "params_digest": params_digest(last.params),
                "scope": last.scope,
            },
        )

    # 3. Repeated failure with unchanged conditions.
    same_failure = [
        op for op in ops
        if _operation_key(op) == last_key and op.status == "error"
    ]
    if last.status == "error" and len(same_failure) >= max(2, rules.min_repeated_failures):
        return TriggerFinding(
            reason=REASON_REPEATED_FAILURE_SAME_CONDITION,
            scope=effective_scope,
            version=str(version or last.input_version),
            gap=effective_gap,
            repeated_read_count=max(1, repeated_read_count),
            evidence={
                "call_ids": [op.call_id for op in same_failure],
                "error_kinds": [op.error_kind for op in same_failure if op.error_kind],
                "input_version": last.input_version,
                "params_digest": params_digest(last.params),
            },
        )

    # 4. Context grew substantially while the gap stayed the same.
    context_series = _numeric_series(context_estimates)
    if len(context_series) >= 2:
        growth = context_series[-1] - context_series[0]
        if growth >= max(1, rules.min_context_growth_tokens):
            return TriggerFinding(
                reason=REASON_CONTEXT_GROWTH,
                scope=effective_scope,
                version=str(version or last.input_version),
                gap=effective_gap,
                repeated_read_count=repeated_read_count,
                evidence={
                    "baseline_context": context_series[0],
                    "current_context": context_series[-1],
                    "growth_tokens": growth,
                    "growth_source": str(growth_source or "未知"),
                    "call_ids": [op.call_id for op in ops[-3:]],
                },
            )

    # 5. Cost grew clearly while operations still cover acquired scope.
    cost_series = _numeric_series(cost_estimates)
    cost_source = "cost_estimates"
    if not cost_series:
        cost_series = context_series
        cost_source = "context_estimate"
    if (
        len(cost_series) >= 2
        and repeated_read_count >= max(1, rules.min_operations_for_cost_growth)
    ):
        growth = cost_series[-1] - cost_series[0]
        if growth >= max(1, rules.min_cost_growth_tokens):
            return TriggerFinding(
                reason=REASON_COST_GROWTH_NO_GAP_CHANGE,
                scope=effective_scope,
                version=str(version or last.input_version),
                gap=effective_gap,
                repeated_read_count=repeated_read_count,
                evidence={
                    "cost_source": cost_source,
                    "cost_baseline": cost_series[0],
                    "cost_current": cost_series[-1],
                    "cost_growth": growth,
                    "operations": len(ops),
                    "call_ids": [op.call_id for op in ops[-3:]],
                },
            )

    # 6. Consecutive operations only cover already acquired scope/results.
    if repeated_read_count >= max(1, rules.min_repeated_reads):
        trailing = ops[-repeated_read_count:]
        return TriggerFinding(
            reason=REASON_REPEATED_READ,
            scope=effective_scope,
            version=str(version or last.input_version),
            gap=effective_gap,
            repeated_read_count=repeated_read_count,
            evidence={
                "call_ids": [op.call_id for op in trailing],
                "tools": [op.tool for op in trailing],
                "input_version": last.input_version,
                "result_ids": [op.result_id for op in trailing if op.result_id],
            },
        )
    return None


def _bounded_message(lines: Sequence[str], max_chars: int) -> str:
    text = "\n".join(line for line in lines if line).strip()
    limit = max(40, int(max_chars or 280))
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def render_feedback_message(
    event: Mapping[str, Any],
    *,
    growth_source: str = "",
    trigger_evidence: Mapping[str, Any] | None = None,
    max_chars: int = 280,
) -> str:
    """Render a short optional hint from a C7 feedback event.

    No reliable scope -> empty string.  No quota / "remaining steps" wording is
    ever produced; the hint states objective facts and an optional suggestion.
    """
    scope = str(event.get("scope") or "").strip()
    if not scope:
        return ""
    gap = str(event.get("gap") or "").strip()
    reason = str(event.get("reason") or "")
    refs = event.get("reusable_results") or []
    lines: list[str] = []
    chosen: Mapping[str, Any] | None = None
    if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes)):
        for item in refs:
            if isinstance(item, Mapping) and str(item.get("scope") or "").strip() == scope:
                chosen = item
                break
        if chosen is None and refs and isinstance(refs[0], Mapping):
            chosen = refs[0]
    if chosen is not None:
        result_id = str(chosen.get("result_id") or "").strip()
        version = str(chosen.get("version") or "").strip()
        ref = f"{result_id}（{version}）" if version else result_id
        if ref:
            if gap:
                lines.append(HINT_TEMPLATE.format(ref=ref, scope=scope, gap=gap))
            else:
                lines.append(f"已有 {ref} 覆盖 {scope}。可按需复用。")
    if not lines and gap:
        lines.append(f"当前范围 {scope} 的缺口为 {gap}。")
    elif not lines and reason != REASON_DELIVERY_READY:
        lines.append(f"当前范围 {scope} 已有可复用结果。")

    if reason == REASON_REPEATED_READ:
        count = int(event.get("repeated_read_count") or 0)
        lines.append(f"最近 {count} 次操作均为已有结果的再次读取。")
    elif reason == REASON_UNCHANGED_RERUN:
        lines.append("相同输入与参数的执行结果已经存在，可直接复用。")
    elif reason == REASON_DISPLAY_TRUNCATED_REREAD:
        sustained = isinstance(trigger_evidence, Mapping) and bool(
            trigger_evidence.get("sustained_clipped_outputs")
        )
        if sustained:
            lines.append("连续输出超过可见范围，可按需调整输出形式或恢复必要片段。")
        else:
            lines.append("该结果因展示裁剪未完整显示，可按需恢复必要片段，无需重复执行。")
    elif reason == REASON_CONTEXT_GROWTH:
        source = str(growth_source or "").strip() or "未知"
        estimate = event.get("context_estimate")
        if _is_int(estimate):
            lines.append(f"当前上下文约 {estimate} Token，主要增长来源：{source}。")
        else:
            lines.append(f"上下文增长的主要来源：{source}。")
    elif reason == REASON_COST_GROWTH_NO_GAP_CHANGE:
        calls = int(event.get("tool_calls") or 0)
        estimate = event.get("context_estimate")
        if _is_int(estimate):
            lines.append(f"本轮已产生 {calls} 次工具调用，当前上下文约 {estimate} Token；信息缺口未变化。")
        else:
            lines.append(f"本轮已产生 {calls} 次工具调用；信息缺口未变化。")
    elif reason == REASON_DELIVERY_READY:
        lines.append("当前结果已覆盖所需范围，完成必要核对后可直接交付。")
    elif reason == REASON_REPEATED_FAILURE_SAME_CONDITION:
        lines.append("条件未变化时重复失败不会增加信息，请先判断阻塞原因。")
    else:
        lines.append("可按需判断下一步工作的收益。")
    return _bounded_message(lines, max_chars)

def make_dedupe_key(
    task_id: str,
    attempt: int,
    reason: str,
    version: str = "",
    scope: str = "",
) -> str:
    """Deterministic key containing task, attempt, reason, version and scope."""
    return "|".join(
        (
            str(task_id or "").strip(),
            str(int(attempt)),
            str(reason or "").strip(),
            str(version or "").strip(),
            str(scope or "").strip(),
        )
    )


# ---------------------------------------------------------------------------
# Feedback event contract (C7.1), audit trail and controller
# ---------------------------------------------------------------------------

FEEDBACK_EVENT_FIELDS = (
    "task_id",
    "attempt",
    "step_no",
    "tool_calls",
    "context_estimate",
    "reusable_results",
    "repeated_read_count",
    "reason",
    "scope",
    "gap",
    "dedupe_key",
    "message_len",
)


def validate_feedback_event(event: Mapping[str, Any] | None) -> list[str]:
    """Return contract violations for a C7.1 feedback event (empty = valid)."""
    errors: list[str] = []
    if not isinstance(event, Mapping):
        return ["event must be a mapping"]
    missing = [key for key in FEEDBACK_EVENT_FIELDS if key not in event]
    extra = [key for key in event if key not in FEEDBACK_EVENT_FIELDS]
    if missing:
        errors.append("missing fields: " + ",".join(missing))
    if extra:
        errors.append("unexpected fields: " + ",".join(sorted(map(str, extra))))
    if not isinstance(event.get("task_id"), str) or not str(event.get("task_id") or "").strip():
        errors.append("task_id must be a non-empty string")
    for name in ("attempt", "step_no"):
        value = event.get(name)
        if not _is_int(value) or int(value) < 1:
            errors.append(f"{name} must be an integer >= 1")
    for name in ("tool_calls", "repeated_read_count", "message_len"):
        value = event.get(name)
        if not _is_int(value) or int(value) < 0:
            errors.append(f"{name} must be a non-negative integer")
    estimate = event.get("context_estimate")
    if estimate is not None and (not _is_int(estimate) or int(estimate) < 0):
        errors.append("context_estimate must be a non-negative integer or None")
    refs = event.get("reusable_results")
    if not isinstance(refs, list):
        errors.append("reusable_results must be a list")
    else:
        for index, ref in enumerate(refs):
            if not isinstance(ref, Mapping):
                errors.append(f"reusable_results[{index}] must be a mapping")
                continue
            for key in ("result_id", "version", "scope"):
                if not isinstance(ref.get(key), str):
                    errors.append(f"reusable_results[{index}].{key} must be a string")
    for name in ("reason", "scope", "gap", "dedupe_key"):
        if not isinstance(event.get(name), str):
            errors.append(f"{name} must be a string")
    if not str(event.get("reason") or "").strip():
        errors.append("reason must be non-empty")
    if not str(event.get("dedupe_key") or "").strip():
        errors.append("dedupe_key must be non-empty")
    return errors


@dataclass(frozen=True)
class FeedbackContext:
    task_id: str
    attempt: int
    step_no: int
    tool_calls: int
    reason: str
    scope: str = ""
    version: str = ""
    gap: str = ""
    context_estimate: int | None = None
    reusable_results: tuple[ReusableResult, ...] = ()
    repeated_read_count: int = 0
    trigger_evidence: Mapping[str, Any] = field(default_factory=dict)
    action_reason: str = ""
    explicit_full_processing: bool = False


@dataclass(frozen=True)
class FeedbackDecision:
    event: dict[str, Any]
    message: str
    message_len: int
    trigger_evidence: dict[str, Any]
    dedupe_key: str
    blocking: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "event": copy.deepcopy(self.event),
            "message": self.message,
            "message_len": self.message_len,
            "trigger_evidence": copy.deepcopy(self.trigger_evidence),
            "dedupe_key": self.dedupe_key,
            "blocking": self.blocking,
        }


@dataclass
class FeedbackAuditRecord:
    event: dict[str, Any]
    message: str
    trigger_evidence: dict[str, Any]
    subsequent_choice: str = "unknown"
    active: bool = True
    cleared_reason: str = ""
    emitted_at: float = 0.0
    choice_note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "event": copy.deepcopy(self.event),
            "message": self.message,
            "message_len": int(self.event.get("message_len") or 0),
            "trigger_evidence": copy.deepcopy(self.trigger_evidence),
            "subsequent_choice": self.subsequent_choice,
            "active": self.active,
            "cleared_reason": self.cleared_reason,
            "emitted_at": self.emitted_at,
            "choice_note": self.choice_note,
        }


class FeedbackLog:
    """Minimal C7 ``CostFeedbackSink`` implementation (in-memory, no bodies)."""

    def __init__(self) -> None:
        self._events: list[dict[str, Any]] = []

    def record(self, event: Mapping[str, Any]) -> None:
        self._events.append(copy.deepcopy(dict(event)))

    def events(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._events)


class FeedbackController:
    """Dedupes, clears stale reminders, audits and emits C7 feedback events."""

    def __init__(
        self,
        policy: FeedbackPolicy | None = None,
        sink: Any | None = None,
    ) -> None:
        self.policy = policy or FeedbackPolicy()
        self.sink = sink
        self._seen: dict[tuple[str, int], set[str]] = {}
        self._active: dict[tuple[str, int], dict[str, FeedbackAuditRecord]] = {}
        self._audit: list[FeedbackAuditRecord] = []
        self._by_key: dict[str, FeedbackAuditRecord] = {}
        self._injected_tokens: dict[tuple[str, int], int] = {}
        self._evidence_state: dict[tuple[str, int, str], dict[str, Any]] = {}
        self._operations: dict[tuple[str, int], list[OperationRecord]] = {}
        self._last_step: dict[tuple[str, int], int] = {}

    # -- state helpers ------------------------------------------------------

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        if not text:
            return 0
        # Lazy import avoids a cycle if the shared prompt module imports this
        # module while wiring; it reuses the project's single estimator.
        from vsagent.core.agent.roles.prompt import estimate_tokens

        return int(estimate_tokens(text))

    def context_estimate(
        self,
        task_id: str,
        attempt: int,
        base_estimate: int | None,
    ) -> int | None:
        """Add already-injected feedback tokens to the caller's base estimate.

        ``base_estimate`` is the local context estimate excluding hints emitted
        by this controller; ``None`` means unknown and stays ``None``.
        """
        if base_estimate is None:
            return None
        if not _is_int(base_estimate) or base_estimate < 0:
            raise ValueError("base_estimate must be a non-negative integer or None")
        return int(base_estimate) + int(self._injected_tokens.get((str(task_id), int(attempt)), 0))

    def note_operation(self, task_id: str, attempt: int, operation: OperationRecord) -> None:
        if not isinstance(operation, OperationRecord):
            raise TypeError("operation must be an OperationRecord")
        self._operations.setdefault((str(task_id), int(attempt)), []).append(operation)

    def operations(self, task_id: str, attempt: int) -> tuple[OperationRecord, ...]:
        return tuple(self._operations.get((str(task_id), int(attempt)), ()))


    def note_evidence(
        self,
        task_id: str,
        attempt: int,
        *,
        scope: str,
        version: str = "",
        result_id: str = "",
        gap: str | None = None,
        status: str = "success",
    ) -> list[str]:
        """Record new evidence and clear active reminders it makes stale.

        Returns the dedupe keys of cleared reminders.  A new result id, a new
        version, or a changed gap invalidates earlier reminders for the scope.
        """
        key_state = (str(task_id), int(attempt), str(scope or "").strip())
        previous = self._evidence_state.get(key_state)
        result_ids = list(previous.get("result_ids", [])) if previous else []
        new_result = bool(result_id) and result_id not in result_ids
        if result_id and result_id not in result_ids:
            result_ids.append(result_id)
        new_state = {
            "version": str(version if version else (previous or {}).get("version", "")),
            "gap": str(gap if gap is not None else (previous or {}).get("gap", "")),
            "result_ids": result_ids,
            "status": str(status or ""),
        }
        changed = previous is None or new_result or any(
            previous.get(field) != new_state.get(field)
            for field in ("version", "gap", "status")
        )
        self._evidence_state[key_state] = new_state
        if not changed:
            return []
        task_key = (str(task_id), int(attempt))
        active = self._active.get(task_key, {})
        cleared: list[str] = []
        scope_text = str(scope or "").strip()
        for dedupe_key, record in list(active.items()):
            reminder_scope = str(record.event.get("scope") or "").strip()
            if scope_text and reminder_scope and reminder_scope != scope_text:
                continue
            record.active = False
            record.cleared_reason = "new_evidence"
            cleared.append(dedupe_key)
            active.pop(dedupe_key, None)
        return cleared

    def note_choice(
        self,
        dedupe_key: str,
        choice: str,
        *,
        note: str = "",
    ) -> bool:
        """Record the subsequent choice reported by the caller (no inference)."""
        record = self._by_key.get(str(dedupe_key or ""))
        if record is None:
            return False
        record.subsequent_choice = str(choice or "").strip() or "unknown"
        if note:
            record.choice_note = str(note)
        return True

    def active_reminders(
        self,
        task_id: str | None = None,
        attempt: int | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for record in self._audit:
            if not record.active:
                continue
            if task_id is not None and record.event.get("task_id") != str(task_id):
                continue
            if attempt is not None and record.event.get("attempt") != int(attempt):
                continue
            out.append(record.as_dict())
        return out

    def audit_records(
        self,
        task_id: str | None = None,
        attempt: int | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for record in self._audit:
            if task_id is not None and record.event.get("task_id") != str(task_id):
                continue
            if attempt is not None and record.event.get("attempt") != int(attempt):
                continue
            out.append(record.as_dict())
        return out

    def events(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(record.event) for record in self._audit]

    def reset_attempt(self, task_id: str, attempt: int) -> int:
        """Clear dedupe/active/injected state for an explicit retry attempt."""
        task_key = (str(task_id), int(attempt))
        cleared = len(self._active.get(task_key, {}))
        self._seen.pop(task_key, None)
        self._active.pop(task_key, None)
        self._injected_tokens.pop(task_key, None)
        self._operations.pop(task_key, None)
        self._last_step.pop(task_key, None)
        for key in [k for k in self._evidence_state if k[:2] == task_key]:
            self._evidence_state.pop(key, None)
        return cleared


    # -- emission -----------------------------------------------------------

    def evaluate(self, context: FeedbackContext) -> FeedbackDecision | None:
        """Emit one optional C7 feedback event, or ``None`` when not useful."""
        if not isinstance(context, FeedbackContext):
            raise TypeError("context must be a FeedbackContext")
        task_id = str(context.task_id or "").strip()
        if not task_id:
            raise ValueError("task_id must be non-empty")
        if not _is_int(context.attempt) or context.attempt < 1:
            raise ValueError("attempt must be an integer >= 1")
        if not _is_int(context.step_no) or context.step_no < 1:
            raise ValueError("step_no must be an integer >= 1")
        if not _is_int(context.tool_calls) or context.tool_calls < 0:
            raise ValueError("tool_calls must be a non-negative integer")
        if not _is_int(context.repeated_read_count) or context.repeated_read_count < 0:
            raise ValueError("repeated_read_count must be a non-negative integer")
        task_key = (task_id, int(context.attempt))
        previous_step = self._last_step.get(task_key)
        if previous_step is not None and int(context.step_no) < previous_step:
            raise ValueError("step_no must be monotonic within an attempt")
        self._last_step[task_key] = max(previous_step or 0, int(context.step_no))
        reason = str(context.reason or "").strip()
        if not reason:
            raise ValueError("reason must be non-empty")
        scope = str(context.scope or "").strip()
        if not scope:
            return None
        if context.explicit_full_processing or str(context.action_reason or "").strip() in NON_REUSE_REASONS:
            return None
        gap = str(context.gap or "").strip()
        if reason != REASON_DELIVERY_READY and not gap:
            return None

        attempt = int(context.attempt)
        version = str(context.version or "").strip()
        evidence_key = (task_id, attempt, scope)
        evidence = self._evidence_state.get(evidence_key)
        if evidence and version and str(evidence.get("version") or "") not in ("", version):
            # A reminder for an older version is stale after new evidence.
            return None

        dedupe_key = make_dedupe_key(task_id, attempt, reason, version, scope)
        seen = self._seen.setdefault(task_key, set())
        if dedupe_key in seen:
            return None

        refs: list[dict[str, str]] = []
        seen_refs: set[tuple[str, str, str]] = set()
        for item in context.reusable_results:
            if isinstance(item, ReusableResult):
                result_id = str(item.result_id or "").strip()
                ref_version = str(item.version or "").strip()
                ref_scope = str(item.scope or "").strip()
            elif isinstance(item, Mapping):
                result_id = str(item.get("result_id") or "").strip()
                ref_version = str(item.get("version") or "").strip()
                ref_scope = str(item.get("scope") or "").strip()
            else:
                continue
            if not result_id or not ref_version or not ref_scope:
                continue
            ref_key = (result_id, ref_version, ref_scope)
            if ref_key in seen_refs:
                continue
            seen_refs.add(ref_key)
            refs.append({"result_id": result_id, "version": ref_version, "scope": ref_scope})

        estimate = self.context_estimate(task_id, attempt, context.context_estimate)
        event: dict[str, Any] = {
            "task_id": task_id,
            "attempt": attempt,
            "step_no": int(context.step_no),
            "tool_calls": int(context.tool_calls),
            "context_estimate": estimate,
            "reusable_results": refs,
            "repeated_read_count": int(context.repeated_read_count),
            "reason": reason,
            "scope": scope,
            "gap": gap,
            "dedupe_key": dedupe_key,
            "message_len": 0,
        }
        evidence_dict = copy.deepcopy(dict(context.trigger_evidence or {}))
        message = render_feedback_message(
            event,
            growth_source=str(evidence_dict.get("growth_source") or ""),
            trigger_evidence=evidence_dict,
            max_chars=self.policy.max_message_chars,
        )
        if not message:
            return None
        event["message_len"] = len(message)
        errors = validate_feedback_event(event)
        if errors:
            raise ValueError("invalid C7 feedback event: " + "; ".join(errors))

        record = FeedbackAuditRecord(
            event=copy.deepcopy(event),
            message=message,
            trigger_evidence=evidence_dict,
            subsequent_choice="unknown",
            active=True,
            emitted_at=time.time(),
        )
        seen.add(dedupe_key)
        self._active.setdefault(task_key, {})[dedupe_key] = record
        self._audit.append(record)
        self._by_key[dedupe_key] = record
        self._injected_tokens[task_key] = (
            self._injected_tokens.get(task_key, 0) + self._estimate_tokens(message)
        )
        if self.sink is not None:
            if hasattr(self.sink, "record"):
                self.sink.record(copy.deepcopy(event))
            elif callable(self.sink):
                self.sink(copy.deepcopy(event))
        return FeedbackDecision(
            event=copy.deepcopy(event),
            message=message,
            message_len=len(message),
            trigger_evidence=evidence_dict,
            dedupe_key=dedupe_key,
            blocking=False,
        )


    def observe(
        self,
        task_id: str,
        attempt: int,
        *,
        step_no: int,
        tool_calls: int,
        gap: str,
        operation: OperationRecord | None = None,
        operations: Sequence[OperationRecord] | None = None,
        context_estimate: int | None = None,
        context_estimates: Sequence[int | None] | None = None,
        cost_estimates: Sequence[int | None] | None = None,
        scope: str = "",
        version: str = "",
        required_outputs_ready: bool = False,
        growth_source: str = "",
        action_reason: str = "",
        explicit_full_processing: bool = False,
        reusable_results: Sequence[ReusableResult] | None = None,
    ) -> FeedbackDecision | None:
        """Detect a trigger from operations and emit at most one optional hint."""
        if operation is not None:
            self.note_operation(task_id, attempt, operation)
            ops = list(self.operations(task_id, attempt))
        elif operations is not None:
            ops = list(operations)
        else:
            ops = list(self.operations(task_id, attempt))
        finding = detect_trigger(
            ops,
            gap=gap,
            scope=scope,
            version=version,
            required_outputs_ready=required_outputs_ready,
            context_estimates=context_estimates,
            cost_estimates=cost_estimates,
            growth_source=growth_source,
            policy=self.policy,
        )
        if finding is None:
            return None
        refs: list[ReusableResult]
        if reusable_results is not None:
            refs = list(reusable_results)
        else:
            refs = []
            seen: set[tuple[str, str, str]] = set()
            reversed_ops = list(reversed(ops))
            ordered_ops = [
                item for item in reversed_ops
                if (item.scope or finding.scope) == finding.scope
            ] + [
                item for item in reversed_ops
                if (item.scope or finding.scope) != finding.scope
            ]
            for op in ordered_ops:
                if (
                    op.status == "success"
                    and op.result_id
                    and op.result_version
                    and (op.scope or finding.scope)
                ):
                    key = (op.result_id, op.result_version, op.scope or finding.scope)
                    if key not in seen:
                        seen.add(key)
                        refs.append(ReusableResult(*key))
        evidence = dict(finding.evidence)
        if growth_source and "growth_source" not in evidence:
            evidence["growth_source"] = growth_source
        context = FeedbackContext(
            task_id=task_id,
            attempt=attempt,
            step_no=step_no,
            tool_calls=tool_calls,
            reason=finding.reason,
            scope=finding.scope,
            version=finding.version,
            gap=finding.gap,
            context_estimate=context_estimate,
            reusable_results=tuple(refs),
            repeated_read_count=finding.repeated_read_count,
            trigger_evidence=evidence,
            action_reason=action_reason,
            explicit_full_processing=explicit_full_processing,
        )
        return self.evaluate(context)


# ---------------------------------------------------------------------------
# Cost metering: request records, actual I/O, approvals, process timing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimingRecord:
    category: str
    start: float
    end: float
    label: str = ""


@dataclass(frozen=True)
class RequestUsage:
    request_id: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    supplier_cost: float | None = None
    currency: str = ""
    supplier_available: bool = False
    local_estimate: bool = False


@dataclass(frozen=True)
class IoRecord:
    source: str
    read_bytes: int | None = None
    write_bytes: int | None = None


def _union_seconds(intervals: Sequence[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted((float(start), float(end)) for start, end in intervals)
    total = 0.0
    cur_start, cur_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= cur_end:
            cur_end = max(cur_end, end)
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    total += cur_end - cur_start
    return max(0.0, total)


def _overlap_seconds(
    left: Sequence[tuple[float, float]],
    right: Sequence[tuple[float, float]],
) -> float:
    overlaps: list[tuple[float, float]] = []
    for l_start, l_end in left:
        for r_start, r_end in right:
            start = max(float(l_start), float(r_start))
            end = min(float(l_end), float(r_end))
            if end > start:
                overlaps.append((start, end))
    return _union_seconds(overlaps)


class CostMeter:
    """Low-sensitivity cost ledger with non-overlapping timing totals.

    Timing is separated into execution, queue and approval categories.  Each
    category is unioned; the total wall time is the union across all
    categories, so overlapping periods are never directly added.  Supplier
    cost is ``unknown`` unless the supplier provided it; cached token counts
    are never converted into a price.
    """

    def __init__(self) -> None:
        self._timings: list[TimingRecord] = []
        self._approvals: list[dict[str, Any]] = []
        self._io: list[IoRecord] = []
        self._requests: list[RequestUsage] = []

    def record_timing(
        self,
        category: str,
        start: float,
        end: float,
        *,
        label: str = "",
    ) -> TimingRecord:
        if category not in TIMING_CATEGORIES:
            raise ValueError(f"unknown timing category: {category}")
        if not _is_number(start) or not _is_number(end):
            raise ValueError("timing start/end must be finite numbers")
        if float(end) < float(start):
            raise ValueError("timing end must not precede start")
        record = TimingRecord(category, float(start), float(end), str(label or ""))
        self._timings.append(record)
        return record

    def record_approval(
        self,
        approval_id: str,
        start: float,
        end: float,
        *,
        decision: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        """Record an approval wait interval and event (never auto-approves)."""
        self.record_timing("approval", start, end, label=str(approval_id))
        event = {
            "approval_id": str(approval_id or ""),
            "decision": str(decision or ""),
            "reason": str(reason or ""),
            "wait_seconds": max(0.0, float(end) - float(start)),
        }
        self._approvals.append(event)
        return event

    def record_io(
        self,
        source: str,
        *,
        read_bytes: int | None = None,
        write_bytes: int | None = None,
    ) -> IoRecord:
        for name, value in (("read_bytes", read_bytes), ("write_bytes", write_bytes)):
            if value is not None and (not _is_int(value) or value < 0):
                raise ValueError(f"{name} must be a non-negative integer or None")
        record = IoRecord(str(source or ""), read_bytes, write_bytes)
        self._io.append(record)
        return record

    def record_request(self, usage: RequestUsage) -> None:
        if not isinstance(usage, RequestUsage):
            raise TypeError("usage must be a RequestUsage")
        for name in ("input_tokens", "output_tokens", "cached_tokens"):
            value = getattr(usage, name)
            if value is not None and (not _is_int(value) or value < 0):
                raise ValueError(f"{name} must be a non-negative integer or None")
        if usage.supplier_cost is not None and not _is_number(usage.supplier_cost):
            raise ValueError("supplier_cost must be a finite number or None")
        self._requests.append(usage)

    def timing_summary(self) -> dict[str, Any]:
        by_category: dict[str, list[tuple[float, float]]] = {
            name: [] for name in TIMING_CATEGORIES
        }
        all_intervals: list[tuple[float, float]] = []
        for record in self._timings:
            by_category[record.category].append((record.start, record.end))
            all_intervals.append((record.start, record.end))
        per_category = {
            name: _union_seconds(by_category[name]) for name in TIMING_CATEGORIES
        }
        total_wall = _union_seconds(all_intervals)
        sum_categories = sum(per_category.values())
        return {
            "execution_seconds": per_category["execution"],
            "queue_seconds": per_category["queue"],
            "approval_seconds": per_category["approval"],
            "total_wall_seconds": total_wall,
            "sum_category_seconds": sum_categories,
            "overlap_seconds": max(0.0, sum_categories - total_wall),
            "overlaps": {
                "execution_queue": _overlap_seconds(
                    by_category["execution"], by_category["queue"]
                ),
                "execution_approval": _overlap_seconds(
                    by_category["execution"], by_category["approval"]
                ),
                "queue_approval": _overlap_seconds(
                    by_category["queue"], by_category["approval"]
                ),
            },
            "category_records": {
                name: len(by_category[name]) for name in TIMING_CATEGORIES
            },
            "approval_events": copy.deepcopy(self._approvals),
        }


    def io_summary(self) -> dict[str, Any]:
        read_sum = 0
        write_sum = 0
        unknown_read = 0
        unknown_write = 0
        for record in self._io:
            if record.read_bytes is None:
                unknown_read += 1
            else:
                read_sum += int(record.read_bytes)
            if record.write_bytes is None:
                unknown_write += 1
            else:
                write_sum += int(record.write_bytes)
        return {
            "records": len(self._io),
            "read_bytes": read_sum,
            "write_bytes": write_sum,
            "unknown_read_records": unknown_read,
            "unknown_write_records": unknown_write,
            "unknown_records": len(
                [
                    r for r in self._io
                    if r.read_bytes is None or r.write_bytes is None
                ]
            ),
            "sources": [r.source for r in self._io],
        }

    def request_summary(self) -> dict[str, Any]:
        input_sum = 0
        output_sum = 0
        cached_sum = 0
        unknown_tokens = 0
        unknown_cached = 0
        local_estimates = 0
        supplier_complete = bool(self._requests)
        supplier_cost = 0.0
        currencies: set[str] = set()
        for usage in self._requests:
            if usage.input_tokens is None or usage.output_tokens is None:
                unknown_tokens += 1
            else:
                input_sum += int(usage.input_tokens)
                output_sum += int(usage.output_tokens)
            if usage.cached_tokens is None:
                unknown_cached += 1
            else:
                cached_sum += int(usage.cached_tokens)
            if usage.local_estimate:
                local_estimates += 1
            if not usage.supplier_available or usage.supplier_cost is None:
                supplier_complete = False
            else:
                supplier_cost += float(usage.supplier_cost)
                if usage.currency:
                    currencies.add(usage.currency)
        if not self._requests:
            supplier_cost_value: Any = "unknown"
            currency = ""
        elif supplier_complete:
            supplier_cost_value = supplier_cost
            currency = next(iter(currencies)) if len(currencies) == 1 else ""
        else:
            supplier_cost_value = "unknown"
            currency = ""
        provider_complete = bool(self._requests) and unknown_tokens == 0
        cached_complete = bool(self._requests) and unknown_cached == 0
        return {
            "requests": len(self._requests),
            "input_tokens": input_sum if provider_complete else "unknown",
            "output_tokens": output_sum if provider_complete else "unknown",
            "known_input_tokens": input_sum,
            "known_output_tokens": output_sum,
            "cached_tokens": cached_sum if cached_complete else "unknown",
            "known_cached_tokens": cached_sum,
            "unknown_token_requests": unknown_tokens,
            "unknown_cached_requests": unknown_cached,
            "provider_tokens_complete": provider_complete,
            "local_estimate_requests": local_estimates,
            "supplier_cost": supplier_cost_value,
            "currency": currency,
            "supplier_cost_unknown": supplier_cost_value == "unknown",
            "price_basis": "supplier_usage" if supplier_complete else "unknown",
            "price_derived_from_cache_hits": False,
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "contract_version": CONTRACT_VERSION,
            "timing": self.timing_summary(),
            "io": self.io_summary(),
            "requests": self.request_summary(),
        }


__all__ = [
    "CONTRACT_SECTION",
    "CONTRACT_VERSION",
    "CAPABILITY_STATUSES",
    "CapabilityView",
    "CostMeter",
    "DYNAMIC_FEEDBACK_TEXT",
    "FEEDBACK_EVENT_FIELDS",
    "FeedbackAuditRecord",
    "FeedbackContext",
    "FeedbackController",
    "FeedbackDecision",
    "FeedbackLog",
    "FeedbackPolicy",
    "GoalAssessment",
    "GoalContext",
    "HINT_TEMPLATE",
    "IoRecord",
    "MODE_BATCH",
    "MODE_DIRECT_EXPLAIN",
    "MODE_FULL_REVIEW",
    "MODE_LOCAL_GAP",
    "MODE_USER_RECOMPUTE",
    "NON_REUSE_REASONS",
    "OperationRecord",
    "PROGRAMMING_REFERENCE_NAME",
    "PROGRAMMING_REFERENCE_TOPIC",
    "PROGRAMMING_RULES_TEXT",
    "REASON_ACTIVE_REFRESH",
    "REASON_CONTEXT_GROWTH",
    "REASON_COST_GROWTH_NO_GAP_CHANGE",
    "REASON_DELIVERY_READY",
    "REASON_DISPLAY_TRUNCATED_REREAD",
    "REASON_FAILED_RESULT",
    "REASON_NO_REUSABLE_RESULT",
    "REASON_REPEATED_FAILURE_SAME_CONDITION",
    "REASON_REPEATED_READ",
    "REASON_REUSABLE",
    "REASON_UNCHANGED_RERUN",
    "REASON_UNPUBLISHED_RESULT",
    "REUSE_ACTIVE_REFRESH",
    "REUSE_FAILURE_FIX",
    "REUSE_INDEPENDENT_REVIEW",
    "REUSE_MODIFIED_CONDITION",
    "REUSE_USER_REDO",
    "RequestUsage",
    "ReuseDecision",
    "ReusableResult",
    "TimingRecord",
    "TRIGGER_REASONS",
    "TriggerFinding",
    "assess_objective",
    "capability_brief",
    "capability_view",
    "detect_trigger",
    "full_capability_list",
    "judge_reuse",
    "make_dedupe_key",
    "method_notice",
    "params_digest",
    "programming_available",
    "programming_guidance",
    "render_feedback_message",
    "result_ref_clipped",
    "reusable_from_result_ref",
    "specified_method_status",
    "validate_feedback_event",
]
