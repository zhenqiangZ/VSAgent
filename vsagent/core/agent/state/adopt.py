from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Mapping

from vsagent.core.agent import authorization
from vsagent.core.agent.research import references
from vsagent.core.agent.research.reporting import (
    REPORT_KIND,
    ReportError,
    read_report,
    verify_candidate_quote,
)
from vsagent.core.agent.state.hypothesis_rules import (
    discriminator_problem,
    expected_problem,
    rivals_problem,
)
from vsagent.core.agent.state.ledger import LedgerError, SessionLedger
from vsagent.core.agent.tools import Tool, ToolError, ToolResult, ToolSpec
from vsagent.core.models import Hypothesis, TaskState

REPORT_FILE = "mechanism_report.json"


def _allocation(state: TaskState, count: int) -> list[str]:
    used = {item.id for item in state.hypotheses if item.id}
    index = len(used) + 1
    out: list[str] = []
    for _ in range(count):
        while f"hyp#{index}" in used:
            index += 1
        value = f"hyp#{index}"
        out.append(value)
        used.add(value)
        index += 1
    return out


def _scope_problem(scope: Any, report: Any, proposal_ids: list[str]) -> str:
    if not isinstance(scope, dict):
        return ""
    checks = (
        ("report_ref", report.handle),
        ("report_id", report.id),
        ("content_fingerprint", report.content_fingerprint),
    )
    for key, expected in checks:
        value = scope.get(key)
        if value not in (None, "") and str(value).strip() != str(expected):
            return f"授权范围限定 {key}={value}，与本次报告不一致"
    version = scope.get("report_version")
    if version not in (None, "") and int(version) != int(report.version):
        return f"授权范围限定报告版本 {version}，当前报告是第 {report.version} 版"
    allowed = scope.get("proposal_ids")
    if allowed is not None:
        if not isinstance(allowed, list):
            return "授权范围的 proposal_ids 无法识别"
        names = {str(item).strip() for item in allowed}
        missing = [item for item in proposal_ids if item not in names]
        if missing:
            return f"授权范围不含这些提案：{'、'.join(missing)}"
    return ""


def _formal_authorization(
    session: Any, report: Any, selected_ids: list[str]
) -> dict[str, Any]:
    if session is None:
        raise ToolError(
            "正式采纳研究报告需要当前会话里的有效授权（adopt_hypothesis），"
            "这次调用没有会话信息。"
        )
    task_id = str(
        getattr(session, "task_id", "")
        or getattr(session, "campaign_id", "")
        or ""
    )
    try:
        revision = int(getattr(session, "campaign_revision", 0) or 0)
    except (TypeError, ValueError):
        revision = 0
    root_id = str(
        getattr(session, "family_id", "") or getattr(session, "id", "") or ""
    )
    arguments = {"report": report.handle, "proposals": list(selected_ids)}
    reasons: list[str] = []
    for record in authorization.active(session):
        ok, reason = authorization.allows(
            record,
            root_id=root_id,
            task_id=task_id,
            revision=revision,
            tool="adopt_hypothesis",
            arguments=arguments,
        )
        if not ok:
            reasons.append(str(reason))
            continue
        problem = _scope_problem(record.get("scope"), report, selected_ids)
        if problem:
            reasons.append(problem)
            continue
        return record
    detail = "；".join(dict.fromkeys(item for item in reasons if item))
    raise ToolError(
        "未授权正式采纳研究报告：需要当前会话里覆盖 adopt_hypothesis 且未撤销、"
        f"未过期的授权{f'（{detail}）' if detail else ''}。"
    )


