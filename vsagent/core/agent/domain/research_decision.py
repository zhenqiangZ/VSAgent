"""研究方向决策：把一次方向调整或终止写成可追溯的产物。

假设记录「相信什么」，候选评价记录「这些候选怎么样」，这里记录「接下来往哪走、
为什么停」。三者分开：方向决策不改假设状态，也不替代实验数据回填。

同一个研究家族、同一个问题下按 `previous` 串成一版一版；内容相同不再写第二份，
改路线时旧决策保留。`family_id`、`task_id` 与假设快照由内核从会话与任务状态取，
不收模型给的版本，避免记录与真实状态脱节。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core.agent.research import references
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_path
from vsagent.core.paths import config_home
from ..tools import Tool, ToolResult, ToolSpec
from . import products

__all__ = ["RecordResearchDecisionTool", "research_decisions_dir"]

DECISION_FILE = "research_decision.json"
SCHEMA_VERSION = 1
ITERATIONS = ("deepen", "expand", "revise", "branch", "terminate")
BOTTLENECKS = ("none", "knowledge", "data", "method", "compute", "decision")
STOP_REASONS = ("answered", "blocked", "low_value")
RELATION_KINDS = ("competing",)
MIN_OPTIONS = 2
MAX_OPTIONS = 4
OPTION_FIELDS = {
    "action",
    "reason",
    "expected_value",
    "risk",
    "rejected_because",
    "evidence_refs",
}
RELATION_FIELDS = {"kind", "target", "note"}
COMPARE_KEYS = (
    "question",
    "iteration",
    "bottleneck",
    "options",
    "selected_action",
    "rationale",
    "next_step",
    "stop_reason",
    "revisit_if",
    "evidence_refs",
    "hypothesis_refs",
    "relations",
    "supersedes",
)


def research_decisions_dir() -> Path:
    """决策产物的根。测试替换它，避免写用户家目录。"""
    return config_home() / "research_decisions"


def _extra(raw: Mapping[str, Any], allowed: set[str], label: str) -> str:
    extra = sorted(set(raw) - allowed)
    if not extra:
        return ""
    return (
        f"{label}里有不认识的字段：{'、'.join(extra)}；"
        f"可用字段：{'、'.join(sorted(allowed))}"
    )


def _problems_output(problems: Sequence[str]) -> str:
    return f"研究决策有 {len(problems)} 处问题：{'；'.join(problems)}"


def _text(raw: Any, label: str, *, allow_empty: bool = False) -> tuple[str, str]:
    if raw is None and allow_empty:
        return "", ""
    if not isinstance(raw, str):
        return "", f"{label} 应当是字符串"
    text = raw.strip()
    if not text and not allow_empty:
        return "", f"{label} 不能为空"
    return text, ""


def _text_list(raw: Any, label: str) -> tuple[list[str], str]:
    if raw is None:
        return [], ""
    if not isinstance(raw, list):
        return [], f"{label} 要写成数组"
    out: list[str] = []
    for index, value in enumerate(raw, start=1):
        text, problem = _text(value, f"{label} 第 {index} 条")
        if problem:
            return [], problem
        if text not in out:
            out.append(text)
    return out, ""


def _task_id(session: Any, family_id: str) -> str:
    """本次执行的运行编号；根会话没有运行号时退回家族号。"""
    return (
        str(getattr(session, "task_id", "") or "").strip()
        or str(getattr(session, "campaign_id", "") or "").strip()
        or family_id
        or "manual"
    )

def _decision_entries(
    ledger: SessionLedger, family_id: str, question: str
) -> list[Any]:
    out = []
    for entry in ledger.find(kind="artifact", include_archived=True):
        meta = entry.meta or {}
        if str(meta.get("kind") or "") != "research_decision":
            continue
        if str(meta.get("family_id") or "") != family_id:
            continue
        if str(meta.get("question") or "") != question:
            continue
        out.append(entry)
    return out


def _latest(entries: Sequence[Any]) -> Any:
    if not entries:
        return None
    return max(
        entries,
        key=lambda entry: (
            float(getattr(entry, "created_at", 0.0) or 0.0),
            int(getattr(entry.handle, "seq", 0) or 0),
        ),
    )


def _same_decision(entries: Sequence[Any], core: dict[str, Any]) -> Any:
    for entry in entries:
        path = Path(str(getattr(entry, "path", "") or ""))
        try:
            payload = products.read_json(path / DECISION_FILE)
        except (OSError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        if all(payload.get(key) == core.get(key) for key in COMPARE_KEYS):
            return entry
    return None


def _normalize_options(
    raw: Any,
    ledger: SessionLedger,
    workspace: Any,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(raw, list):
        return [], ["options 要写成数组"]
    if not MIN_OPTIONS <= len(raw) <= MAX_OPTIONS:
        return [], [f"options 要有 {MIN_OPTIONS}–{MAX_OPTIONS} 条"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    actions: set[str] = set()
    for index, item in enumerate(raw, start=1):
        label = f"options 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, OPTION_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        action = str(item.get("action") or "").strip()
        if action not in ITERATIONS:
            problems.append(
                f"{label} 的 action 不合法（{action!r}）；"
                f"可用：{'、'.join(ITERATIONS)}"
            )
            continue
        if action in actions:
            problems.append(f"{label} 的 action 重复：{action}")
            continue
        actions.add(action)
        reason, problem = _text(item.get("reason"), f"{label} 的 reason")
        if problem:
            problems.append(problem)
            continue
        expected_value, problem = _text(
            item.get("expected_value"), f"{label} 的 expected_value", allow_empty=True
        )
        if problem:
            problems.append(problem)
            continue
        risk, problem = _text(item.get("risk"), f"{label} 的 risk", allow_empty=True)
        if problem:
            problems.append(problem)
            continue
        rejected, problem = _text(
            item.get("rejected_because"),
            f"{label} 的 rejected_because",
            allow_empty=True,
        )
        if problem:
            problems.append(problem)
            continue
        ref_problems, resolved = references.check(
            item.get("evidence_refs"),
            ledger,
            workspace,
            required=False,
            label=f"{label} 的 evidence_refs",
        )
        if ref_problems:
            problems.extend(ref_problems)
            continue
        out.append(
            {
                "action": action,
                "reason": reason,
                "expected_value": expected_value,
                "risk": risk,
                "rejected_because": rejected,
                "evidence_refs": [entry.ref for entry in resolved],
            }
        )
    return out, problems


def _normalize_relations(
    raw: Any, state: Any
) -> tuple[list[dict[str, Any]], list[str]]:
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["relations 要写成数组"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(raw, start=1):
        label = f"relations 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, RELATION_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        kind = str(item.get("kind") or "").strip()
        if kind not in RELATION_KINDS:
            problems.append(
                f"{label} 的 kind 只能是 {'、'.join(RELATION_KINDS)}，收到 {kind!r}"
            )
            continue
        target = str(item.get("target") or "").strip()
        if state.find_hypothesis(target) is None:
            problems.append(f"{label} 的 target 不是现有假设：{target}")
            continue
        note, problem = _text(item.get("note"), f"{label} 的 note")
        if problem:
            problems.append(problem)
            continue
        key = (kind, target)
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": kind, "target": target, "note": note})
    return out, problems


class RecordResearchDecisionTool(Tool):
    """把一次研究方向调整或终止登记成 artifact。"""

    spec = ToolSpec(
        name="record_research_decision",
        description=(
            "研究方向为什么调整或停下？登记 iteration、被放弃的选项、瓶颈与下一步，"
            "后续轮次能看出路线为什么变。terminate 还要 stop_reason。"
            "产物不改假设状态；终止分支不等于否证假设；同一内容不重复写盘。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "iteration": {
                    "type": "string",
                    "description": "deepen / expand / revise / branch / terminate",
                },
                "options": {
                    "type": "array",
                    "minItems": MIN_OPTIONS,
                    "maxItems": MAX_OPTIONS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string"},
                            "reason": {"type": "string"},
                            "expected_value": {"type": "string"},
                            "risk": {"type": "string"},
                            "rejected_because": {"type": "string"},
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["action", "reason"],
                        "additionalProperties": False,
                    },
                },
                "selected_action": {"type": "string"},
                "bottleneck": {
                    "type": "string",
                    "description": "none / knowledge / data / method / compute / decision",
                },
                "rationale": {"type": "string"},
                "next_step": {"type": "string"},
                "stop_reason": {
                    "type": "string",
                    "description": "terminate 时 answered / blocked / low_value",
                },
                "revisit_if": {"type": "string"},
                "evidence_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "hypothesis_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "relations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string"},
                            "target": {"type": "string"},
                            "note": {"type": "string"},
                        },
                        "required": ["kind", "target", "note"],
                        "additionalProperties": False,
                    },
                },
                "previous": {"type": "string"},
                "supersedes": {"type": "string"},
            },
            "required": [
                "question",
                "iteration",
                "options",
                "selected_action",
                "bottleneck",
                "rationale",
                "next_step",
            ],
            "additionalProperties": False,
        },
    )
    session_argument = "session"
    context_argument = "ledger"
    workspace_argument = "workspace"
    task_argument = "state"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：record_research_decision 需要一个会话登记表，"
                "但这次调用没有拿到。",
                failed=True,
            )
        session = arguments.get("session")
        if session is None:
            return ToolResult(
                output="内核装配问题：record_research_decision 需要会话，"
                "但这次调用没有拿到。",
                failed=True,
            )
        workspace = arguments.get("workspace")
        if workspace is None:
            return ToolResult(
                output="内核装配问题：record_research_decision 需要科研工作区，"
                "但这次调用没有拿到。",
                failed=True,
            )
        state = arguments.get("state")
        if state is None:
            return ToolResult(
                output="内核装配问题：record_research_decision 需要任务状态，"
                "但这次调用没有拿到。",
                failed=True,
            )

        problems: list[str] = []
        question, problem = _text(arguments.get("question"), "question")
        if problem:
            problems.append(problem)
        iteration = str(arguments.get("iteration") or "").strip()
        if iteration not in ITERATIONS:
            problems.append(
                f"iteration 只能是 {'、'.join(ITERATIONS)}，收到 {iteration!r}"
            )
        selected_action = str(arguments.get("selected_action") or "").strip()
        if selected_action not in ITERATIONS:
            problems.append(
                f"selected_action 只能是 {'、'.join(ITERATIONS)}，"
                f"收到 {selected_action!r}"
            )
        bottleneck = str(arguments.get("bottleneck") or "").strip()
        if bottleneck not in BOTTLENECKS:
            problems.append(
                f"bottleneck 只能是 {'、'.join(BOTTLENECKS)}，收到 {bottleneck!r}"
            )
        rationale, problem = _text(arguments.get("rationale"), "rationale")
        if problem:
            problems.append(problem)
        next_step, problem = _text(arguments.get("next_step"), "next_step")
        if problem:
            problems.append(problem)
        stop_reason, problem = _text(
            arguments.get("stop_reason"), "stop_reason", allow_empty=True
        )
        if problem:
            problems.append(problem)
        revisit_if, problem = _text(
            arguments.get("revisit_if"), "revisit_if", allow_empty=True
        )
        if problem:
            problems.append(problem)

        options, option_problems = _normalize_options(
            arguments.get("options"), ledger, workspace
        )
        problems.extend(option_problems)
        if options:
            selected = [
                item for item in options if not item["rejected_because"]
            ]
            if len(selected) != 1:
                problems.append(
                    "options 里要恰好一条不填 rejected_because，"
                    f"现在有 {len(selected)} 条"
                )
            else:
                chosen = selected[0]["action"]
                if selected_action != chosen:
                    problems.append(
                        f"selected_action 要等于唯一未放弃选项的 action："
                        f"{selected_action!r} 与 {chosen!r} 不一致"
                    )
                if iteration != chosen:
                    problems.append(
                        f"iteration 要等于选中动作：{iteration!r} 与 {chosen!r} 不一致"
                    )

        if iteration == "terminate":
            if stop_reason not in STOP_REASONS:
                problems.append(
                    f"terminate 需要 stop_reason：{'、'.join(STOP_REASONS)}"
                )
            if stop_reason in ("blocked", "low_value") and not revisit_if:
                problems.append(
                    "blocked 与 low_value 终止要写 revisit_if："
                    "什么新证据出现时可以重新考虑"
                )
            if stop_reason == "blocked" and bottleneck == "none":
                problems.append("stop_reason=blocked 时 bottleneck 不能是 none")
        else:
            if stop_reason:
                problems.append("stop_reason 只用于 terminate")
            if revisit_if:
                problems.append("revisit_if 只用于 terminate")

        hypothesis_refs, problem = _text_list(
            arguments.get("hypothesis_refs"), "hypothesis_refs"
        )
        if problem:
            problems.append(problem)
        known = {item.id for item in getattr(state, "hypotheses", [])}
        unknown = [value for value in hypothesis_refs if value not in known]
        if unknown:
            problems.append(f"hypothesis_refs 指向不存在的假设：{'、'.join(unknown)}")

        relations, relation_problems = _normalize_relations(
            arguments.get("relations"), state
        )
        problems.extend(relation_problems)
        ref_problems, resolved = references.check(
            arguments.get("evidence_refs"),
            ledger,
            workspace,
            required=False,
        )
        problems.extend(ref_problems)
        evidence_refs = [entry.ref for entry in resolved]

        if problems:
            return ToolResult(output=_problems_output(problems), failed=True)

        family_id = str(getattr(session, "family_id", "") or "").strip()
        if not family_id:
            family_id = str(getattr(session, "id", "") or "manual")
        task_id = _task_id(session, family_id)
        snapshot = [
            {"id": item.id, "status": item.status}
            for item in getattr(state, "hypotheses", [])
            if item.id in hypothesis_refs
        ]

        core = {
            "question": question,
            "iteration": iteration,
            "bottleneck": bottleneck,
            "options": options,
            "selected_action": selected_action,
            "rationale": rationale,
            "next_step": next_step,
            "stop_reason": stop_reason,
            "revisit_if": revisit_if,
            "evidence_refs": evidence_refs,
            "hypothesis_refs": hypothesis_refs,
            "relations": relations,
            "supersedes": str(arguments.get("supersedes") or "").strip(),
        }

        entries = await asyncio.to_thread(
            _decision_entries, ledger, family_id, question
        )
        supplied_previous = str(arguments.get("previous") or "").strip()
        if supplied_previous and not any(
            str(entry.handle) == supplied_previous for entry in entries
        ):
            return ToolResult(
                output=(
                    f"previous 指向的不是这个家族与问题下的研究决策："
                    f"{supplied_previous}"
                ),
                failed=True,
            )
        supersedes = core["supersedes"]
        if supersedes and not any(
            str(entry.handle) == supersedes for entry in entries
        ):
            return ToolResult(
                output=(
                    f"supersedes 指向的不是这个家族与问题下的研究决策："
                    f"{supersedes}"
                ),
                failed=True,
            )

        same = await asyncio.to_thread(_same_decision, entries, core)
        if same is not None:
            return ToolResult(
                output=f"这次决策已经登记过：{same.handle}（未重复写盘）。",
                meta={
                    "handle": str(same.handle),
                    "kind": "research_decision",
                    "family_id": family_id,
                    "task_id": task_id,
                    "iteration": iteration,
                    "selected_action": selected_action,
                    "reused": True,
                },
            )

        latest = _latest(entries)
        latest_handle = str(latest.handle) if latest is not None else ""
        previous = supplied_previous
        if supplied_previous:
            if latest_handle and supplied_previous != latest_handle:
                return ToolResult(
                    output=(
                        f"previous 要指向最近一份研究决策：{latest_handle}，"
                        f"收到 {supplied_previous}。"
                    ),
                    failed=True,
                )
        else:
            previous = latest_handle

        if supersedes and supersedes == previous:
            return ToolResult(
                output="supersedes 不能与 previous 相同：要替换最近一份，直接接在 previous 后面。",
                failed=True,
            )

        params = {
            "family_id": family_id,
            "task_id": task_id,
            **core,
            "previous": previous,
        }
        try:
            target, reused = await asyncio.to_thread(
                products.content_dir,
                research_decisions_dir(),
                f"{family_id}-decision",
                params,
                (DECISION_FILE, products.PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(output=f"建研究决策产物目录失败：{error}", failed=True)

        payload = {
            "kind": "research_decision",
            "schema_version": SCHEMA_VERSION,
            "family_id": family_id,
            "task_id": task_id,
            **core,
            "previous": previous,
            "hypothesis_snapshot": snapshot,
        }

        def _write_payload() -> None:
            products.write_json_atomic(target / DECISION_FILE, payload)
            products.write_json_atomic(target / products.PARAMS_FILE, params)

        if not reused:
            try:
                await asyncio.to_thread(_write_payload)
            except OSError as error:
                return ToolResult(output=f"写研究决策产物失败：{error}", failed=True)

        fingerprint = await asyncio.to_thread(fingerprint_path, target)
        existing = await asyncio.to_thread(
            ledger.find,
            kind="artifact",
            fingerprint=fingerprint,
            include_archived=True,
        )
        handle = ""
        for entry in existing:
            if str((entry.meta or {}).get("kind") or "") == "research_decision":
                handle = str(entry.handle)
                break
        if not handle:
            new_entry = await asyncio.to_thread(
                ledger.add,
                "artifact",
                path=target,
                summary=f"研究决策 · {iteration} · {question}",
                fingerprint=fingerprint,
                parents=[value for value in (previous, supersedes) if value],
                meta={
                    "kind": "research_decision",
                    "tool": "record_research_decision",
                    "family_id": family_id,
                    "task_id": task_id,
                    "question": question,
                    "iteration": iteration,
                    "selected_action": selected_action,
                    "bottleneck": bottleneck,
                    "stop_reason": stop_reason,
                    "previous": previous,
                    "supersedes": supersedes,
                    "file": DECISION_FILE,
                },
            )
            handle = str(new_entry.handle)

        lines = [
            f"研究决策已登记为 {handle}：{iteration} · {question}",
            f"下一步：{next_step}",
        ]
        if stop_reason:
            lines.append(f"停止原因：{stop_reason}。")
        if previous:
            lines.append(f"上一份：{previous}。")
        lines.append("这次记录只调整方向，不改假设状态，也不替代实验数据回填。")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": handle,
                "kind": "research_decision",
                "family_id": family_id,
                "task_id": task_id,
                "iteration": iteration,
                "selected_action": selected_action,
                "stop_reason": stop_reason,
                "previous": previous,
                "supersedes": supersedes,
                "reused": reused,
                "file": DECISION_FILE,
            },
        )
