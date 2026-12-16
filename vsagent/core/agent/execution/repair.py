"""一次失败之后怎么办：把发现分成能自动重派的与只能交回用户的。

修复计划只描述动作，不改登记表与任务状态；失效与记账由调用方执行，
这样计划可以先生成、给人看，再决定要不要跑。

两条边界：

- 同一失败指纹只自动重派一次。能力不足的任务重派多少次都还是同一个失败，
  第二次出现就转成用户决策。
- 自动修复最多两轮。两轮之后整份计划交回主控，不再自己往下派。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Iterable

MAX_ROUNDS = 2

INVALID_CODES = frozenset({"artifact_invalidated"})
STALE_CODES = frozenset(
    {
        "artifact_needs_revalidation",
        "stale_input",
        "input_unavailable",
        "file_missing",
    }
)
CAPABILITY_MARKERS = ("不支持", "能力改造", "增加 pocket", "需要能力")

_HANDLE = re.compile(r"(?:receptor|ligandset|artifact)#\d+")
_PROBLEM_CODE = re.compile(r"^验收未通过（([a-z_]+)）：")


@dataclass(frozen=True)
class RepairPlan:
    round: int
    failure_fingerprint: str
    invalid_artifacts: tuple[str, ...] = ()
    stale_artifacts: tuple[str, ...] = ()
    rerun_roles: tuple[str, ...] = ()
    blocked_roles: tuple[str, ...] = ()
    required_capability_changes: tuple[str, ...] = ()
    user_decisions: tuple[str, ...] = ()
    reason: str = ""

    def executable(self) -> bool:
        """能自动跑的条件：有角色可重派，且没有需要用户先决定的事。"""
        return bool(self.rerun_roles) and not self.user_decisions

    def to_dict(self) -> dict[str, Any]:
        return {
            "round": self.round,
            "failure_fingerprint": self.failure_fingerprint,
            "invalid_artifacts": list(self.invalid_artifacts),
            "stale_artifacts": list(self.stale_artifacts),
            "rerun_roles": list(self.rerun_roles),
            "blocked_roles": list(self.blocked_roles),
            "required_capability_changes": list(self.required_capability_changes),
            "user_decisions": list(self.user_decisions),
            "reason": self.reason,
        }

    def summary(self) -> str:
        parts: list[str] = []
        if self.invalid_artifacts:
            parts.append("失效：" + "、".join(self.invalid_artifacts))
        if self.stale_artifacts:
            parts.append("待重新验证：" + "、".join(self.stale_artifacts))
        if self.rerun_roles:
            parts.append("重派：" + "、".join(self.rerun_roles))
        if self.blocked_roles:
            parts.append("阻塞角色：" + "、".join(self.blocked_roles))
        if self.required_capability_changes:
            parts.append("能力缺口：" + "、".join(self.required_capability_changes))
        if self.user_decisions:
            parts.append("待用户决定：" + "、".join(self.user_decisions))
        return "；".join(parts) or self.reason


def failure_fingerprint(
    roles: Iterable[str],
    revision: int,
    codes: Iterable[str],
    artifact_fingerprints: Iterable[str],
) -> str:
    """同一次失败的稳定指纹：谁失败、哪一版、什么代码、牵涉哪些产物内容。"""
    material = "\n".join(
        [
            "roles=" + ",".join(sorted({str(role) for role in roles})),
            f"revision={int(revision or 0)}",
            "codes=" + ",".join(sorted({str(code) for code in codes})),
            "artifacts="
            + ",".join(sorted({str(item) for item in artifact_fingerprints})),
        ]
    )
    return hashlib.sha1(material.encode("utf-8")).hexdigest()[:16]


def handle_tokens(text: str) -> tuple[str, ...]:
    """消息里提到的句柄，按出现顺序去重。"""
    found: list[str] = []
    for handle in _HANDLE.findall(str(text)):
        if handle not in found:
            found.append(handle)
    return tuple(found)


def _artifact_fingerprints(
    handles: Iterable[str], ledger: Any
) -> tuple[str, ...]:
    if ledger is None or not callable(getattr(ledger, "get", None)):
        return ()
    out: list[str] = []
    for handle in handles:
        try:
            entry = ledger.get(handle)
        except Exception:
            continue
        fingerprint = str(getattr(entry, "fingerprint", "") or "")
        if fingerprint:
            out.append(fingerprint)
    return tuple(out)


def plan_from_outcomes(
    outcomes: Iterable[Any],
    *,
    roles: dict[str, str],
    revision: int,
    ledger: Any = None,
    task_state: Any = None,
    reason: str = "",
) -> RepairPlan | None:
    """把没通过验收的任务收成一份修复计划；都通过时返回 None。"""
    failed = [
        item
        for item in outcomes
        if str(getattr(item, "status", "")) == "partial"
    ]
    if not failed:
        return None

    failed_roles = [roles.get(item.task_id, item.task_id) for item in failed]
    codes: set[str] = set()
    stale: list[str] = []
    invalid: list[str] = []
    rerun: list[str] = []
    blocked: list[str] = []
    capability: list[str] = []
    decisions: list[str] = []

    for item in failed:
        role = roles.get(item.task_id, item.task_id)
        item_codes = tuple(getattr(item, "codes", ()) or ())
        codes.update(item_codes)
        texts = list(getattr(item, "problems", ()) or ())
        # 验收问题带各自代码前缀，按条取句柄，免得一条失效把同批另一条里的
        # 无关上游句柄一起拉进失效清单。没有前缀的旧消息退回整项代码。
        for text in texts:
            match = _PROBLEM_CODE.match(str(text))
            row_codes = (match.group(1),) if match else item_codes
            handles = handle_tokens(str(text))
            if any(code in INVALID_CODES for code in row_codes):
                invalid.extend(handle for handle in handles if handle not in invalid)
            if any(code in STALE_CODES for code in row_codes):
                stale.extend(handle for handle in handles if handle not in stale)
        gap = next(
            (text for text in texts if any(mark in text for mark in CAPABILITY_MARKERS)),
            "",
        )
        if gap:
            blocked.append(role)
            if gap not in capability:
                capability.append(gap)
            continue
        if role not in rerun:
            rerun.append(role)

    round_no = int(getattr(task_state, "repair_round", 0) or 0) + 1
    fingerprint = failure_fingerprint(
        failed_roles, revision, codes, _artifact_fingerprints([*stale, *invalid], ledger)
    )
    seen = bool(
        task_state is not None
        and callable(getattr(task_state, "repair_seen", None))
        and task_state.repair_seen(fingerprint)
    )
    if seen:
        decisions.append("同一失败再次出现，不再自动重派；需要用户决定下一步")
    if round_no > MAX_ROUNDS:
        decisions.append("自动修复两轮仍未通过，交回主控")
    return RepairPlan(
        round=round_no,
        failure_fingerprint=fingerprint,
        invalid_artifacts=tuple(invalid),
        stale_artifacts=tuple(stale),
        rerun_roles=tuple(rerun),
        blocked_roles=tuple(blocked),
        required_capability_changes=tuple(capability),
        user_decisions=tuple(decisions),
        reason=reason or "验收未通过",
    )


def plan_from_campaign(
    campaign: Any,
    *,
    spec: Any = None,
    ledger: Any = None,
    task_state: Any = None,
) -> RepairPlan | None:
    schedule = getattr(campaign, "schedule", None)
    if schedule is None:
        return None
    roles = {task.task_id: task.role for task in campaign.tasks}
    return plan_from_outcomes(
        schedule.outcomes.values(),
        roles=roles,
        revision=int(getattr(spec, "revision", 0) or 0),
        ledger=ledger,
        task_state=task_state,
    )


def plan_from_findings(
    findings: Iterable[Any],
    targets: Iterable[dict[str, str]],
    *,
    revision: int,
    ledger: Any = None,
    task_state: Any = None,
) -> RepairPlan | None:
    """根会话闸门没通过时的修复计划。这里不重派，只把对象与去向记下来。"""
    items = list(findings)
    if not items:
        return None
    codes = {str(getattr(item, "code", "")) for item in items}
    invalid: list[str] = []
    stale: list[str] = []
    rerun: list[str] = []
    for row in targets:
        kind = str(row.get("kind") or "")
        handle = str(row.get("handle") or "")
        role = str(row.get("role") or "")
        if kind == "invalid" and handle and handle not in invalid:
            invalid.append(handle)
        elif kind == "stale" and handle and handle not in stale:
            stale.append(handle)
        elif kind == "rerun" and role and role not in rerun:
            rerun.append(role)
    messages = [str(getattr(item, "message", "")) for item in items]
    capability = [
        text
        for text in messages
        if any(mark in text for mark in CAPABILITY_MARKERS)
    ]
    round_no = int(getattr(task_state, "repair_round", 0) or 0) + 1
    fingerprint = failure_fingerprint(
        rerun, revision, codes, _artifact_fingerprints([*invalid, *stale], ledger)
    )
    decisions: list[str] = []
    seen = bool(
        task_state is not None
        and callable(getattr(task_state, "repair_seen", None))
        and task_state.repair_seen(fingerprint)
    )
    if seen:
        decisions.append("同一失败再次出现，不再自动重派；需要用户决定下一步")
    if round_no > MAX_ROUNDS:
        decisions.append("自动修复两轮仍未通过，交回主控")
    return RepairPlan(
        round=round_no,
        failure_fingerprint=fingerprint,
        invalid_artifacts=tuple(invalid),
        stale_artifacts=tuple(stale),
        rerun_roles=tuple(rerun),
        required_capability_changes=tuple(dict.fromkeys(capability)),
        user_decisions=tuple(decisions),
        reason="交付闸门未通过",
    )


__all__ = [
    "MAX_ROUNDS",
    "RepairPlan",
    "failure_fingerprint",
    "handle_tokens",
    "plan_from_campaign",
    "plan_from_findings",
    "plan_from_outcomes",
]
