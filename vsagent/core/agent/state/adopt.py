from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Mapping

from vsagent.core.agent.research import references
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


class AdoptHypothesisTool(Tool):
    spec = ToolSpec(
        name="adopt_hypothesis",
        description=(
            "机制报告里的提案，要导入哪几条成为正式假设？\n"
            "输入：report 是机制报告 handle，proposals 是提案 ID 数组。\n"
            "输出：新建的 hyp#N 与来源。\n"
            "边界：只导入选中的提案；重复主张、未知提案或证据失效时整批不写。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "report": {"type": "string", "description": "机制报告 handle"},
                "proposals": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要导入的提案 ID",
                },
            },
            "required": ["report", "proposals"],
            "additionalProperties": False,
        },
    )
    task_argument = "state"
    context_argument = "ledger"
    workspace_argument = "workspace"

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
            raise ToolError("report 不能为空：写机制报告 artifact 的 handle。")
        try:
            entry = ledger.get(report_ref)
        except LedgerError as error:
            raise ToolError(str(error)) from error
        if str(entry.meta.get("kind") or "") != "mechanism_report":
            raise ToolError(
                f"{report_ref} 不是机制报告：meta.kind 是 "
                f"{entry.meta.get('kind') or '空'}。"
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
