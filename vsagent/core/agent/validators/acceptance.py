from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable

from vsagent.core.agent.roles.contracts import AgentReport, AgentTask
from vsagent.core.agent.roles.templates import APPROVAL_TOOLS
from vsagent.core.models import PartType, Session, ToolStatus
from . import coverage, inputs
from .base import Finding
from .output_contract import (
    contract_for,
    parse_target,
    verify,
    verify_handle,
    verify_path,
)

NAME = "acceptance"


@dataclass(frozen=True)
class Acceptance:
    """一个子任务的验收结果。`review` 是交给评审的条目，不算失败。"""

    findings: tuple[Finding, ...] = ()
    checked: tuple[str, ...] = ()
    review: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.findings

    @property
    def blocking(self) -> tuple[Finding, ...]:
        """合同要求的那几条没满足。调用方据此改状态。"""
        return tuple(item for item in self.findings if item.blocking)

    @property
    def advisory(self) -> tuple[Finding, ...]:
        """只在任务书里出现、由父 agent 写的条件；不满足也照常结束。"""
        return tuple(item for item in self.findings if not item.blocking)

    @staticmethod
    def _lines(items: Iterable[Finding]) -> tuple[str, ...]:
        return tuple(f"验收未通过（{item.code}）：{item.message}" for item in items)

    def problems(self) -> tuple[str, ...]:
        return self._lines(self.findings)

    def blocking_problems(self) -> tuple[str, ...]:
        return self._lines(self.blocking)

    def advisory_problems(self) -> tuple[str, ...]:
        return self._lines(self.advisory)


def recorded_approvals(session: Session | None) -> tuple[str, ...]:
    """子会话里被用户放行过的工具。

    审批结果没有单独的账本，但每次放行都写在工具 Part 的 `permission` 上：
    有这一句就说明用户或项目规则真的放行过，不是模型自己声明。
    """
    if session is None:
        return ()
    out: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is not PartType.TOOL or part.tool_status is not ToolStatus.COMPLETED:
                continue
            if not str(part.permission or "").strip():
                continue
            for value in (part.tool_name, part.permission):
                text = str(value or "").strip()
                if text and text not in out:
                    out.append(text)
    return tuple(out)


def _row_output(row: dict[str, Any], target: str) -> str:
    return str(row.get("output") or "").strip() or str(target or "").strip()


def _artifact(
    label: str,
    target: str,
    *,
    ledger: Any,
    workspace: Path | None,
    site: str = "",
    frame: str = "",
) -> Finding | None:
    scheme, value = parse_target(target)
    if scheme == "path":
        return verify_path(label, workspace=workspace, path=value)
    contract = contract_for(label)
    if contract.kind == "path":
        return verify_path(label, workspace=workspace, path=contract.target)
    if contract.kind in ("handle", "table"):
        return verify(label, ledger=ledger, workspace=workspace)
    if contract.kind == "manual":
        return Finding(
            validator=NAME,
            code="artifact_unverifiable",
            message=f"{label} 的合同是人工评审，不能按 artifact_exists 判定",
            severity="warn",
        )
    return verify_path(label, workspace=workspace, path=target)


def _handle(
    label: str,
    target: str,
    *,
    ledger: Any,
    site: str = "",
    frame: str = "",
) -> Finding | None:
    contract = contract_for(label)
    kind = contract.target if contract.kind == "handle" else ""
    meta_kind = contract.meta_kind if contract.kind == "handle" else ""
    exact = ""
    scheme, value = parse_target(target)
    if scheme == "artifact":
        kind, meta_kind = "artifact", value
    elif scheme == "handle":
        kind, meta_kind = value, ""
    elif scheme == "path":
        return Finding(
            validator=NAME,
            code="target_mismatch",
            message=f"{label} 要验登记表，target 却写了路径：{target}",
            severity="warn",
        )
    elif "#" in target:
        exact = target
    elif not kind:
        kind = target
    return verify_handle(
        label,
        ledger=ledger,
        kind=kind,
        meta_kind=meta_kind,
        exact=exact,
        site=site,
        frame=frame,
    )


def _evidence(label: str, report: AgentReport | None) -> Finding | None:
    if report is None:
        return Finding(
            validator=NAME,
            code="missing_report",
            message=f"{label} 要验证据，但这一轮没有报告可读",
            severity="warn",
        )
    if report.evidence_refs or report.evidence:
        return None
    return Finding(
        validator=NAME,
        code="missing_evidence",
        message=f"{label} 要求报告带证据引用，实际一条也没有",
        severity="warn",
    )


def _approval(label: str, target: str, approvals: Iterable[str]) -> Finding | None:
    subject = target
    scheme, value = parse_target(target)
    if scheme == "approval":
        subject = value
    wanted = [subject]
    wanted.extend(APPROVAL_TOOLS.get(subject, ()))
    for approved in approvals:
        for item in wanted:
            if item and (item == approved or item in approved):
                return None
    return Finding(
        validator=NAME,
        code="missing_approval",
        message=f"{label} 要求确认点「{subject}」已有用户放行记录，实际没有",
        severity="warn",
    )