class AdoptHypothesisTool(Tool):
    spec = ToolSpec(
        name="adopt_hypothesis",
        description=(
            "报告里的提案，要正式采纳哪几条？\n"
            "输入：report 是报告 handle，proposals 是提案 ID 数组。\n"
            "输出：新建 hyp#N 与来源。\n"
            "边界：只导入选中提案；研究报告须核对原文、版本与授权，重复、未知或失效证据整批不写。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "report": {"type": "string", "description": "报告 handle"},
                "proposals": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "提案 ID",
                },
            },
            "required": ["report", "proposals"],
            "additionalProperties": False,
        },
    )
    task_argument = "state"
    context_argument = "ledger"
    workspace_argument = "workspace"
    session_argument = "session"
    session_optional = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：adopt_hypothesis 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        state = arguments.get("state")
        if not isinstance(state, TaskState):
            return ToolResult(
                output="内核装配问题：adopt_hypothesis 需要任务状态，但这次调用没有拿到。",
                failed=True,
            )
        workspace = arguments.get("workspace")
        if workspace is None:
            return ToolResult(
                output="内核装配问题：adopt_hypothesis 需要科研工作区，但这次调用没有拿到。",
                failed=True,
            )

        report_ref = str(arguments.get("report") or "").strip()
        if not report_ref:
            raise ToolError("report 不能为空：写研究报告 artifact 的 handle。")
        try:
            entry = ledger.get(report_ref)
        except LedgerError as error:
            raise ToolError(str(error)) from error
        kind = str(entry.meta.get("kind") or "")
        if kind == REPORT_KIND:
            return await self._adopt_research_report(
                arguments, ledger, state, workspace, report_ref, entry
            )
        if kind != "mechanism_report":
            raise ToolError(
                f"{report_ref} 不是机制报告或研究报告：meta.kind 是 {kind or '空'}。"
            )
        path = Path(str(getattr(entry, "path", "") or "")) / REPORT_FILE
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ToolError(
                f"读机制报告失败（{type(error).__name__}：{error}）：{path}"
            ) from error
        if not isinstance(payload, Mapping):
            raise ToolError(f"机制报告不是对象：{path}")
        raw_proposals = payload.get("proposed_hypotheses")
        if not isinstance(raw_proposals, list):
            raise ToolError("机制报告里没有 proposed_hypotheses 数组。")
        by_id = {
            str(item.get("proposal_id") or "").strip(): item
            for item in raw_proposals
            if isinstance(item, Mapping) and str(item.get("proposal_id") or "").strip()
        }

        requested = arguments.get("proposals")
        selected_ids: list[str] = []
        if isinstance(requested, list):
            for item in requested:
                value = str(item or "").strip()
                if value and value not in selected_ids:
                    selected_ids.append(value)
        elif requested is not None:
            raise ToolError("proposals 要写成提案 ID 数组。")
        if not selected_ids:
            if not by_id and payload.get("reference_binding_mode") is not None:
                return ToolResult(
                    output=(
                        f"{report_ref} 是参考结合模式报告，没有提案，不产生正式假设；"
                        "直接使用它的 artifact handle 即可。"
                    ),
                    meta={
                        "report": report_ref,
                        "imported": {},
                        "open": sum(1 for item in state.hypotheses if item.is_open()),
                    },
                )
            raise ToolError("proposals 不能为空：列出要导入的提案 ID。")
        unknown = [value for value in selected_ids if value not in by_id]
        if unknown:
            raise ToolError(
                f"这些提案不在 {report_ref} 里：{'、'.join(unknown)}。"
                f"可导入的：{'、'.join(by_id) or '（没有）'}。"
            )
        selected = [by_id[value] for value in selected_ids]

        claims: dict[str, str] = {}
        for item in selected:
            proposal_id = str(item.get("proposal_id") or "").strip()
            revision_of = str(item.get("revision_of") or "").strip()
            if revision_of:
                target = state.find_hypothesis(revision_of)
                if target is None:
                    raise ToolError(
                        f"提案 {proposal_id} 的 revision_of 指向不存在的假设：{revision_of}"
                    )
                if target.kind != "mechanism":
                    raise ToolError(
                        f"提案 {proposal_id} 的 revision_of 要指向机制假设，"
                        f"{revision_of} 是 {target.kind}。"
                    )
            claim = str(item.get("claim") or "").strip()
            if claim in claims:
                raise ToolError(
                    f"提案 {proposal_id} 与 {claims[claim]} 的主张相同：{claim}。"
                )
            claims[claim] = proposal_id
            for existing in state.hypotheses:
                if existing.claim == claim and existing.id != revision_of:
                    raise ToolError(
                        f"提案 {proposal_id} 的主张已经是正式假设 {existing.id}：{claim}。"
                        "要修订用 revision_of 指向原假设，不要重复导入。"
                    )

        ids = _allocation(state, len(selected))
        mapping = {
            str(item["proposal_id"]): hypothesis_id
            for item, hypothesis_id in zip(selected, ids)
        }
        known_hypotheses = {item.id for item in state.hypotheses if item.id}
        created: list[Hypothesis] = []
        for item, hypothesis_id in zip(selected, ids):
            proposal_id = str(item["proposal_id"])
            revision_of = str(item.get("revision_of") or "").strip()
            test = str(item.get("test") or "").strip()
            expected = str(item.get("expected") or "").strip()
            problem = expected_problem(expected, label=f"{proposal_id} 的 expected")
            if problem:
                raise ToolError(problem)
            rivals, problem = rivals_problem(
                item.get("rivals"),
                set(mapping) | known_hypotheses,
                label=f"{proposal_id} 的 rivals",
            )
            if problem:
                raise ToolError(problem)
            if proposal_id in rivals:
                raise ToolError(f"{proposal_id} 不能把自己写成对手。")
            normalized_rivals = [mapping.get(value, value) for value in rivals]
            discriminator = str(item.get("discriminator") or "").strip()
            for old, new in mapping.items():
                if old in discriminator:
                    discriminator = discriminator.replace(old, new)
            problem = discriminator_problem(
                discriminator,
                normalized_rivals,
                test,
                label=f"{proposal_id} 的 discriminator",
            )
            if problem:
                raise ToolError(problem)
            ref_problems, resolved = references.check(
                item.get("evidence_refs"),
                ledger,
                workspace,
                required=True,
                label=f"{proposal_id} 的 evidence_refs",
            )
            if ref_problems:
                raise ToolError("；".join(ref_problems))
            refs = [entry.ref for entry in resolved]
            created.append(
                Hypothesis(
                    id=hypothesis_id,
                    kind="mechanism",
                    claim=str(item.get("claim") or "").strip(),
                    mechanism=str(item.get("mechanism") or "").strip(),
                    evidence=str(item.get("evidence") or "").strip(),
                    evidence_refs=refs,
                    origin_refs=[report_ref, proposal_id],
                    revision_of=revision_of,
                    created_at=time.time(),
                    test=test,
                    expected=expected,
                    rivals=normalized_rivals,
                    discriminator=discriminator,
                )
            )

        state.hypotheses.extend(created)
        state.version += 1
        opened = sum(1 for item in state.hypotheses if item.is_open())
        lines = [f"从 {report_ref} 导入了 {len(created)} 条提案："]
        for item in created:
            compete = (
                "；竞争：" + "、".join(item.rivals) if item.rivals else ""
            )
            source = item.origin_refs[-1] if item.origin_refs else ""
            revised = f"；修订自 {item.revision_of}" if item.revision_of else ""
            lines.append(
                f"- {item.id}（{source}）：{item.claim}{compete}{revised}"
            )
        lines.append(
            f"当前有 {opened} 条未结假设。导入只是建立正式假设，"
            "结论仍要实验数据回填。"
        )
        return ToolResult(
            output="\n".join(lines),
            meta={
                "report": report_ref,
                "imported": mapping,
                "open": opened,
            },
        )

    async def _adopt_research_report(
        self,
        arguments: dict[str, Any],
        ledger: SessionLedger,
        state: TaskState,
        workspace: Any,
        report_ref: str,
        entry: Any,
    ) -> ToolResult:
        root = Path(entry.path).parent if getattr(entry, "path", None) else None
        try:
            report = await asyncio.to_thread(
                read_report, report_ref, ledger, root=root
            )
        except (ReportError, LedgerError) as error:
            raise ToolError(str(error)) from error
        requested = arguments.get("proposals")
        if requested is None:
            raise ToolError("proposals 不能为空：列出要正式采纳的提案 ID。")
        if not isinstance(requested, list):
            raise ToolError("proposals 要写成提案 ID 数组。")
        selected_ids: list[str] = []
        for item in requested:
            value = str(item or "").strip()
            if value and value not in selected_ids:
                selected_ids.append(value)
        if not selected_ids:
            raise ToolError("proposals 不能为空：列出要正式采纳的提案 ID。")
        session = arguments.get("session")
        if session is None:
            raise ToolError(
                f"{report_ref} 是研究报告（meta.kind={REPORT_KIND}），"
                "正式采纳需要当前会话里的有效授权（这次调用没有会话信息，未授权）。"
            )
        auth_record = _formal_authorization(session, report, selected_ids)
        by_id = {
            str(item.get("proposal_id") or "").strip(): dict(item)
            for item in report.candidates
        }
        unknown = [value for value in selected_ids if value not in by_id]
        if unknown:
            raise ToolError(
                f"这些提案不在 {report_ref} 里：{'、'.join(unknown)}。"
                f"可采纳的：{'、'.join(by_id) or '（没有）'}。"
            )

        selected = [by_id[value] for value in selected_ids]
        text_fields = (
            "proposal_id",
            "claim",
            "mechanism",
            "evidence",
            "test",
            "expected",
            "discriminator",
        )
        claims: dict[str, str] = {}
        for item in selected:
            proposal_id = str(item.get("proposal_id") or "").strip()
            for key in (*text_fields, "rivals", "evidence_refs", "quote", "location"):
                if key not in item:
                    raise ToolError(
                        f"提案 {proposal_id} 缺少字段 {key}：不能从缺失字段生成证据或假设。"
                    )
            for key in text_fields:
                value = item.get(key)
                if not isinstance(value, str) or not value.strip():
                    raise ToolError(f"提案 {proposal_id} 的 {key} 不能为空。")
            if not isinstance(item.get("rivals"), list) or any(
                not isinstance(name, str) or not name.strip()
                for name in item.get("rivals") or ()
            ):
                raise ToolError(f"提案 {proposal_id} 的 rivals 要写成非空字符串数组。")
            if not isinstance(item.get("evidence_refs"), list):
                raise ToolError(f"提案 {proposal_id} 的 evidence_refs 要写成数组。")
            problem = verify_candidate_quote(
                item, report.markdown, label=f"提案 {proposal_id}"
            )
            if problem:
                raise ToolError(problem)
            if workspace.was_adopted(
                report_ref=report_ref, proposal_id=proposal_id
            ) is not None:
                raise ToolError(
                    f"提案 {proposal_id} 已从 {report_ref} 正式采纳过，不能重复采纳。"
                )
            for existing in state.hypotheses:
                if (
                    report_ref in existing.origin_refs
                    and proposal_id in existing.origin_refs
                ):
                    raise ToolError(
                        f"提案 {proposal_id} 已是正式假设 {existing.id}，不能重复采纳。"
                    )
            revision_of = str(item.get("revision_of") or "").strip()
            if revision_of:
                target = state.find_hypothesis(revision_of)
                if target is None:
                    raise ToolError(
                        f"提案 {proposal_id} 的 revision_of 指向不存在的假设：{revision_of}"
                    )
                if target.kind != "mechanism":
                    raise ToolError(
                        f"提案 {proposal_id} 的 revision_of 要指向机制假设，"
                        f"{revision_of} 是 {target.kind}。"
                    )
            claim = item["claim"].strip()
            if claim in claims:
                raise ToolError(
                    f"提案 {proposal_id} 与 {claims[claim]} 的主张相同：{claim}。"
                )
            claims[claim] = proposal_id
            for existing in state.hypotheses:
                if existing.claim == claim and existing.id != revision_of:
                    raise ToolError(
                        f"提案 {proposal_id} 的主张已经是正式假设 {existing.id}：{claim}。"
                        "要修订用 revision_of 指向原假设，不要重复导入。"
                    )

        ids = _allocation(state, len(selected))
        mapping = {
            str(item["proposal_id"]): hypothesis_id
            for item, hypothesis_id in zip(selected, ids)
        }
        known_hypotheses = {item.id for item in state.hypotheses if item.id}
        created: list[Hypothesis] = []
        for item, hypothesis_id in zip(selected, ids):
            proposal_id = str(item["proposal_id"]).strip()
            revision_of = str(item.get("revision_of") or "").strip()
            test = str(item.get("test") or "").strip()
            expected = str(item.get("expected") or "").strip()
            problem = expected_problem(expected, label=f"{proposal_id} 的 expected")
            if problem:
                raise ToolError(problem)
            rivals, problem = rivals_problem(
                item.get("rivals"),
                set(mapping) | known_hypotheses,
                label=f"{proposal_id} 的 rivals",
            )
            if problem:
                raise ToolError(problem)
            if proposal_id in rivals:
                raise ToolError(f"{proposal_id} 不能把自己写成对手。")
            normalized_rivals = [mapping.get(value, value) for value in rivals]
            discriminator = str(item.get("discriminator") or "").strip()
            for old, new in mapping.items():
                if old in discriminator:
                    discriminator = discriminator.replace(old, new)
            problem = discriminator_problem(
                discriminator,
                normalized_rivals,
                test,
                label=f"{proposal_id} 的 discriminator",
            )
            if problem:
                raise ToolError(problem)
            ref_problems, resolved = references.check(
                item.get("evidence_refs"),
                ledger,
                workspace,
                required=True,
                label=f"{proposal_id} 的 evidence_refs",
            )
            if ref_problems:
                raise ToolError("；".join(ref_problems))
            refs = [entry.ref for entry in resolved]
            created.append(
                Hypothesis(
                    id=hypothesis_id,
                    kind="mechanism",
                    claim=item["claim"].strip(),
                    mechanism=str(item.get("mechanism") or "").strip(),
                    evidence=str(item.get("evidence") or "").strip(),
                    evidence_refs=refs,
                    origin_refs=[report_ref, proposal_id],
                    revision_of=revision_of,
                    created_at=time.time(),
                    test=test,
                    expected=expected,
                    rivals=normalized_rivals,
                    discriminator=discriminator,
                )
            )

        state.hypotheses.extend(created)
        state.version += 1
        auth_id = str(auth_record.get("authorization_id") or "")
        session = arguments.get("session")
        session_id = str(getattr(session, "id", "") or "")
        for item, hypothesis in zip(selected, created):
            workspace.record_adoption(
                hypothesis.id,
                report_ref=report_ref,
                proposal_id=str(item["proposal_id"]).strip(),
                report_id=report.id,
                report_version=report.version,
                content_fingerprint=report.content_fingerprint,
                session_id=session_id,
                authorization_id=auth_id,
                quote=str(item.get("quote") or ""),
                location=str(item.get("location") or ""),
            )
        await asyncio.to_thread(workspace.save)
        opened = sum(1 for item in state.hypotheses if item.is_open())
        lines = [f"从 {report_ref} 正式采纳了 {len(created)} 条提案："]
        for item in created:
            compete = (
                "；竞争：" + "、".join(item.rivals) if item.rivals else ""
            )
            source = item.origin_refs[-1] if item.origin_refs else ""
            revised = f"；修订自 {item.revision_of}" if item.revision_of else ""
            lines.append(
                f"- {item.id}（{source}）：{item.claim}{compete}{revised}"
            )
        lines.append(
            f"报告版本 v{report.version}（指纹 {report.content_fingerprint}），"
            f"授权 {auth_id or '未记录'}。当前有 {opened} 条未结假设。"
        )
        return ToolResult(
            output="\n".join(lines),
            meta={
                "report": report_ref,
                "report_id": report.id,
                "report_version": report.version,
                "content_fingerprint": report.content_fingerprint,
                "authorization_id": auth_id,
                "imported": mapping,
                "open": opened,
            },
        )
