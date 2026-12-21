from __future__ import annotations

import asyncio
import csv
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core.agent.research import references
from .constants import CANDIDATE_OBJECTIVES
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_path
from vsagent.core.paths import config_home
from ..tools import Tool, ToolResult, ToolSpec
from . import analysis, chemistry, computation_quality, products

__all__ = [
    "SubmitCandidateEvaluationTool",
    "candidate_evaluations_dir",
    "domain_tools",
]

REPORT_FILE = "candidate_evaluation.json"
SCHEMA_VERSION = 1
DIMENSIONS = (
    "structure_match",
    "interaction",
    "binding_mode",
    "docking_affinity",
    "properties",
    "multi_objective",
    "research_value",
)
STATUSES = computation_quality.STATUSES
PURPOSES = CANDIDATE_OBJECTIVES
TIERS = analysis.TIERS
DECISIONS = ("advance", "supplement", "probe", "select_control", "hold", "exclude")
CONTROL_TYPES = ("positive", "negative", "divergent")
DIRECTIONS = ("higher_better", "lower_better", "qualitative")
MAX_EVALUATIONS = 60
MAX_DECISIONS = 6
MAX_CRITERIA = 6
TOP_RENDERED = 20

DIMENSION_FIELDS = {"available", "usable", "status", "summary", "evidence", "data"}
DECISION_FIELDS = {
    "action",
    "reason",
    "hypothesis_refs",
    "expected_readout",
    "control_type",
    "priority",
}
CRITERION_FIELDS = {"dimension", "direction", "note"}
EVALUATION_FIELDS = {"id", "purpose", "tier", "priority", "dimensions", "decisions"}
TOP_FIELDS = {
    "schema_version",
    "candidates_source",
    "question",
    "criteria",
    "evaluations",
    "sources",
    "next_steps",
    "limitations",
    "name",
}
SOURCE_KEYS = ("admet", "interaction", "binding_mode", "comparison", "pareto", "mechanism")


def candidate_evaluations_dir() -> Path:
    return config_home() / "candidate_evaluations"


def _extra(raw: Mapping[str, Any], allowed: set[str], label: str) -> str:
    extra = sorted(set(raw) - allowed)
    if not extra:
        return ""
    return (
        f"{label}里有不认识的字段：{'、'.join(extra)}；"
        f"可用字段：{'、'.join(sorted(allowed))}"
    )


def _problems_output(problems: Sequence[str]) -> str:
    return f"候选决策报告有 {len(problems)} 处问题：{'；'.join(problems)}"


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


def _int_argument(raw: Any, label: str, *, low: int = 1, high: int = 999) -> tuple[int | None, str]:
    if raw is None:
        return None, ""
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None, f"{label} 应当是整数"
    if not low <= raw <= high:
        return None, f"{label} 要在 {low}–{high} 之间"
    return raw, ""


def _task_id(session: Any) -> str:
    """本次执行的运行编号：子任务号优先，其次战役号；根会话无运行号时留空。"""
    return (
        str(getattr(session, "task_id", "") or "").strip()
        or str(getattr(session, "campaign_id", "") or "").strip()
    )

def _manifest_name(kind: str) -> str:
    return {
        "docking": "manifest.json",
        "affinity": "manifest.json",
        "candidates": analysis.CANDIDATES_FILE,
        "interaction_knowledge": analysis.KNOWLEDGE_FILE,
        "pareto_front": analysis.PARETO_FILE,
        "mechanism_report": "mechanism_report.json",
        "computation_comparison": analysis.COMPARISON_FILE,
        "pose_comparison": analysis.pose_compare.COMPARISON_FILE,
        "pose_comparison_batch": analysis.pose_compare.BATCH_FILE,
    }.get(kind, "")


def _read_json(entry: Any, filename: str) -> dict[str, Any]:
    if not filename:
        return {}
    try:
        payload = products.read_json(Path(str(entry.path)) / filename)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _quality_of(entry: Any) -> tuple[str | None, str]:
    kind = str((entry.meta or {}).get("kind") or "")
    payload = _read_json(entry, _manifest_name(kind))
    quality = payload.get("quality") or (entry.meta or {}).get("quality")
    if isinstance(quality, Mapping) and quality:
        return computation_quality.overall_status(quality), computation_quality.summary(quality)
    return None, "产物没有质量记录，按信息缺口处理，不当作低质量。"


def _source_index(payload: Mapping[str, Any]) -> tuple[dict[str, str], list[str]]:
    """候选表的分数列 → 来源 handle。"""
    handles = [str(value) for value in payload.get("sources") or []]
    directions = payload.get("directions")
    mapping: dict[str, str] = {}
    if isinstance(directions, Mapping) and len(directions) == len(handles):
        mapping = {
            str(label): handles[index] for index, label in enumerate(directions)
        }
    return mapping, handles


def _dimension(
    available: bool,
    usable: bool,
    status: str,
    summary: str,
    evidence: Sequence[str] = (),
    data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "available": available,
        "usable": usable and status != "fail",
        "status": status,
        "summary": summary,
        "evidence": list(dict.fromkeys(str(item) for item in evidence if str(item))),
        "data": dict(data or {}),
    }