def _bindings_findings(
    bindings: Any,
    *,
    ledger: Any,
    already: set[str],
) -> list[Finding]:
    """绑定输入在验收时再核一遍：状态、文件、位点与坐标系。

    调度前绑定过不等于跑完还可用：子会话跑的过程中上游可能被失效或替代。
    """
    if bindings is None or ledger is None:
        return []
    found: list[Finding] = []
    frames: list[str] = []
    for key, values in (getattr(bindings, "bound", None) or {}).items():
        sites: list[str] = []
        for item in values:
            handle = str(getattr(item, "handle", "") or "")
            if handle and handle not in already:
                try:
                    entry = ledger.get(handle)
                except Exception:
                    found.append(
                        Finding(
                            validator=NAME,
                            code="stale_input",
                            message=f"输入 {key} 的 {handle} 在登记表里找不到了",
                            severity="deny",
                        )
                    )
                    continue
                status = str(getattr(entry, "status", "active"))
                if status not in ("active", "provisional"):
                    found.append(
                        Finding(
                            validator=NAME,
                            code="stale_input",
                            message=f"输入 {key} 的 {handle} 状态为 {status}，不能继续使用",
                            severity="deny",
                        )
                    )
                    continue
                if str(getattr(entry, "file_state", "ok")) != "ok":
                    found.append(
                        Finding(
                            validator=NAME,
                            code="file_missing",
                            message=(
                                f"输入 {key} 的 {handle} 文件状态为 "
                                f"{getattr(entry, 'file_state', '')}"
                            ),
                            severity="deny",
                        )
                    )
                    continue
            frame = str(getattr(item, "frame", "") or "").strip()
            if frame:
                frames.append(frame)
            site = str(getattr(item, "site", "") or "").strip()
            if site:
                sites.append(site)
        if len(set(sites)) > 1:
            found.append(
                Finding(
                    validator=NAME,
                    code="site_mismatch",
                    message=f"输入 {key} 同时给了不同位点：{'、'.join(sorted(set(sites)))}",
                    severity="deny",
                )
            )
    if len(set(frames)) > 1:
        found.append(
            Finding(
                validator=NAME,
                code="frame_mismatch",
                message=(
                    "输入来自不同坐标参照："
                    + "、".join(sorted(set(frames)))
                    + "；先叠合到同一参照再继续"
                ),
                severity="deny",
            )
        )
    return found


def _reference(bindings: Any) -> tuple[str, str]:
    """这次任务的参照位点与坐标参照；多个坐标系冲突时留空，交给 frame 检查报。"""
    if bindings is None:
        return "", ""
    site = ""
    frames: set[str] = set()
    for key, values in (getattr(bindings, "bound", None) or {}).items():
        for item in values:
            frame = str(getattr(item, "frame", "") or "").strip()
            if frame:
                frames.add(frame)
            if key == "pocket" and not site:
                site = str(getattr(item, "site", "") or "").strip()
    return site, (next(iter(frames)) if len(frames) == 1 else "")


def check(
    task: AgentTask | None,
    *,
    report: AgentReport | None = None,
    ledger: Any = None,
    workspace: Path | None = None,
    approvals: Iterable[str] | None = None,
    session: Session | None = None,
    bindings: Any = None,
) -> Acceptance:
    """按任务合同逐条验收。不调用模型，不改状态。"""
    if task is None:
        return Acceptance()
    recorded = tuple(approvals) if approvals is not None else recorded_approvals(session)
    site_ref, frame_ref = _reference(bindings)
    findings: list[Finding] = []
    checked: list[str] = []
    review: list[str] = []
    metrics: dict[str, Any] | None = None
    for row in task.acceptance_criteria:
        kind = str(row.get("kind") or "").strip()
        target = str(row.get("target") or "").strip()
        label = _row_output(row, target)
        checked.append(f"{kind}：{label}")
        if kind == "review_required":
            review.append(target)
            continue
        if kind in ("batch_coverage", "batch_quality"):
            if metrics is None:
                metrics = coverage.measure(ledger)
            findings.extend(coverage.evaluate([row], metrics))
            continue
        if kind == "artifact_exists":
            finding = _artifact(
                label,
                target,
                ledger=ledger,
                workspace=workspace,
                site=site_ref,
                frame=frame_ref,
            )
        elif kind == "handle_registered":
            finding = _handle(
                label,
                target,
                ledger=ledger,
                site=site_ref,
                frame=frame_ref,
            )
        elif kind == "evidence_ref":
            finding = _evidence(label, report)
        elif kind == "approval_recorded":
            finding = _approval(label, target, recorded)
        else:
            finding = Finding(
                validator=NAME,
                code="unknown_kind",
                message=f"{label} 的验收类别不认识：{kind}",
                severity="warn",
            )
        if finding is not None:
            if str(row.get("source") or "") == "contract":
                # 模板补的这条是任务必须交的东西，不满足要拦住这一段；
                # 父 agent 自己写的条件保留为建议，改状态会让子 agent
                # 因为任务书里没看见的要求被判 partial。
                finding = replace(finding, severity="deny")
            findings.append(finding)
    broken = inputs.unusable(task.input_refs.values(), ledger)
    if broken:
        findings.append(
            Finding(
                validator=NAME,
                code="input_unavailable",
                message=(
                    "这一段的输入已经不能用了："
                    + inputs.message(broken)
                    + "。先让上游重新产出或恢复可用，再验收这一段。"
                ),
                severity="deny",
            )
        )
    findings.extend(
        _bindings_findings(
            bindings,
            ledger=ledger,
            already={handle for handle, _reason in broken},
        )
    )
    return Acceptance(
        findings=tuple(findings),
        checked=tuple(checked),
        review=tuple(review),
    )


def describe(task: AgentTask | None) -> str:
    """验收条件的一行说明，供调试输出使用。"""
    if task is None or not task.acceptance_criteria:
        return "无"
    return "、".join(
        f"{row['kind']}：{row['target']}" for row in task.acceptance_criteria
    )


__all__ = [
    "NAME",
    "Acceptance",
    "check",
    "describe",
    "recorded_approvals",
]
