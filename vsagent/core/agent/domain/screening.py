"""筛选策略产物：把调用方显式给出的筛选计划登记成可追溯的一版。

策略以调用方显式给出的 `plan` 为准：`record_screening_plan` 接收明确的
`plan` 对象，以及可选的 `task_id` / `revision`；未给任务号时只使用当前
子任务的运行号或战役号，不拿根会话号冒充一次派发的编号。同一版本、同一内容
只登记一次。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Mapping

from vsagent.core.agent.domain.constants import (
    CANDIDATE_OBJECTIVES,
    LIGAND_SOURCE_KINDS,
    SCREENING_STRATEGIES,
)
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_path
from vsagent.core.paths import config_home
from ..tools import Tool, ToolResult, ToolSpec
from . import products

__all__ = ["RecordScreeningPlanTool", "screening_plan_dir"]

PLAN_FILE = "screening_plan.json"


def screening_plan_dir() -> Path:
    """筛选策略产物的根。测试替换它，避免写用户家目录。"""
    return config_home() / "screening_plans"


def normalize_screening_plan(value: Any) -> dict[str, Any]:
    """校验并归一化一份显式策略；字段含义仍按原产物形状。"""
    if not isinstance(value, Mapping):
        raise ValueError("plan 应当是对象")
    row = dict(value)
    unknown = sorted(set(row) - {
        "primary_strategy",
        "supporting_strategies",
        "ligand_sources",
        "candidate_objectives",
        "strategy_rationale",
        "revision_note",
    })
    if unknown:
        raise ValueError("plan 里有不认识的字段：" + "、".join(unknown))
    out: dict[str, Any] = {}
    primary = str(row.get("primary_strategy") or "").strip()
    if primary:
        if primary not in SCREENING_STRATEGIES:
            raise ValueError(f"不认识的筛选策略：{primary}")
        out["primary_strategy"] = primary

    supporting: list[str] = []
    raw_support = row.get("supporting_strategies") or ()
    if not isinstance(raw_support, (list, tuple)):
        raise ValueError("supporting_strategies 应当是字符串数组")
    for item in raw_support:
        name = str(item).strip()
        if name not in SCREENING_STRATEGIES:
            raise ValueError(f"不认识的辅助策略：{name}")
        if name == primary:
            raise ValueError("辅助策略不能重复主策略")
        if name and name not in supporting:
            supporting.append(name)
    if supporting:
        out["supporting_strategies"] = supporting

    raw_sources = row.get("ligand_sources") or ()
    if not isinstance(raw_sources, (list, tuple)):
        raise ValueError("ligand_sources 应当是数组")
    sources: list[dict[str, Any]] = []
    for index, source in enumerate(raw_sources, start=1):
        if not isinstance(source, Mapping):
            raise ValueError(f"ligand_sources 第 {index} 条应当是对象")
        kind = str(source.get("source") or "").strip()
        if kind not in LIGAND_SOURCE_KINDS:
            raise ValueError(f"不认识的配体来源：{kind}")
        rationale = str(source.get("rationale") or "").strip()
        if not rationale:
            raise ValueError(f"ligand_sources 第 {index} 条缺少选用原因")
        entry: dict[str, Any] = {"source": kind, "rationale": rationale}
        label = str(source.get("label") or "").strip()
        if label:
            entry["label"] = label
        refs = [
            str(item).strip()
            for item in source.get("evidence_refs") or ()
            if str(item).strip()
        ]
        if refs:
            entry["evidence_refs"] = refs
        sources.append(entry)
    if sources:
        out["ligand_sources"] = sources

    objectives: list[str] = []
    for item in row.get("candidate_objectives") or ():
        name = str(item).strip()
        if name not in CANDIDATE_OBJECTIVES:
            raise ValueError(f"不认识的候选目的：{name}")
        if name and name not in objectives:
            objectives.append(name)
    if objectives:
        out["candidate_objectives"] = objectives

    rationale = str(row.get("strategy_rationale") or "").strip()
    if (primary or sources) and not rationale:
        raise ValueError("写了策略或来源就要说明依据：strategy_rationale 不能为空")
    if rationale:
        out["strategy_rationale"] = rationale
    note = str(row.get("revision_note") or "").strip()
    if note:
        out["revision_note"] = note
    return out


def screening_plan_line(plan: Any, limit: int = 160) -> str:
    """把一份策略压成一行，供产物摘要与展示使用。"""
    if not isinstance(plan, Mapping):
        return ""
    strategies = [
        str(plan.get("primary_strategy") or "").strip(),
        *[str(item).strip() for item in plan.get("supporting_strategies") or ()],
    ]
    strategies = [item for item in strategies if item]
    source_labels = []
    for item in plan.get("ligand_sources") or ():
        if not isinstance(item, Mapping):
            continue
        source = str(item.get("label") or item.get("source") or "").strip()
        if source and source not in source_labels:
            source_labels.append(source)
    objectives = [
        str(item).strip()
        for item in plan.get("candidate_objectives") or ()
        if str(item).strip()
    ]
    parts = []
    if strategies:
        parts.append(" + ".join(strategies))
    if source_labels:
        parts.append("来源：" + "、".join(source_labels[:4]))
    if objectives:
        parts.append("目的：" + "、".join(objectives))
    rationale = str(plan.get("strategy_rationale") or "").strip()
    if rationale:
        parts.append("理由：" + rationale)
    return "；".join(parts)[:limit]


class RecordScreeningPlanTool(Tool):
    """把显式给出的筛选计划登记成 artifact。"""

    spec = ToolSpec(
        name="record_screening_plan",
        description=(
            "这一轮定了什么筛选策略？把 plan 登记成产物，让后续候选与报告能追溯到"
            "当时的策略版本。\n"
            "输入：plan（策略、配体来源与候选目的），可选 task_id/revision。\n"
            "输出：一版 screening_plan artifact。\n"
            "边界：只记录，不修改任务状态；plan 为空时失败。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "plan": {
                    "type": "object",
                    "properties": {
                        "primary_strategy": {
                            "type": "string",
                            "enum": list(SCREENING_STRATEGIES),
                        },
                        "supporting_strategies": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": list(SCREENING_STRATEGIES),
                            },
                        },
                        "ligand_sources": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "source": {
                                        "type": "string",
                                        "enum": list(LIGAND_SOURCE_KINDS),
                                    },
                                    "label": {"type": "string"},
                                    "rationale": {"type": "string"},
                                    "evidence_refs": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    },
                                },
                                "required": ["source", "rationale"],
                                "additionalProperties": False,
                            },
                        },
                        "candidate_objectives": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": list(CANDIDATE_OBJECTIVES),
                            },
                        },
                        "strategy_rationale": {"type": "string"},
                        "revision_note": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                "task_id": {"type": "string"},
                "revision": {"type": "integer", "minimum": 0},
            },
            "required": ["plan"],
            "additionalProperties": False,
        },
    )
    session_argument = "session"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output=(
                    "内核装配问题：record_screening_plan 需要一个会话登记表，"
                    "但这次调用没有拿到。"
                ),
                failed=True,
            )
        session = arguments.get("session")
        try:
            plan = normalize_screening_plan(arguments.get("plan"))
        except ValueError as error:
            return ToolResult(output=f"筛选策略不能用：{error}", failed=True)
        if not plan:
            return ToolResult(output="筛选策略是空的，至少写主策略或配体来源。", failed=True)
        task_id = str(
            arguments.get("task_id")
            or getattr(session, "task_id", "")
            or getattr(session, "campaign_id", "")
            or ""
        ).strip()
        if not task_id:
            return ToolResult(
                output=(
                    "当前没有运行编号或战役编号，无法给这版筛选策略归属；"
                    "请显式传 task_id，或先发起一次委派。"
                ),
                failed=True,
            )
        try:
            revision = int(
                arguments.get("revision")
                if arguments.get("revision") is not None
                else getattr(session, "campaign_revision", 0)
                or 0
            )
        except (TypeError, ValueError):
            revision = 0

        previous = ""
        for entry in ledger.find(kind="artifact", include_archived=True):
            meta = entry.meta or {}
            if str(meta.get("kind") or "") != "screening_plan":
                continue
            if str(meta.get("task_id") or "") != task_id:
                continue
            entry_revision = int(meta.get("revision") or 0)
            if entry_revision != revision:
                previous = str(entry.handle)
                continue
            try:
                saved_path = Path(str(entry.path)) / PLAN_FILE
                saved = products.read_json(saved_path)
            except (OSError, ValueError):
                saved = {}
            if isinstance(saved, dict) and saved.get("screening_plan") == plan:
                return ToolResult(
                    output=f"这一版筛选策略已经登记过：{entry.handle}（未重复写盘）。",
                    meta={
                        "handle": str(entry.handle),
                        "kind": "screening_plan",
                        "task_id": task_id,
                        "revision": revision,
                        "previous": str(meta.get("previous") or ""),
                        "reused": True,
                    },
                )
            return ToolResult(
                output=(
                    f"同一任务同一版本已登记不同策略：{entry.handle}。"
                    "请提升 revision 并写明修改原因，不要覆盖同一版。"
                ),
                failed=True,
            )

        params = {
            "task_id": task_id,
            "revision": revision,
            "previous": previous,
            "screening_plan": plan,
        }
        try:
            target, reused = products.content_dir(
                screening_plan_dir(),
                f"{task_id}-plan",
                params,
                (PLAN_FILE, products.PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(output=f"建策略产物目录失败：{error}", failed=True)

        payload = {
            "kind": "screening_plan",
            "schema_version": 1,
            "task_id": task_id,
            "revision": revision,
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
                    f"筛选策略 · {task_id} 第 {revision} 版"
                    f" · {plan.get('primary_strategy') or '未定主策略'}"
                ),
                fingerprint=fingerprint,
                parents=[previous] if previous else [],
                meta={
                    "kind": "screening_plan",
                    "stage": "planning",
                    "tool": "record_screening_plan",
                    "task_id": task_id,
                    "revision": revision,
                    "previous": previous,
                    "primary_strategy": plan.get("primary_strategy") or "",
                    "candidate_objectives": list(plan.get("candidate_objectives") or []),
                    "ligand_sources": [
                        str(source.get("source") or "")
                        for source in plan.get("ligand_sources") or []
                        if isinstance(source, Mapping)
                    ],
                    "file": PLAN_FILE,
                },
            )
            handle = str(new_entry.handle)

        line = screening_plan_line(plan, limit=200)
        lines = [f"筛选策略已登记为 {handle}（{task_id} 第 {revision} 版）。"]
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
                "task_id": task_id,
                "revision": revision,
                "previous": previous,
                "reused": reused,
            },
        )