def _auto_dimensions(
    row: Mapping[str, Any],
    payload: Mapping[str, Any],
    ledger: SessionLedger,
    *,
    candidates_handle: str,
    sources: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    scores = row.get("scores") or {}
    labels = [str(label) for label in scores]
    mapping, _handles = _source_index(payload)
    evidence = [mapping.get(label, "") for label in labels]
    quality_status: str | None = None
    quality_notes: list[str] = []
    for handle in dict.fromkeys(item for item in evidence if item):
        try:
            status, note = _quality_of(ledger.get(handle))
        except Exception:
            status, note = None, f"{handle} 的产物读不出来。"
        if status is None:
            quality_notes.append(note)
        elif quality_status is None or computation_quality.STATUS_RANK[status] > computation_quality.STATUS_RANK[quality_status]:
            quality_status = status
    status = quality_status or "warn"
    if quality_notes and quality_status is None:
        quality_notes = [quality_notes[0]]
    note = " ".join(quality_notes)

    other_labels = [label for label in labels if label not in {"dock", "affinity"}]
    match = _dimension(
        bool(other_labels),
        bool(other_labels),
        status if other_labels else "ok",
        (
            f"结构匹配列：{'、'.join(other_labels)}。"
            if other_labels
            else "候选表没有结构匹配或相似性分数。"
        )
        + (f" {note}" if note else ""),
        [candidates_handle],
    )
    docking = _dimension(
        any(label in {"dock", "affinity"} for label in labels),
        any(label in {"dock", "affinity"} for label in labels),
        status,
        (
            "对接或亲和力列："
            + "、".join(label for label in labels if label in {"dock", "affinity"})
            + "。"
            if any(label in {"dock", "affinity"} for label in labels)
            else "候选表没有对接或亲和力分数。"
        )
        + (f" {note}" if note else ""),
        evidence,
    )

    candidate_id = str(row.get("id") or "")
    properties = _properties_dimension(
        candidate_id, str(row.get("smiles") or ""), ledger, sources.get("admet")
    )
    interaction = _interaction_dimension(candidate_id, ledger, sources.get("interaction"))
    binding_mode = _binding_mode_dimension(
        candidate_id, ledger, sources.get("binding_mode")
    )
    multi = _pareto_dimension(candidate_id, ledger, sources.get("pareto"))
    research = _research_dimension(
        candidate_id,
        row,
        ledger,
        sources.get("mechanism"),
    )
    return {
        "structure_match": match,
        "interaction": interaction,
        "binding_mode": binding_mode,
        "docking_affinity": docking,
        "properties": properties,
        "multi_objective": multi,
        "research_value": research,
    }


def _properties_dimension(
    candidate_id: str,
    smiles: str,
    ledger: SessionLedger,
    handle: str | None,
) -> dict[str, Any]:
    if not handle:
        return _dimension(False, False, "ok", "未提供 ADMET 产物。")
    entry = ledger.get(handle)
    status, note = _quality_of(entry)
    status = status or "warn"
    manifest = _read_json(entry, "manifest.json")
    try:
        rows = _read_admet_rows(
            Path(str(entry.path)) / str(manifest.get("file") or "admet.csv")
        )
    except (OSError, ValueError, csv.Error) as error:
        return _dimension(
            False,
            False,
            "warn",
            f"ADMET 产物读不出来，按信息缺口处理：{error}",
            [handle],
        )
    id_hits = [item for item in rows if str(item.get("id") or "") == candidate_id]
    matched: list[dict[str, Any]] = []
    how = ""
    if len(id_hits) == 1:
        matched = id_hits
        how = "按分子 id 匹配"
    elif len(id_hits) > 1:
        return _dimension(
            True,
            False,
            status,
            f"ADMET 表里有 {len(id_hits)} 行 id 相同，无法确定用哪一行；没有自动选择。{note}",
            [handle],
        )
    else:
        key = _inchikey(smiles)
        if key:
            key_hits = [item for item in rows if str(item.get("inchikey") or "") == key]
            if len(key_hits) == 1:
                matched = key_hits
                how = "按 InChIKey 匹配"
            elif len(key_hits) > 1:
                return _dimension(
                    True,
                    False,
                    status,
                    f"ADMET 表里有 {len(key_hits)} 行 InChIKey 相同，无法确定用哪一行；没有自动选择。{note}",
                    [handle],
                )
    if not matched:
        return _dimension(
            False,
            False,
            status,
            f"ADMET 产物里没有这个分子（先按 id、再按 InChIKey 查找）。{note}",
            [handle],
        )
    row = matched[0]
    data = {
        key: value
        for key, value in row.items()
        if key not in {"id", "name", "smiles", "input_smiles", "heavy_atoms", "pchembl_value", "source_index"}
        and str(value).strip()
    }
    return _dimension(
        True,
        True,
        status,
        f"{how}；端点 {len(data)} 列。{note}",
        [handle],
        data,
    )


def _read_admet_rows(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8", newline="") as stream:
        return [dict(row) for row in csv.DictReader(stream)]


def _inchikey(smiles: str) -> str:
    if not smiles or not chemistry.chem_available():
        return ""
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return ""
    return str(Chem.MolToInchiKey(mol) or "")


def _interaction_dimension(
    candidate_id: str, ledger: SessionLedger, handle: str | None
) -> dict[str, Any]:
    if not handle:
        return _dimension(False, False, "ok", "未提供相互作用产物。")
    entry = ledger.get(handle)
    status, note = _quality_of(entry)
    status = status or "warn"
    payload = _read_json(entry, analysis.KNOWLEDGE_FILE)
    covered = _interaction_candidates(payload, ledger)
    if candidate_id in covered:
        return _dimension(
            True,
            True,
            status,
            f"相互作用产物覆盖该分子；证据类别：{'、'.join(payload.get('evidence_classes') or []) or '未知'}。{note}",
            [handle],
        )
    return _dimension(
        False,
        False,
        status,
        f"相互作用产物没有覆盖这个分子（覆盖 {len(covered)} 个来源分子）。{note}",
        [handle],
    )


def _interaction_candidates(
    payload: Mapping[str, Any], ledger: SessionLedger
) -> set[str]:
    ids: set[str] = set()
    sources = payload.get("sources") or {}
    for record in sources.get("docking") or []:
        handle = str((record or {}).get("handle") or "")
        if not handle:
            continue
        try:
            entry = ledger.get(handle)
        except Exception:
            continue
        manifest = _read_json(entry, "manifest.json")
        for item in manifest.get("results") or []:
            value = str(item.get("id") or "")
            if value:
                ids.add(value)
    return ids


def _binding_mode_dimension(
    candidate_id: str, ledger: SessionLedger, handle: str | None
) -> dict[str, Any]:
    if not handle:
        return _dimension(False, False, "ok", "未提供构象比较产物。")
    entry = ledger.get(handle)
    status, note = _quality_of(entry)
    status = status or "warn"
    kind = str((entry.meta or {}).get("kind") or "")
    payload = _read_json(entry, _manifest_name(kind))
    if kind == "pose_comparison_batch":
        matches: list[Mapping[str, Any]] = []
        for pair in payload.get("pairs") or []:
            if not isinstance(pair, Mapping):
                continue
            candidate = pair.get("candidate") or {}
            if (
                str(candidate.get("molecule") or "") == candidate_id
                or str(candidate.get("ligand_id") or "") == candidate_id
                or str(pair.get("candidate_label") or "") == candidate_id
            ):
                matches.append(pair)
        if not matches:
            return _dimension(
                False,
                False,
                status,
                (
                    "构象比较产物没有覆盖这个分子"
                    f"（{len(payload.get('pairs') or [])} 对记录）。{note}"
                ),
                [handle],
            )
        summaries = [
            dict(pair.get("summary") or {})
            for pair in matches
            if pair.get("status") == "ok"
        ]
        failed = [pair for pair in matches if pair.get("status") != "ok"]
        comparable_count = sum(1 for item in summaries if item.get("comparable"))
        first = summaries[0] if summaries else {}
        relations = [
            str(
                pair.get("relation")
                or (pair.get("result") or {}).get("relation")
                or ""
            )
            for pair in matches
            if pair.get("relation") or (pair.get("result") or {}).get("relation")
        ]
        data = {
            "artifact": handle,
            "kind": kind,
            "comparable": bool(first.get("comparable")),
            "mode": str(first.get("mode") or ""),
            "relation": relations[0] if relations else None,
            "feature_diffs": {
                "retained": first.get("retained_features"),
                "changed": first.get("changed_features"),
                "missing": first.get("missing_features"),
                "new": first.get("new_features"),
            },
            "pairs": [
                {
                    "reference_label": str(pair.get("reference_label") or ""),
                    "comparable": bool(
                        (pair.get("summary") or {}).get("comparable")
                    ),
                    "mode": str((pair.get("summary") or {}).get("mode") or ""),
                }
                for pair in matches
            ],
        }
        summary = (
            f"批量构象比较覆盖该分子（{len(matches)} 对，可比 {comparable_count} 对"
            + (f"，失败 {len(failed)} 对" if failed else "")
            + f"）；{note}"
        )
        return _dimension(True, True, status, summary, [handle], data)
    candidate = payload.get("candidate") or {}
    candidate_label = str(
        candidate.get("ligand_id") or candidate.get("source_ref") or ""
    )
    if candidate_id not in {candidate_label, str(candidate.get("source_ref") or "")}:
        return _dimension(
            False,
            False,
            status,
            (
                "构象比较产物没有覆盖这个分子"
                f"（记录的是 {candidate_label or '未知分子'}）。{note}"
            ),
            [handle],
        )
    comparability = dict(payload.get("comparability") or {})
    comparable = bool(comparability.get("comparable"))
    mode = str(comparability.get("mode") or "")
    relation = payload.get("relation")
    data = {
        "artifact": handle,
        "kind": kind,
        "comparable": comparable,
        "mode": mode,
        "relation": relation if relation else None,
        "feature_diffs": {
            "retained": payload.get("retained_features"),
            "changed": payload.get("changed_features"),
            "missing": payload.get("missing_features"),
            "new": payload.get("new_features"),
        },
    }
    summary = (
        f"构象比较：{'可比' if comparable else '不可比'}（{mode}），"
        f"关系：{relation or '未记录'}；{note}"
    )
    return _dimension(True, True, status, summary, [handle], data)


def _pareto_dimension(
    candidate_id: str, ledger: SessionLedger, handle: str | None
) -> dict[str, Any]:
    if not handle:
        return _dimension(False, False, "ok", "未提供 Pareto 产物。")
    entry = ledger.get(handle)
    payload = _read_json(entry, analysis.PARETO_FILE)
    front = [str(value) for value in payload.get("front") or []]
    dominated = [str(item.get("id") or "") for item in payload.get("dominated") or []]
    skipped = [str(value) for value in payload.get("skipped") or []]
    if candidate_id in front:
        return _dimension(
            True,
            True,
            "warn",
            "在 Pareto 非支配集里；这只说明没有被全面超过，不等于最终名单。产物没有质量记录，按信息缺口处理。",
            [handle],
        )
    if candidate_id in dominated:
        return _dimension(
            True,
            True,
            "warn",
            "被其他候选支配；仍可有其他用途。产物没有质量记录，按信息缺口处理。",
            [handle],
        )
    if candidate_id in skipped:
        return _dimension(
            True,
            False,
            "warn",
            "缺目标值，没有进入 Pareto 筛选；缺值没有补 0。",
            [handle],
        )
    return _dimension(
        False,
        False,
        "warn",
        "不在 Pareto 来源表的评估范围内。",
        [handle],
    )


def _research_dimension(
    candidate_id: str,
    row: Mapping[str, Any],
    ledger: SessionLedger,
    handle: str | None,
) -> dict[str, Any]:
    if not handle:
        return _dimension(False, False, "ok", "未提供机制报告。")
    entry = ledger.get(handle)
    payload = _read_json(entry, "mechanism_report.json")
    subjects = [
        item
        for item in payload.get("subjects") or []
        if str((item.get("molecule") or {}).get("id") or "") == candidate_id
    ]
    refs = [str(value) for value in row.get("hypothesis_refs") or []]
    if subjects:
        roles = "、".join(str(item.get("role") or "") for item in subjects)
        return _dimension(
            True,
            True,
            "warn",
            f"机制报告登记为 {roles}；提案 {len(payload.get('proposed_hypotheses') or [])} 条。产物没有质量记录，按信息缺口处理。",
            [handle],
        )
    if refs:
        return _dimension(
            True,
            True,
            "warn",
            f"候选表带假设引用：{'、'.join(refs)}；机制报告未把它列为对象。产物没有质量记录，按信息缺口处理。",
            [handle],
        )
    return _dimension(
        False,
        False,
        "warn",
        "机制报告没有覆盖这个分子。",
        [handle],
    )


def _validate_sources(
    raw: Any, ledger: SessionLedger
) -> tuple[dict[str, str], list[Any], list[str]]:
    if raw is None:
        return {}, [], []
    if not isinstance(raw, Mapping):
        return {}, [], ["sources 应当写成对象"]
    problems: list[str] = []
    problem = _extra(raw, set(SOURCE_KEYS), "sources")
    if problem:
        problems.append(problem)
    handles: dict[str, str] = {}
    entries: list[Any] = []
    for key in SOURCE_KEYS:
        value = raw.get(key)
        if value in (None, ""):
            continue
        text, problem = _text(value, f"sources.{key}")
        if problem:
            problems.append(problem)
            continue
        try:
            entry = ledger.get(text)
        except Exception as error:
            problems.append(f"sources.{key}：{error}")
            continue
        kind = str((entry.meta or {}).get("kind") or "")
        expected = {
            "admet": ("ligandset",),
            "interaction": ("interaction_knowledge",),
            "binding_mode": ("pose_comparison", "pose_comparison_batch"),
            "comparison": ("computation_comparison",),
            "pareto": ("pareto_front",),
            "mechanism": ("mechanism_report",),
        }[key]
        if kind not in expected or (
            key == "admet" and str((entry.meta or {}).get("stage") or "") != "admet"
        ):
            problems.append(
                f"sources.{key} 指向 {kind or '未知类型'}，需要 {' 或 '.join(expected)}。"
            )
            continue
        handles[key] = str(entry.handle)
        entries.append(entry)
    return handles, entries, problems


def _evidence(
    raw: Any,
    ledger: SessionLedger,
    workspace: Any,
    label: str,
) -> tuple[list[str], list[str]]:
    problems, resolved = references.check(
        raw, ledger, workspace, required=False, label=label
    )
    return [item.ref for item in resolved], problems


def _normalize_criteria(
    raw: Any,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(raw, list) or not raw:
        return [], ["criteria 要是非空数组"]
    if len(raw) > MAX_CRITERIA:
        return [], [f"criteria 最多 {MAX_CRITERIA} 条"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        label = f"criteria 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, CRITERION_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        dimension = str(item.get("dimension") or "").strip()
        if dimension not in DIMENSIONS:
            problems.append(f"{label} 的 dimension 只能是 {' / '.join(DIMENSIONS)}")
            continue
        if dimension in seen:
            problems.append(f"{label} 的 dimension 重复：{dimension}")
            continue
        seen.add(dimension)
        direction = str(item.get("direction") or "qualitative").strip()
        if direction not in DIRECTIONS:
            problems.append(f"{label} 的 direction 只能是 {' / '.join(DIRECTIONS)}")
            continue
        note, problem = _text(item.get("note"), f"{label} 的 note", allow_empty=True)
        if problem:
            problems.append(problem)
            continue
        out.append({"dimension": dimension, "direction": direction, "note": note})
    return out, problems


def _normalize_decisions(
    raw: Any, state: Any, label: str
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(raw, list) or not raw:
        return [], [f"{label} 的 decisions 要是非空数组"]
    if len(raw) > MAX_DECISIONS:
        return [], [f"{label} 的 decisions 最多 {MAX_DECISIONS} 条"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    for index, item in enumerate(raw, start=1):
        item_label = f"{label} 的 decisions 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{item_label} 应当是对象")
            continue
        problem = _extra(item, DECISION_FIELDS, item_label)
        if problem:
            problems.append(problem)
            continue
        action = str(item.get("action") or "").strip().lower()
        if action not in DECISIONS:
            problems.append(f"{item_label} 的 action 只能是 {' / '.join(DECISIONS)}")
            continue
        reason, problem = _text(item.get("reason"), f"{item_label} 的 reason")
        if problem:
            problems.append(problem)
            continue
        hypothesis_refs, problem = _text_list(
            item.get("hypothesis_refs"), f"{item_label} 的 hypothesis_refs"
        )
        if problem:
            problems.append(problem)
            continue
        for value in hypothesis_refs:
            if getattr(state, "find_hypothesis", lambda _value: None)(value) is None:
                problems.append(f"{item_label} 的 hypothesis_refs 找不到：{value}")
        readout, problem = _text(
            item.get("expected_readout"),
            f"{item_label} 的 expected_readout",
            allow_empty=True,
        )
        if problem:
            problems.append(problem)
            continue
        control = str(item.get("control_type") or "").strip().lower()
        if control and control not in CONTROL_TYPES:
            problems.append(
                f"{item_label} 的 control_type 只能是 {' / '.join(CONTROL_TYPES)}"
            )
            continue
        priority, problem = _int_argument(
            item.get("priority"), f"{item_label} 的 priority"
        )
        if problem:
            problems.append(problem)
            continue
        if action == "probe" and (not hypothesis_refs or not readout):
            problems.append(
                f"{item_label}：probe 必须带 hypothesis_refs 与 expected_readout。"
            )
        if action == "select_control" and not control:
            problems.append(f"{item_label}：select_control 必须带 control_type。")
        out.append(
            {
                "action": action,
                "reason": reason,
                "hypothesis_refs": hypothesis_refs,
                "expected_readout": readout,
                "control_type": control,
                "priority": priority,
            }
        )
    return out, problems


def _normalize_dimensions(
    raw: Any,
    auto: Mapping[str, dict[str, Any]],
    ledger: SessionLedger,
    workspace: Any,
    label: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    if raw is None:
        return dict(auto), []
    if not isinstance(raw, Mapping):
        return {}, [f"{label} 的 dimensions 应当写成对象"]
    problems: list[str] = []
    problem = _extra(raw, set(DIMENSIONS), f"{label} 的 dimensions")
    if problem:
        problems.append(problem)
    out: dict[str, dict[str, Any]] = {}
    for dimension in DIMENSIONS:
        value = raw.get(dimension)
        if value is None:
            out[dimension] = dict(auto[dimension])
            continue
        item_label = f"{label} 的 {dimension}"
        if not isinstance(value, Mapping):
            problems.append(f"{item_label} 应当是对象")
            continue
        problem = _extra(value, DIMENSION_FIELDS, item_label)
        if problem:
            problems.append(problem)
            continue
        for key in ("available", "usable"):
            if not isinstance(value.get(key), bool):
                problems.append(f"{item_label} 的 {key} 应当是布尔值")
        status = str(value.get("status") or "").strip().lower()
        if status not in STATUSES:
            problems.append(f"{item_label} 的 status 只能是 {' / '.join(STATUSES)}")
        summary, problem = _text(value.get("summary"), f"{item_label} 的 summary")
        if problem:
            problems.append(problem)
        evidence, section = _evidence(
            value.get("evidence") or [], ledger, workspace, f"{item_label} 的 evidence"
        )
        problems.extend(section)
        data = value.get("data")
        if data is not None and not isinstance(data, Mapping):
            problems.append(f"{item_label} 的 data 应当是对象")
            data = {}
        out[dimension] = _dimension(
            bool(value.get("available")),
            bool(value.get("usable")),
            status,
            summary,
            evidence,
            data,
        )
    return out, problems


def _normalize_evaluations(
    raw: Any,
    rows: Mapping[str, Mapping[str, Any]],
    payload: Mapping[str, Any],
    ledger: SessionLedger,
    workspace: Any,
    state: Any,
    candidates_handle: str,
    sources: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(raw, list) or not raw:
        return [], ["evaluations 要是非空数组"]
    if len(raw) > MAX_EVALUATIONS:
        return [], [f"evaluations 最多 {MAX_EVALUATIONS} 条"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        label = f"evaluations 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, EVALUATION_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        candidate_id = str(item.get("id") or "").strip()
        if candidate_id not in rows:
            problems.append(f"{label} 的 id 不在候选表里：{candidate_id!r}")
            continue
        if candidate_id in seen:
            problems.append(f"{label} 的 id 重复：{candidate_id}")
            continue
        seen.add(candidate_id)
        row = rows[candidate_id]
        purpose, problem = _text_list(item.get("purpose"), f"{label} 的 purpose")
        if problem:
            problems.append(problem)
            continue
        if purpose is None or (isinstance(item.get("purpose"), list) and not item.get("purpose")):
            purpose = [str(value) for value in row.get("purpose") or []]
        for value in purpose:
            if value not in PURPOSES:
                problems.append(f"{label} 的 purpose 不认识：{value}")
        tier = str(item.get("tier") or row.get("tier") or "").strip().lower()
        if tier not in TIERS:
            problems.append(f"{label} 的 tier 只能是 {' / '.join(TIERS)}")
        priority, problem = _int_argument(item.get("priority"), f"{label} 的 priority")
        if problem:
            problems.append(problem)
        auto = _auto_dimensions(
            row,
            payload,
            ledger,
            candidates_handle=candidates_handle,
            sources=sources,
        )
        dimensions, section = _normalize_dimensions(
            item.get("dimensions"), auto, ledger, workspace, label
        )
        problems.extend(section)
        decisions, section = _normalize_decisions(
            item.get("decisions"), state, label
        )
        problems.extend(section)
        out.append(
            {
                "id": candidate_id,
                "name": str(row.get("name") or ""),
                "purpose": purpose,
                "tier": tier,
                "priority": priority,
                "dimensions": dimensions,
                "recommended_decisions": decisions,
            }
        )
    return out, problems


def _relation_source(entry: Any) -> Any:
    kind = str((entry.meta or {}).get("kind") or "")
    manifest = _read_json(entry, _manifest_name(kind))
    return analysis._ComparisonSource(
        handle=str(entry.handle),
        kind=kind,
        higher_is_better=None,
        records=(),
        protocol=dict(manifest.get("protocol") or {}),
        provenance=dict(manifest.get("provenance") or {}),
        quality=dict(manifest.get("quality") or {}),
        receptors=(),
    )


def _relation_pair(left: Any, right: Any) -> dict[str, Any]:
    relation = analysis._source_relation(_relation_source(left), _relation_source(right))
    relation["independent"] = relation["primary"] == "independent_method"
    return relation


def _relations(
    ledger: SessionLedger,
    candidate_payload: Mapping[str, Any],
    sources: Mapping[str, str],
    comparison_payload: Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], str, list[str]]:
    if comparison_payload is not None:
        pairs: list[dict[str, Any]] = []
        gaps: list[str] = []
        for item in comparison_payload.get("relations") or []:
            if not isinstance(item, Mapping):
                continue
            primary = str(item.get("primary") or "unknown")
            pairs.append(
                {
                    "left": str(item.get("left") or ""),
                    "right": str(item.get("right") or ""),
                    "left_kind": str(item.get("left_kind") or ""),
                    "right_kind": str(item.get("right_kind") or ""),
                    "relations": list(item.get("relations") or []),
                    "primary": primary,
                    "independent": primary == "independent_method",
                }
            )
        for value in comparison_payload.get("information_gaps") or []:
            gaps.append(str(value))
        return pairs, "compare_computations", gaps

    handles: list[str] = []
    for value in candidate_payload.get("sources") or []:
        text = str(value)
        if text and text not in handles:
            handles.append(text)
    for value in sources.values():
        if value and value not in handles:
            handles.append(value)
    pairs = []
    gaps: list[str] = []
    entries = []
    for handle in handles:
        try:
            entries.append(ledger.get(handle))
        except Exception as error:
            gaps.append(f"{handle} 读不出来：{error}")
    for left in range(len(entries)):
        for right in range(left + 1, len(entries)):
            item = _relation_pair(entries[left], entries[right])
            pairs.append(item)
            if item["primary"] == "unknown":
                gaps.append(
                    f"{item['left']} 与 {item['right']} 的来源关系无法判断，不能当作独立来源。"
                )
    return pairs, "manifest", gaps


class SubmitCandidateEvaluationTool(Tool):
    """把候选表、ADMET、相互作用、Pareto 与机制报告整理成候选决策报告。"""

    spec = ToolSpec(
        name="submit_candidate_evaluation",
        description=(
            "已有候选结果怎么整理成一份能支持研究决策的报告？\n"
            "输入：candidates_source 填候选表 handle；criteria 写评价维度与方向；"
            "evaluations 逐候选写用途、档位、各维度评价与建议动作。"
            "sources 可选，分别填 ADMET、相互作用、构象比较、计算比较、Pareto 与机制报告产物。\n"
            "输出：candidate_evaluation 产物，完整记录写入 artifact，返回摘要。\n"
            "边界：只读取并校验已有产物，不重新计算评分，不生成综合分。"
            "某一维度质量 fail 只让该维度不可用，不自动排除候选；缺少维度写信息缺口，"
            "不当成负面证据，也不补零。建议排除必须写理由；建议探针必须带假设与预期读出。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "candidates_source": {
                    "type": "string",
                    "description": "候选表 artifact handle，例如 artifact#7",
                },
                "question": {
                    "type": "string",
                    "description": "这批候选要回答的研究问题",
                },
                "criteria": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_CRITERIA,
                    "items": {
                        "type": "object",
                        "properties": {
                            "dimension": {"type": "string", "enum": list(DIMENSIONS)},
                            "direction": {"type": "string", "enum": list(DIRECTIONS)},
                            "note": {"type": "string"},
                        },
                        "required": ["dimension", "direction"],
                        "additionalProperties": False,
                    },
                    "description": "评价维度与方向；direction 默认 qualitative",
                },
                "evaluations": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_EVALUATIONS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "候选表里的分子 id"},
                            "purpose": {
                                "type": "array",
                                "items": {"type": "string", "enum": list(PURPOSES)},
                                "description": "用途；省略时沿用候选表",
                            },
                            "tier": {"type": "string", "enum": list(TIERS)},
                            "priority": {"type": "integer", "minimum": 1},
                            "dimensions": {
                                "type": "object",
                                "description": "省略的维度由候选表与来源产物自动补",
                                "additionalProperties": {
                                    "type": "object",
                                    "properties": {
                                        "available": {"type": "boolean"},
                                        "usable": {"type": "boolean"},
                                        "status": {"type": "string", "enum": list(STATUSES)},
                                        "summary": {"type": "string"},
                                        "evidence": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "data": {"type": "object"},
                                    },
                                    "required": ["available", "usable", "status", "summary"],
                                    "additionalProperties": False,
                                },
                            },
                            "decisions": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": MAX_DECISIONS,
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "action": {"type": "string", "enum": list(DECISIONS)},
                                        "reason": {"type": "string"},
                                        "hypothesis_refs": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "expected_readout": {"type": "string"},
                                        "control_type": {
                                            "type": "string",
                                            "enum": list(CONTROL_TYPES),
                                        },
                                        "priority": {"type": "integer", "minimum": 1},
                                    },
                                    "required": ["action", "reason"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["id", "tier", "decisions"],
                        "additionalProperties": False,
                    },
                },
                "sources": {
                    "type": "object",
                    "properties": {
                        "admet": {"type": "string"},
                        "interaction": {"type": "string"},
                        "binding_mode": {"type": "string"},
                        "comparison": {"type": "string"},
                        "pareto": {"type": "string"},
                        "mechanism": {"type": "string"},
                    },
                    "additionalProperties": False,
                    "description": "可选的补充产物 handle",
                },
                "next_steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "下一步实验或计算建议",
                },
                "limitations": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "方法与数据局限",
                },
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
            },
            "required": ["candidates_source", "question", "criteria", "evaluations"],
            "additionalProperties": False,
        },
    )
    primary_argument = "candidates_source"
    context_argument = "ledger"
    task_argument = "state"
    workspace_argument = "workspace"
    session_argument = "session"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：submit_candidate_evaluation 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        workspace = arguments.get("workspace")
        if workspace is None:
            return ToolResult(
                output="内核装配问题：submit_candidate_evaluation 需要科研工作区，但这次调用没有拿到。",
                failed=True,
            )
        state = arguments.get("state")
        if state is None:
            return ToolResult(
                output="内核装配问题：submit_candidate_evaluation 需要任务状态，但这次调用没有拿到。",
                failed=True,
            )
        session = arguments.get("session")
        if session is None:
            return ToolResult(
                output="内核装配问题：submit_candidate_evaluation 需要当前会话，但这次调用没有拿到。",
                failed=True,
            )

        problems: list[str] = []
        problem = _extra(
            arguments,
            TOP_FIELDS | {"ledger", "state", "workspace", "session"},
            "候选决策报告",
        )
        if problem:
            problems.append(problem)
        if arguments.get("schema_version") not in (None, SCHEMA_VERSION):
            problems.append(f"schema_version 只能是 {SCHEMA_VERSION}。")
        question, problem = _text(arguments.get("question"), "question")
        if problem:
            problems.append(problem)

        raw_source = str(arguments.get("candidates_source") or "").strip()
        if not raw_source:
            problems.append("candidates_source 不能为空。")
            candidates_entry = None
            candidate_payload: dict[str, Any] = {}
        else:
            try:
                candidates_entry = ledger.get(raw_source)
            except Exception as error:
                problems.append(f"candidates_source：{error}")
                candidates_entry = None
                candidate_payload = {}
            else:
                kind = str((candidates_entry.meta or {}).get("kind") or "")
                if kind != "candidates":
                    problems.append(
                        f"candidates_source 指向 {kind or '未知类型'}，需要候选表（kind=candidates）。"
                    )
                try:
                    candidate_payload = analysis.read_candidates(
                        Path(str(candidates_entry.path))
                    )
                except Exception as error:
                    problems.append(f"候选表读不出来：{error}")
                    candidate_payload = {}

        criteria, section = _normalize_criteria(arguments.get("criteria"))
        problems.extend(section)
        sources, source_entries, section = _validate_sources(
            arguments.get("sources"), ledger
        )
        problems.extend(section)

        rows = {
            str(item.get("id") or ""): item
            for item in candidate_payload.get("rows") or []
            if isinstance(item, Mapping) and str(item.get("id") or "")
        }
        evaluations: list[dict[str, Any]] = []
        if candidates_entry is not None and candidate_payload:
            evaluations, section = _normalize_evaluations(
                arguments.get("evaluations"),
                rows,
                candidate_payload,
                ledger,
                workspace,
                state,
                str(candidates_entry.handle),
                sources,
            )
            problems.extend(section)
        next_steps, section = _text_list(arguments.get("next_steps"), "next_steps")
        problems.extend(section)
        if not next_steps and not section:
            problems.append("next_steps 至少写一条：报告要回答下一步做什么实验。")
        limitations, section = _text_list(arguments.get("limitations"), "limitations")
        problems.extend(section)
        if problems:
            return ToolResult(output=_problems_output(problems), failed=True)

        comparison_payload = None
        if sources.get("comparison"):
            comparison_payload = _read_json(
                ledger.get(sources["comparison"]), analysis.COMPARISON_FILE
            )
        relations, origin, relation_gaps = _relations(
            ledger, candidate_payload, sources, comparison_payload
        )
        gaps = list(dict.fromkeys(relation_gaps + list(limitations)))

        task_id = _task_id(session)
        decision_counts = {name: 0 for name in DECISIONS}
        dimension_status = {name: {status: 0 for status in STATUSES} for name in DIMENSIONS}
        for item in evaluations:
            for decision in item["recommended_decisions"]:
                decision_counts[decision["action"]] += 1
            for name, value in item["dimensions"].items():
                dimension_status[name][value["status"]] += 1

        report = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "question": question,
            "candidates_source": str(candidates_entry.handle),
            "sources": dict(sources),
            "criteria": criteria,
            "evaluations": evaluations,
            "source_relations": {
                "origin": origin,
                "pairs": relations,
            },
            "next_steps": next_steps,
            "limitations": gaps,
            "summary": {
                "candidate_count": len(evaluations),
                "decision_counts": decision_counts,
                "dimension_status": dimension_status,
            },
        }
        params = {**report, "schema_version": SCHEMA_VERSION}
        stem = str(arguments.get("name") or f"{task_id}-evaluation")
        try:
            target, reused = products.content_dir(
                candidate_evaluations_dir(),
                stem,
                params,
                (REPORT_FILE, products.PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(
                output=f"候选决策报告目录失败（{type(error).__name__}：{error}）",
                failed=True,
            )
        if not reused:
            try:
                products.write_json_atomic(target / REPORT_FILE, report)
                products.write_json_atomic(target / products.PARAMS_FILE, params)
            except OSError as error:
                return ToolResult(
                    output=f"写候选决策报告失败（{type(error).__name__}：{error}）",
                    failed=True,
                )

        fingerprint = fingerprint_path(target)
        existing = ledger.find(
            kind="artifact", fingerprint=fingerprint, include_archived=True
        )
        entry = next(
            (
                item
                for item in existing
                if str(item.meta.get("kind") or "") == "candidate_evaluation"
            ),
            None,
        )
        parents = [str(candidates_entry.handle)] + [
            str(item.handle) for item in source_entries
        ]
        if entry is None:
            entry = ledger.add(
                "artifact",
                path=target,
                summary=(
                    f"候选决策报告 · {len(evaluations)} 个候选"
                    f" · advance {decision_counts['advance']}"
                ),
                fingerprint=fingerprint,
                parents=parents,
                meta={
                    "kind": "candidate_evaluation",
                    "stage": "evaluation",
                    "tool": "submit_candidate_evaluation",
                    "task_id": task_id,
                    "question": question,
                    "candidates_source": str(candidates_entry.handle),
                    "candidate_ids": [item["id"] for item in evaluations],
                    "decision_counts": decision_counts,
                    "dimension_status": dimension_status,
                    "relation_origin": origin,
                    "sources": dict(sources),
                    "file": REPORT_FILE,
                },
                link_current_receptor=False,
            )
        handle = str(entry.handle)
        return ToolResult(
            output=_render(
                handle=handle,
                evaluations=evaluations,
                decision_counts=decision_counts,
                relations=relations,
                relation_origin=origin,
                gaps=gaps,
                next_steps=next_steps,
                target=target,
                reused=reused,
            ),
            meta={
                "handle": handle,
                "kind": "candidate_evaluation",
                "candidate_count": len(evaluations),
                "decision_counts": decision_counts,
                "relation_origin": origin,
                "reused": reused,
            },
        )


def _render(
    *,
    handle: str,
    evaluations: Sequence[Mapping[str, Any]],
    decision_counts: Mapping[str, int],
    relations: Sequence[Mapping[str, Any]],
    relation_origin: str,
    gaps: Sequence[str],
    next_steps: Sequence[str],
    target: Path,
    reused: bool,
) -> str:
    lines = [
        (
            f"登记表里已有同一份候选决策报告：{handle}（未重算）。"
            if reused
            else f"候选决策报告已登记为 {handle}。"
        ),
        f"覆盖 {len(evaluations)} 个候选；建议动作："
        + "、".join(f"{name} {count}" for name, count in decision_counts.items() if count),
    ]
    for item in evaluations[:TOP_RENDERED]:
        actions = "；".join(
            decision["action"] + f"（{decision['reason']}）"
            for decision in item["recommended_decisions"]
        )
        failed = [
            name
            for name, value in item["dimensions"].items()
            if value["status"] == "fail"
        ]
        lines.append(
            f"  · {item['id']} · {item['tier']}"
            + (f" · {'/'.join(item['purpose'])}" if item["purpose"] else "")
            + f" → {actions}"
            + (f"；维度 fail：{'、'.join(failed)}" if failed else "")
        )
        binding = item["dimensions"].get("binding_mode") or {}
        if binding.get("available"):
            lines.append(f"      结合模式：{binding.get('summary')}")
    if len(evaluations) > TOP_RENDERED:
        lines.append(
            f"  还有 {len(evaluations) - TOP_RENDERED} 个候选没列出来，"
            f"完整记录见 {target / REPORT_FILE}。"
        )
    independent = [item for item in relations if item.get("independent")]
    lines.append(
        f"来源关系：{relation_origin}，{len(relations)} 对，独立方法 {len(independent)} 对。"
    )
    if gaps:
        lines.append("信息缺口：")
        lines.extend(f"  · {value}" for value in gaps[:10])
        if len(gaps) > 10:
            lines.append(f"  还有 {len(gaps) - 10} 条，完整记录见 {REPORT_FILE}。")
    if next_steps:
        lines.append("下一步：")
        lines.extend(f"  · {value}" for value in next_steps[:10])
    lines.append(f"产物目录：{target}")
    lines.append("档位与建议动作分开看：档位低不等于排除，维度 fail 也不自动排除候选。")
    return "\n".join(lines)


def domain_tools() -> list[Tool]:
    return [SubmitCandidateEvaluationTool()]


if __name__ == "__main__":
    from debug_tools import main

    main(__name__, domain_tools())
