"""交付闸门：进入「已交付」之前，按任务规格核一次。

与 `delivery.py` 的分工：那里只验「必需交付物在不在」，发现一律是建议；
这里把「子目标有没有完成记录」与「交付物在不在」合成一个结论，供收尾路径
决定停在复核还是推进到交付。

三条边界：

- 只看根会话，且只在 `integration` / `critical_review` 两格运行。普通追问与
  子 agent 自己的收尾不走这里。
- 子目标按 `(task_id, revision, agent, goal)` 匹配完成记录。旧记录没有任务号与
  版本时按角色与目标匹配；有任务号却对不上、或版本落后的，不算覆盖。
- 交不出的必需产物是阻塞，找不到登记表或工作区只是「没法验」，不据此拦。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from vsagent.core.agent.roles.contracts import TaskSpec
from . import coverage, inputs
from .base import Finding
from .delivery import check as check_outputs
from .output_contract import contract_for

NAME = "gate"

UNVERIFIABLE_CODES = frozenset({"no_ledger", "no_workspace", "ledger_unreadable"})


@dataclass(frozen=True)
class Verdict:
    """一次交付判定的结论。`target` 是应当停留或前往的战役状态。"""

    passed: bool
    target: str
    findings: tuple[Finding, ...] = ()
    missing_subgoals: tuple[str, ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)

    @property
    def problems(self) -> tuple[str, ...]:
        return tuple(f"{item.code}：{item.message}" for item in self.findings)


def _records(session: Any) -> list[dict[str, Any]]:
    state = getattr(session, "task_state", None)
    rows = getattr(state, "completed", ()) or ()
    return [
        dict(row)
        for row in rows
        if isinstance(row, dict)
        and str(row.get("status") or "done") == "done"
        and not str(row.get("stale_reason") or "").strip()
        and str(row.get("report_status") or "")
        not in ("partial", "failed", "cancelled")
    ]


def _goal_texts(record: dict[str, Any]) -> list[str]:
    goals = record.get("goals") or ()
    out = [str(item).strip() for item in goals if str(item).strip()]
    objective = str(record.get("objective") or "").strip()
    if objective:
        out.extend(part.strip() for part in objective.split("；") if part.strip())
    return out


def _record_inputs(record: dict[str, Any], ledger: Any) -> tuple[tuple[str, str], ...]:
    values = list((record.get("inputs") or {}).values())
    values.extend(record.get("artifact_refs") or ())
    for rows in (record.get("input_bindings") or {}).values():
        values.extend(str(item.get("handle") or "") for item in rows if isinstance(item, dict))
    return inputs.unusable(
        values, ledger, fingerprints=record.get("fingerprints") or {}
    )


def _covers(
    record: dict[str, Any],
    agent: str,
    goal: str,
    task: TaskSpec,
    ledger: Any = None,
    goal_id: str = "",
) -> bool:
    if str(record.get("role") or "") != agent:
        return False
    record_task = str(record.get("task_id") or "").strip()
    if record_task:
        if task.task_id and record_task != task.task_id:
            return False
        # 带任务号的记录一律比版本：缺版本按 0 算。上一版的完成记录不覆盖
        # 这一版新增的子目标，否则改过任务之后旧结果会替新要求交差。
        raw_revision = record.get("revision")
        try:
            revision = int(raw_revision) if raw_revision is not None else 0
        except (TypeError, ValueError):
            revision = 0
        if revision < task.revision:
            return False
    wanted = goal.strip()
    if not wanted:
        return False
    if _unbacked(record):
        return False
    if _record_inputs(record, ledger):
        return False
    record_id = str(record.get("goal_id") or "").strip()
    if goal_id and record_id and record_id == goal_id:
        return True
    return wanted in _goal_texts(record)


def _subgoals(task: TaskSpec) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for row in task.subgoals:
        agent = str(row.get("agent") or "").strip()
        goal = str(row.get("goal") or "").strip()
        if agent and goal:
            out.append((agent, goal, str(row.get("goal_id") or "").strip()))
    return out


def _same_item(
    record: dict[str, Any], agent: str, goal: str, goal_id: str = ""
) -> bool:
    if str(record.get("role") or "") != agent:
        return False
    record_id = str(record.get("goal_id") or "").strip()
    if goal_id and record_id and record_id == goal_id:
        return True
    return goal.strip() in _goal_texts(record)


def _unbacked(record: dict[str, Any]) -> tuple[str, ...]:
    """完成记录声称交了带句柄的产物，但一条句柄也没有。

    报告里的产物引用与登记表实际条目是两件事：只按记录判「做完」，
    会把登记表里查不到的东西当成已交付。
    """
    required = [
        str(item).strip()
        for item in record.get("required_outputs") or ()
        if str(item).strip()
    ]
    handle_outputs = [name for name in required if contract_for(name).kind == "handle"]
    if not handle_outputs:
        return ()
    if record.get("artifact_refs"):
        return ()
    return tuple(handle_outputs)


def _output_findings(
    task: TaskSpec, ledger: Any, workspace: Path | None
) -> list[Finding]:
    findings: list[Finding] = []
    for item in check_outputs(task, ledger=ledger, workspace=workspace):
        if item.code in UNVERIFIABLE_CODES:
            continue
        findings.append(replace(item, validator=NAME, severity="deny"))
    return findings


def check(
    session: Any,
    task: TaskSpec | None,
    *,
    ledger: Any = None,
    workspace: Path | None = None,
) -> Verdict:
    """按任务规格判一次交付。不调用模型，不改状态。"""
    from vsagent.core.agent.execution import campaign_state

    state = str(getattr(session, "campaign_state", "") or "")
    if state not in (campaign_state.INTEGRATION, campaign_state.CRITICAL_REVIEW):
        return Verdict(True, state)
    if task is None:
        return Verdict(True, campaign_state.DELIVERY)

    records = _records(session)
    used: set[int] = set()
    missing: list[str] = []
    findings: list[Finding] = []
    for agent, goal, goal_id in _subgoals(task):
        found = None
        for index, record in enumerate(records):
            if index in used:
                continue
            if _covers(record, agent, goal, task, ledger, goal_id=goal_id):
                found = index
                break
        if found is not None:
            used.add(found)
            continue
        stale = next(
            (
                record
                for record in records
                if _same_item(record, agent, goal, goal_id)
                and _record_inputs(record, ledger)
            ),
            None,
        )
        if stale is not None:
            broken = _record_inputs(stale, ledger)
            findings.append(
                Finding(
                    validator=NAME,
                    code="stale_completion",
                    message=(
                        f"子目标有完成记录，但引用的产物已经不能用了：{agent}：{goal}；"
                        f"{inputs.message(broken)}。先重跑上游，再重新交付这一段。"
                    ),
                    severity="deny",
                )
            )
            continue
        thin = next(
            (
                record
                for record in records
                if _same_item(record, agent, goal, goal_id) and _unbacked(record)
            ),
            None,
        )
        if thin is not None:
            expected = "、".join(_unbacked(thin))
            findings.append(
                Finding(
                    validator=NAME,
                    code="unbacked_completion",
                    message=(
                        f"子目标有完成记录，但没有登记产物：{agent}：{goal}；"
                        f"这次应交 {expected}。先确认登记表里有对应句柄。"
                    ),
                    severity="deny",
                )
            )
            continue
        missing.append(f"{agent}：{goal}")

    for label in missing:
        findings.append(
            Finding(
                validator=NAME,
                code="missing_subgoal",
                message=f"子目标没有完成记录：{label}",
                severity="deny",
            )
        )
    findings.extend(_output_findings(task, ledger, workspace))
    metrics = coverage.measure(ledger, task.acceptance_scope)
    findings.extend(
        coverage.evaluate(
            task.acceptance_criteria, metrics, scope=task.acceptance_scope
        )
    )
    if findings:
        target = (
            campaign_state.CRITICAL_REVIEW
            if state == campaign_state.INTEGRATION
            else state
        )
        return Verdict(False, target, tuple(findings), tuple(missing), metrics)
    return Verdict(True, campaign_state.DELIVERY, coverage=metrics)


def repair_targets(verdict: Verdict) -> tuple[dict[str, str], ...]:
    """把闸门发现翻成「哪个对象、为什么」。分派与失效由修复回路决定。"""
    from vsagent.core.agent.execution import repair

    out: list[dict[str, str]] = []
    for item in verdict.findings:
        handles = repair.handle_tokens(item.message)
        if item.code in repair.INVALID_CODES:
            for handle in handles:
                out.append({"kind": "invalid", "handle": handle, "reason": item.message})
        elif item.code in repair.STALE_CODES:
            for handle in handles:
                out.append({"kind": "stale", "handle": handle, "reason": item.message})
        elif item.code in ("missing_subgoal", "unbacked_completion"):
            role = item.message.split("：", 2)[1].strip() if "：" in item.message else ""
            if role:
                out.append({"kind": "rerun", "role": role, "reason": item.message})
    return tuple(out)


__all__ = ["NAME", "Verdict", "check", "repair_targets"]
