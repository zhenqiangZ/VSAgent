"""筛选策略产物：把当前任务规格里的筛选计划登记成可追溯的一版。

策略本身由主控决定，写在 `TaskSpec.screening_plan` 里；这里只负责在派发确认后
把那一版原样落盘。分成两处是因为合同是决策入口，产物是审计入口：只改策略不派发
时合同已经变了，但还没有一轮执行需要被这版策略约束。

同一任务的不同版本各留一份，`parent` 指向上一个版本。策略变化必须有
`revision_note`，那条注释也随产物一起留下，回看时能知道为什么换。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from vsagent.core.agent.roles.contracts import TaskSpec
from vsagent.core.agent.roles.contracts.base import ContractError
from vsagent.core.agent.roles.contracts.task import screening_plan_line
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_path
from vsagent.core.paths import config_home
from ..tools import Tool, ToolResult, ToolSpec
from . import products

__all__ = ["RecordScreeningPlanTool", "screening_plan_dir"]

PLAN_FILE = "screening_plan.json"


def screening_plan_dir() -> Path:
    """筛选策略产物的根。测试替换它，避免写用户家目录。"""
    return config_home() / "screening_plans"


class RecordScreeningPlanTool(Tool):
    """把当前任务规格里的筛选计划登记成 artifact。"""

    spec = ToolSpec(
        name="record_screening_plan",
        description=(
            "这一轮定了什么筛选策略？把任务规格里的 screening_plan 登记成产物，"
            "让后续候选与报告能追溯到当时的策略版本。\n"
            "输入：无；读取当前任务规格，要求 screening_plan 非空。\n"
            "输出：一版 screening_plan artifact，带任务号、版本号、策略、配体来源与候选目的。\n"
            "边界：只记录，不修改任务规格；策略为空时失败，先去 task_patch 写清策略。"
        ),
        parameters={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    )
    session_argument = "session"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：record_screening_plan 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        session = arguments.get("session")
        raw = getattr(session, "task_spec", None)
        if not isinstance(raw, dict) or not raw:
            return ToolResult(
                output="当前会话没有任务规格，不能登记筛选策略。先 route_intent 再派发。",
                failed=True,
            )
        try:
            spec = TaskSpec.from_dict(raw)
        except ContractError as error:
            return ToolResult(output=f"当前任务规格读不出来：{error}", failed=True)
        plan = spec.screening_plan
        if not plan:
            return ToolResult(
                output=(
                    "当前任务规格里没有 screening_plan。先派发时用 "
                    "task_patch.set_screening_plan 写清策略、来源与候选目的，再登记。"
                ),
                failed=True,
            )

        previous = ""
        for entry in ledger.find(kind="artifact", include_archived=True):
            meta = entry.meta or {}
            if str(meta.get("kind") or "") != "screening_plan":
                continue
            if str(meta.get("task_id") or "") != spec.task_id:
                continue
            if int(meta.get("revision") or 0) == spec.revision:
                try:
                    saved = products.read_json(Path(str(entry.path)) / PLAN_FILE)
                except (OSError, ValueError):
                    saved = {}
                if isinstance(saved, dict) and saved.get("screening_plan") == plan:
                    return ToolResult(
                        output=f"这一版筛选策略已经登记过：{entry.handle}（未重复写盘）。",
                        meta={
                            "handle": str(entry.handle),
                            "kind": "screening_plan",
                            "task_id": spec.task_id,
                            "revision": spec.revision,
                            "previous": str(meta.get("previous") or ""),
                            "reused": True,
                        },
                    )
            previous = str(entry.handle)

        params = {
            "task_id": spec.task_id,
            "revision": spec.revision,
            "previous": previous,
            "screening_plan": plan,
        }
        try:
            target, reused = products.content_dir(
                screening_plan_dir(),
                f"{spec.task_id}-plan",
                params,
                (PLAN_FILE, products.PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(output=f"建策略产物目录失败：{error}", failed=True)

        payload = {
            "kind": "screening_plan",
            "schema_version": 1,
            "task_id": spec.task_id,
            "revision": spec.revision,
            "previous": previous,
            "screening_plan": plan,
        }
        if not reused:
            try:
                products.write_json_atomic(target / PLAN_FILE, payload)
                products.write_json_atomic(target / products.PARAMS_FILE, params)
            except OSError as error:
                return ToolResult(output=f"写策略产物失败：{error}", failed=True)

        fingerprint = fingerprint_path(target)
        existing = ledger.find(kind="artifact", fingerprint=fingerprint, include_archived=True)
        handle = ""
        for entry in existing:
            if str((entry.meta or {}).get("kind") or "") == "screening_plan":
                handle = str(entry.handle)
                break
        if not handle:
            new_entry = ledger.add(
                "artifact",
                path=target,
                summary=(
                    f"筛选策略 · {spec.task_id} 第 {spec.revision} 版"
                    f" · {plan.get('primary_strategy') or '未定主策略'}"
                ),
                fingerprint=fingerprint,
                parents=[previous] if previous else [],
                meta={
                    "kind": "screening_plan",
                    "stage": "planning",
                    "tool": "record_screening_plan",
                    "task_id": spec.task_id,
                    "revision": spec.revision,
                    "previous": previous,
                    "primary_strategy": plan.get("primary_strategy") or "",
                    "candidate_objectives": list(plan.get("candidate_objectives") or []),
                    "ligand_sources": [
                        str(source.get("source") or "")
                        for source in plan.get("ligand_sources") or []
                    ],
                    "file": PLAN_FILE,
                },
            )
            handle = str(new_entry.handle)

        line = screening_plan_line(plan, limit=200)
        lines = [
            f"筛选策略已登记为 {handle}（{spec.task_id} 第 {spec.revision} 版）。"
        ]
        if line:
            lines.append(line)
        if previous:
            lines.append(f"上一版：{previous}。")
        lines.append("这一版只记录当前策略；后续改动策略要再登记一次，并写明修改原因。")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": handle,
                "kind": "screening_plan",
                "task_id": spec.task_id,
                "revision": spec.revision,
                "previous": previous,
                "reused": reused,
            },
        )
