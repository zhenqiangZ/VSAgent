from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core.agent.research.evidence_registry import check_class
from vsagent.core.agent.research.research_objects import (
    KINDS,
    ObjectError,
    make_id,
    split_id,
)
from vsagent.core.agent.state.ledger import (
    LedgerError,
    SessionLedger,
    fingerprint_path,
)
from vsagent.core.paths import config_home
from ..tools import Tool, ToolResult, ToolSpec
from . import products, uniprot
from .pocket_intel import MAX_KEY_RESIDUES

__all__ = ["SubmitDossierTool", "domain_tools"]

DOSSIER_FILE = "dossier.json"
SCOPE_LEVELS = ("target", "pocket")
CONFIDENCE_LEVELS = ("high", "medium", "low")
POCKET_SUPPORT = frozenset(
    {"experimental_structure", "database", "literature", "user_data"}
)
RESIDUE_PATTERN = re.compile(r"^[A-Z][0-9]+[A-Z]?$")
EXTERNAL_REF_PATTERNS = {
    "pdb": re.compile(r"^[0-9][0-9A-Za-z]{3}$"),
    "chembl": re.compile(r"^CHEMBL[0-9]+$", re.IGNORECASE),
    "doi": re.compile(r"^10\.[0-9]{4,9}/\S+$"),
    "pmid": re.compile(r"^[0-9]+$"),
}

TOP_FIELDS = {
    "schema_version",
    "question",
    "pocket_overview",
    "scope",
    "targets",
    "pockets",
    "prior_pockets",
    "ligands",
    "ligand_space",
    "binding_notes",
    "conclusions",
    "evidence_refs",
    "limitations",
    "unresolved_questions",
}
TARGET_FIELDS = {"ref", "uniprot", "name", "role", "evidence_class", "note"}
POCKET_FIELDS = {"ref", "artifact_ref", "evidence_class", "note"}
PRIOR_POCKET_FIELDS = {
    "name",
    "confidence",
    "structural_basis",
    "group_preference",
    "key_residues",
    "overview",
    "other_information",
    "artifact_ref",
    "evidence_class",
}
LIGAND_FIELDS = {"ref", "pocket_ref", "evidence_class", "note"}
LIGAND_SPACE_FIELDS = {
    "candidate_space",
    "evidence_refs",
    "rationale",
    "limitations",
    "suggested_strategy",
}
BINDING_NOTE_FIELDS = {
    "pocket_ref",
    "ligand_ref",
    "evidence_class",
    "note",
    "refs",
}


def dossier_dir() -> Path:
    return config_home() / "research_dossiers"


def _extra(raw: Mapping[str, Any], allowed: set[str], label: str) -> str:
    extra = sorted(set(raw) - allowed)
    if not extra:
        return ""
    return (
        f"{label}里有不认识的字段：{'、'.join(extra)}；"
        f"可用字段：{'、'.join(sorted(allowed))}"
    )


def _problems_output(problems: Sequence[str]) -> str:
    return f"档案参数有 {len(problems)} 处问题：{'；'.join(problems)}"


def _text(raw: Any, label: str, *, allow_empty: bool = False) -> tuple[str, str]:
    if not isinstance(raw, str):
        return "", f"{label} 应当是字符串"
    text = raw.strip()
    if not text and not allow_empty:
        return "", f"{label} 不能为空"
    return text, ""


def _text_list(raw: Any, label: str) -> tuple[list[str], str]:
    if not isinstance(raw, list):
        return [], f"{label} 应当是字符串数组"
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return [], f"{label} 里每一项都要是非空字符串"
        out.append(item.strip())
    return out, ""


def _workspace_object(workspace: Any, value: str, kind: str, label: str) -> tuple[Any, str]:
    obj = workspace.get(value)
    if obj is None:
        return None, f"{label}指向的对象不在工作区里：{value}"
    if getattr(obj, "kind", "") != kind:
        return None, f"{label}应当是 {kind} 对象，{value} 是 {getattr(obj, 'kind', '未知')}"
    if getattr(obj, "status", "active") != "active":
        return None, f"{label}指向的对象已经停用：{value}"
    return obj, ""


def _artifact(ledger: SessionLedger, value: str, kind: str, label: str) -> tuple[Any, str]:
    try:
        entry = ledger.get(value)
    except LedgerError as error:
        return None, f"{label}：{error}"
    if str(entry.meta.get("kind") or "") != kind:
        return None, (
            f"{label} 必须指向 {kind} 产物，{value} 的类型是 "
            f"{entry.meta.get('kind') or '空'}"
        )
    return entry, ""


def _evidence_ref(value: str, ledger: SessionLedger, workspace: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "evidence_refs 里每一项都要是非空字符串"
    if "#" in text and text.split("#", 1)[0] in {"receptor", "ligandset", "artifact"}:
        try:
            ledger.get(text)
        except LedgerError as error:
            return str(error)
        return ""
    if text.split(":", 1)[0] in KINDS:
        try:
            kind, _key = split_id(text)
        except ObjectError as error:
            return str(error)
        if workspace.get(make_id(kind, _key)) is None:
            return f"evidence_refs 指向的对象不在工作区里：{text}"
    return ""


def _binding_ref(value: str, ledger: SessionLedger, workspace: Any, label: str) -> str:
    """结合记录里的来源：本会话句柄、工作区对象或带命名空间的外部编号。

    外部编号必须格式正确才收；`foo:123` 这类看起来像编号的字符串一旦放行，
    模型会把编出来的值当作证据交下去。
    """
    text = str(value or "").strip()
    if not text:
        return f"{label} 里每一项都要是非空字符串"
    if "#" in text and text.split("#", 1)[0] in {"receptor", "ligandset", "artifact"}:
        try:
            ledger.get(text)
        except LedgerError as error:
            return f"{label}：{error}"
        return ""
    head, sep, tail = text.partition(":")
    if not sep or not tail:
        return f"{label} 要写成 handle、对象 ID 或带命名空间的编号：{text}"
    if head in KINDS:
        try:
            kind, _key = split_id(text)
        except ObjectError as error:
            return f"{label}：{error}"
        _, problem = _workspace_object(
            workspace, make_id(kind, _key), kind, label
        )
        return problem
    if head == "uniprot":
        try:
            uniprot.normalize_accession(tail)
        except ValueError:
            return f"{label} 不是合法的 UniProt 编号：{text}"
        return ""
    pattern = EXTERNAL_REF_PATTERNS.get(head)
    if pattern is None or not pattern.fullmatch(tail):
        allowed = "、".join(["handle", "对象 ID", *EXTERNAL_REF_PATTERNS, "uniprot"])
        return f"{label} 不认识的来源或格式不对：{text}；可用：{allowed}"
    return ""


def _normalize_binding_notes(
    raw: Any, ledger: SessionLedger, workspace: Any
) -> tuple[list[dict[str, Any]], list[str]]:
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["binding_notes 应当是数组"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    for index, item in enumerate(raw, start=1):
        label = f"binding_notes 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, BINDING_NOTE_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        # refs 是数组，单独判断；其余四项必须是非空字符串。
        missing = [
            name
            for name in ("pocket_ref", "ligand_ref", "evidence_class", "note")
            if not str(item.get(name) or "").strip()
        ]
        if not isinstance(item.get("refs"), list):
            missing.append("refs")
        if missing:
            problems.append(f"{label} 缺少或格式不对：{'、'.join(missing)}")
            continue
        pocket_ref = str(item.get("pocket_ref") or "").strip()
        _, problem = _workspace_object(
            workspace, pocket_ref, "pocket", f"{label} 的 pocket_ref "
        )
        if problem:
            problems.append(problem)
            continue
        ligand_ref = str(item.get("ligand_ref") or "").strip()
        if ligand_ref.startswith("ligandset#"):
            try:
                entry = ledger.get(ligand_ref)
            except LedgerError as error:
                problems.append(f"{label} 的 ligand_ref：{error}")
                continue
            if entry.handle.kind != "ligandset":
                problems.append(
                    f"{label} 的 ligand_ref 必须是 ligandset，{ligand_ref} 是 "
                    f"{entry.handle.kind}"
                )
                continue
        elif ligand_ref.startswith("ligand:"):
            _, problem = _workspace_object(
                workspace, ligand_ref, "ligand", f"{label} 的 ligand_ref "
            )
            if problem:
                problems.append(problem)
                continue
        else:
            problems.append(
                f"{label} 的 ligand_ref 要写成 ligandset#N 或 ligand:对象ID"
            )
            continue
        evidence = str(item.get("evidence_class") or "").strip()
        try:
            check_class(evidence)
        except ObjectError as error:
            problems.append(f"{label}：{error}")
            continue
        note = str(item.get("note") or "").strip()
        refs, problem = _text_list(item.get("refs"), f"{label} 的 refs")
        if problem:
            problems.append(problem)
            continue
        bad_ref = ""
        for ref in refs:
            bad_ref = _binding_ref(ref, ledger, workspace, f"{label} 的 refs")
            if bad_ref:
                break
        if bad_ref:
            problems.append(bad_ref)
            continue
        out.append(
            {
                "pocket_ref": pocket_ref,
                "ligand_ref": ligand_ref,
                "evidence_class": evidence,
                "note": note,
                "refs": refs,
            }
        )
    return out, problems


def _normalize_targets(
    raw: Any, workspace: Any
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    if not isinstance(raw, list):
        return [], [], ["targets 应当是数组"]
    if not raw:
        return [], [], ["targets 至少要有一条"]
    out: list[dict[str, Any]] = []
    pending: list[str] = []
    problems: list[str] = []
    for index, item in enumerate(raw, start=1):
        label = f"targets 第 {index} 条"
        if isinstance(item, str):
            text = item.strip()
            if not text:
                problems.append(f"{label} 不能为空")
                continue
            try:
                accession = uniprot.normalize_accession(text)
            except ValueError:
                problems.append(f"{label} 不是合法的 UniProt 编号：{text}")
                continue
            out.append(
                {
                    "ref": f"target:{accession}",
                    "uniprot": accession,
                    "name": "",
                    "role": "",
                    "evidence_class": "database",
                    "note": "",
                }
            )
            pending.append(accession)
            continue
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是字符串或对象")
            continue
        problem = _extra(item, TARGET_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        ref = str(item.get("ref") or "").strip()
        accession = str(item.get("uniprot") or "").strip()
        if not ref and not accession:
            problems.append(f"{label} 要有 ref 或 uniprot")
            continue
        obj = None
        if ref:
            obj, problem = _workspace_object(workspace, ref, "target", f"{label} 的 ref ")
            if problem:
                problems.append(problem)
                continue
        if accession:
            try:
                accession = uniprot.normalize_accession(accession)
            except ValueError as error:
                problems.append(f"{label}：{error}")
                continue
        if obj is not None:
            existing = str(getattr(obj, "key", "") or "")
            if accession and existing.upper() != accession.upper():
                problems.append(f"{label} 的 ref 是 {existing}，与 uniprot {accession} 对不上")
                continue
            accession = existing.upper()
            ref = str(obj.id)
        else:
            ref = f"target:{accession}"
            pending.append(accession)
        evidence = str(item.get("evidence_class") or "database").strip()
        try:
            check_class(evidence)
        except ObjectError as error:
            problems.append(f"{label}：{error}")
            continue
        out.append(
            {
                "ref": ref,
                "uniprot": accession,
                "name": str(item.get("name") or "").strip(),
                "role": str(item.get("role") or "").strip(),
                "evidence_class": evidence,
                "note": str(item.get("note") or "").strip(),
            }
        )
    return out, pending, problems


def _normalize_pockets(
    raw: Any, ledger: SessionLedger, workspace: Any
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(raw, list):
        return [], ["pockets 应当是数组"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    for index, item in enumerate(raw, start=1):
        label = f"pockets 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, POCKET_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        ref = str(item.get("ref") or "").strip()
        artifact_ref = str(item.get("artifact_ref") or "").strip()
        missing = [
            name
            for name, value in (("ref", ref), ("artifact_ref", artifact_ref))
            if not value
        ]
        if missing:
            problems.append(f"{label} 缺少 {'、'.join(missing)}")
            continue
        obj, problem = _workspace_object(workspace, ref, "pocket", f"{label} 的 ref ")
        if problem:
            problems.append(problem)
            continue
        if not getattr(obj, "refs", ()):
            problems.append(f"{label} 指向的口袋没有任何证据引用，不能算证据支持的口袋")
            continue
        _, problem = _artifact(ledger, artifact_ref, "pocket_intel", f"{label} 的 artifact_ref")
        if problem:
            problems.append(problem)
            continue
        evidence = str(item.get("evidence_class") or "").strip()
        try:
            check_class(evidence)
        except ObjectError as error:
            problems.append(f"{label}：{error}")
            continue
        if evidence == "inference":
            problems.append(f"{label} 是模型推断，应当放进 prior_pockets，不能当检索到的口袋")
            continue
        out.append(
            {
                "ref": str(obj.id),
                "artifact_ref": artifact_ref,
                "evidence_class": evidence,
                "note": str(item.get("note") or "").strip(),
            }
        )
    return out, problems


def _normalize_prior(
    raw: Any, ledger: SessionLedger
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(raw, list):
        return [], ["prior_pockets 应当是数组"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    for index, item in enumerate(raw, start=1):
        label = f"prior_pockets 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, PRIOR_POCKET_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        name, problem = _text(item.get("name"), f"{label} 的 name")
        if problem:
            problems.append(problem)
            continue
        confidence = str(item.get("confidence") or "").strip().lower()
        if confidence not in CONFIDENCE_LEVELS:
            problems.append(f"{label} 的 confidence 只能是 high / medium / low")
            continue
        evidence = str(item.get("evidence_class") or "").strip()
        if evidence != "inference":
            problems.append(f"{label} 的 evidence_class 只能是 inference")
            continue
        artifact_ref = str(item.get("artifact_ref") or "").strip()
        if not artifact_ref:
            problems.append(f"{label} 缺少 artifact_ref")
            continue
        _, problem = _artifact(ledger, artifact_ref, "pocket_intel", f"{label} 的 artifact_ref")
        if problem:
            problems.append(problem)
            continue
        residues = item.get("key_residues")
        if not isinstance(residues, list) or len(residues) > MAX_KEY_RESIDUES:
            problems.append(f"{label} 的 key_residues 应当是至多 {MAX_KEY_RESIDUES} 条的数组")
            continue
        cleaned: list[str] = []
        bad_residue = ""
        for residue in residues:
            text = str(residue or "").strip().upper()
            if not RESIDUE_PATTERN.fullmatch(text):
                bad_residue = f"{label} 的关键残基格式不对：{residue}"
                break
            if text not in cleaned:
                cleaned.append(text)
        if bad_residue:
            problems.append(bad_residue)
            continue
        overview = str(item.get("overview") or "").strip()
        out.append(
            {
                "name": name,
                "confidence": confidence,
                "structural_basis": str(item.get("structural_basis") or "").strip(),
                "group_preference": str(item.get("group_preference") or "").strip(),
                "key_residues": cleaned,
                "overview": overview,
                "other_information": str(item.get("other_information") or "").strip(),
                "artifact_ref": artifact_ref,
                "evidence_class": "inference",
            }
        )
    return out, problems


def _normalize_ligands(
    raw: Any, ledger: SessionLedger, workspace: Any
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(raw, list):
        return [], ["ligands 应当是数组"]
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    for index, item in enumerate(raw, start=1):
        label = f"ligands 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, LIGAND_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        ref = str(item.get("ref") or "").strip()
        if not ref:
            problems.append(f"{label} 缺少 ref")
            continue
        try:
            entry = ledger.get(ref)
        except LedgerError as error:
            problems.append(f"{label} 的 ref：{error}")
            continue
        if entry.handle.kind != "ligandset":
            problems.append(f"{label} 的 ref 必须是 ligandset，{ref} 是 {entry.handle.kind}")
            continue
        evidence = str(item.get("evidence_class") or "").strip()
        try:
            check_class(evidence)
        except ObjectError as error:
            problems.append(f"{label}：{error}")
            continue
        pocket_ref = str(item.get("pocket_ref") or "").strip()
        if pocket_ref:
            _, problem = _workspace_object(
                workspace, pocket_ref, "pocket", f"{label} 的 pocket_ref "
            )
            if problem:
                problems.append(problem)
                continue
        out.append(
            {
                "ref": ref,
                "pocket_ref": pocket_ref,
                "evidence_class": evidence,
                "note": str(item.get("note") or "").strip(),
            }
        )
    return out, problems


def _normalize_ligand_space(
    raw: Any, ledger: SessionLedger, workspace: Any
) -> tuple[dict[str, Any], list[str]]:
    if raw is None:
        return {}, []
    if not isinstance(raw, Mapping):
        return {}, ["ligand_space 应当是对象"]
    problem = _extra(raw, LIGAND_SPACE_FIELDS, "ligand_space")
    if problem:
        return {}, [problem]
    problems: list[str] = []
    candidate_space, problem = _text(
        raw.get("candidate_space"), "ligand_space.candidate_space"
    )
    if problem:
        problems.append(problem)
    rationale, problem = _text(raw.get("rationale"), "ligand_space.rationale")
    if problem:
        problems.append(problem)
    refs, problem = _text_list(
        raw.get("evidence_refs"), "ligand_space.evidence_refs"
    )
    if problem:
        problems.append(problem)
    limitations, problem = _text_list(
        raw.get("limitations"), "ligand_space.limitations"
    )
    if problem:
        problems.append(problem)
    strategy = str(raw.get("suggested_strategy") or "").strip()
    for ref in refs:
        problem = _evidence_ref(ref, ledger, workspace)
        if problem:
            problems.append(f"ligand_space.evidence_refs：{problem}")
            break
    if problems:
        return {}, problems
    return (
        {
            "candidate_space": candidate_space,
            "evidence_refs": refs,
            "rationale": rationale,
            "limitations": limitations,
            "suggested_strategy": strategy,
        },
        [],
    )


def _render(
    handle: str,
    dossier: Mapping[str, Any],
    *,
    targets: Sequence[str],
    pockets: Sequence[str],
    ligands: Sequence[str],
    report_id: str,
) -> str:
    lines = [f"调研档案已登记为 {handle}。"]
    conclusions = dossier.get("conclusions") or []
    if conclusions:
        lines.append("结论：")
        lines.extend(f"  · {item}" for item in conclusions)
    lines.append(f"产物：{handle}")
    refs = dossier.get("evidence_refs") or []
    lines.append("证据：" + ("、".join(refs) if refs else "未单独列出"))
    if targets:
        lines.append("靶点对象：" + "、".join(targets))
    if pockets:
        lines.append("口袋对象：" + "、".join(pockets))
    if ligands:
        lines.append("配体集：" + "、".join(ligands))
    space = dossier.get("ligand_space") or {}
    if space:
        lines.append("配体空间：" + str(space.get("candidate_space") or ""))
        if space.get("suggested_strategy"):
            lines.append("策略建议：" + str(space["suggested_strategy"]))
    notes = dossier.get("binding_notes") or []
    if notes:
        lines.append(f"结合记录：{len(notes)} 条")
    lines.append(f"报告对象：{report_id}")
    limitations = dossier.get("limitations") or []
    lines.append("局限：" + ("；".join(limitations) if limitations else "未填写"))
    unresolved = dossier.get("unresolved_questions") or []
    lines.append("未决：" + ("；".join(unresolved) if unresolved else "未填写"))
    return "\n".join(lines)


class SubmitDossierTool(Tool):
    spec = ToolSpec(
        name="submit_dossier",
        description=(
            "调研做完了，把结论、靶点、口袋、配体与证据整理成一份结构化档案？\n"
            "输入：question、targets 必填；pocket_overview 在涉及口袋时填写；"
            "pockets 的 ref 必须是工作区里的"
            "证据支持口袋，prior_pockets 只能记模型推断，ligands 的 ref 必须是登记表里的配体集；"
            "ligand_space 可选，写配体空间假设与建议。\n"
            "输出：内容寻址的 research_dossier artifact，并挂到靶点、口袋与报告对象上。\n"
            "边界：handle 不存在、证据类别不认识或字段缺失时直接失败，不写半份文件；"
            "模型推断只能进 prior_pockets，不能混进证据支持的口袋；"
            "没有已登记口袋时 pockets 传空数组。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "schema_version": {"type": "integer", "enum": [1]},
                "question": {
                    "type": "string",
                    "description": "这次调研要回答的问题",
                },
                "pocket_overview": {
                    "type": "string",
                    "description": "口袋层面的总体结论；涉及口袋时填写，纯靶点身份可以留空",
                },
                "scope": {
                    "type": "string",
                    "enum": list(SCOPE_LEVELS),
                    "description": "档案覆盖靶点层级还是口袋层级，默认 target",
                },
                "targets": {
                    "type": "array",
                    "description": (
                        "至少一条。可以给 UniProt 字符串，或 {ref/uniprot, name, role, "
                        "evidence_class, note}；ref 必须是已有 target 对象"
                    ),
                    "items": {
                        "type": ["string", "object"],
                        "properties": {
                            "ref": {"type": "string"},
                            "uniprot": {"type": "string"},
                            "name": {"type": "string"},
                            "role": {"type": "string"},
                            "evidence_class": {"type": "string"},
                            "note": {"type": "string"},
                        },
                    },
                },
                "pockets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "ref": {"type": "string"},
                            "artifact_ref": {"type": "string"},
                            "evidence_class": {"type": "string"},
                            "note": {"type": "string"},
                        },
                    },
                    "description": (
                        "只收已登记的 pocket 对象，没有就传空数组；research 不登记正式口袋。"
                        "每条 {ref, artifact_ref, evidence_class, note}，"
                        "evidence_class 不能是 inference"
                    ),
                },
                "prior_pockets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "confidence": {"type": "string"},
                            "structural_basis": {"type": "string"},
                            "group_preference": {"type": "string"},
                            "key_residues": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "overview": {"type": "string"},
                            "other_information": {"type": "string"},
                            "artifact_ref": {"type": "string"},
                            "evidence_class": {"type": "string"},
                        },
                    },
                    "description": (
                        "模型推断的口袋，每条必填 name、confidence（high/medium/low）、"
                        "evidence_class=inference、artifact_ref（pocket_intel 产物）、"
                        "key_residues（数组，至多 20 条，可照抄口袋情报）；其余字段可选"
                    ),
                },
                "ligands": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "ref": {"type": "string"},
                            "pocket_ref": {"type": "string"},
                            "evidence_class": {"type": "string"},
                            "note": {"type": "string"},
                        },
                    },
                    "description": (
                        "已知活性配体集。每条 {ref, pocket_ref, evidence_class, note}："
                        "ref 是 ligandset，evidence_class 必填，"
                        "pocket_ref 可选且必须是已登记 pocket"
                    ),
                },
                "ligand_space": {
                    "type": "object",
                    "properties": {
                        "candidate_space": {"type": "string"},
                        "evidence_refs": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "rationale": {"type": "string"},
                        "limitations": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "suggested_strategy": {"type": "string"},
                    },
                    "description": (
                        "可选：配体空间假设。candidate_space 写候选空间，rationale 写依据，"
                        "evidence_refs 收 handle 或对象 ID，limitations 写局限，"
                        "suggested_strategy 只是建议，不决定最终策略"
                    ),
                },
                "binding_notes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "pocket_ref": {"type": "string"},
                            "ligand_ref": {"type": "string"},
                            "evidence_class": {"type": "string"},
                            "note": {"type": "string"},
                            "refs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                    },
                    "description": (
                        "可选：已知配体的结合记录。每条含 pocket_ref、ligand_ref、"
                        "evidence_class、note、refs；refs 收 handle、对象 ID 或命名空间编号"
                    ),
                },
                "conclusions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "结论，一条一句",
                },
                "evidence_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "证据引用：handle、工作区对象 ID 或文献编号",
                },
                "limitations": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "这次调研的局限",
                },
                "unresolved_questions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "还没解决的问题",
                },
            },
            "required": sorted(
                TOP_FIELDS - {"scope", "pocket_overview", "binding_notes", "ligand_space"}
            ),
            "additionalProperties": False,
        },
    )
    primary_argument = "question"
    context_argument = "ledger"
    workspace_argument = "workspace"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：submit_dossier 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        workspace = arguments.get("workspace")
        if workspace is None:
            return ToolResult(
                output="内核装配问题：submit_dossier 需要科研工作区，但这次调用没有拿到。",
                failed=True,
            )

        problems: list[str] = []
        problem = _extra(
            arguments, TOP_FIELDS | {"ledger", "workspace"}, "档案"
        )
        if problem:
            problems.append(problem)
        if arguments.get("schema_version") != 1:
            problems.append("schema_version 只能是 1。")
        question, problem = _text(arguments.get("question"), "question")
        if problem:
            problems.append(problem)
        overview, problem = _text(
            arguments.get("pocket_overview") or "",
            "pocket_overview",
            allow_empty=True,
        )
        if problem:
            problems.append(problem)
        scope = str(arguments.get("scope") or "target").strip().lower()
        if scope not in SCOPE_LEVELS:
            problems.append("scope 只认 target / pocket。")
        if scope == "pocket" and not overview:
            problems.append("scope=pocket 时 pocket_overview 不能为空。")

        targets, pending_targets, section = _normalize_targets(
            arguments.get("targets"), workspace
        )
        problems.extend(section)
        pockets, pocket_problems = _normalize_pockets(
            arguments.get("pockets"), ledger, workspace
        )
        problems.extend(pocket_problems)
        prior_pockets, section = _normalize_prior(
            arguments.get("prior_pockets"), ledger
        )
        problems.extend(section)
        ligands, section = _normalize_ligands(
            arguments.get("ligands"), ledger, workspace
        )
        problems.extend(section)
        ligand_space, section = _normalize_ligand_space(
            arguments.get("ligand_space"), ledger, workspace
        )
        problems.extend(section)
        binding_notes, section = _normalize_binding_notes(
            arguments.get("binding_notes"), ledger, workspace
        )
        problems.extend(section)
        conclusions, problem = _text_list(arguments.get("conclusions"), "conclusions")
        if problem:
            problems.append(problem)
        evidence_refs, problem = _text_list(arguments.get("evidence_refs"), "evidence_refs")
        if problem:
            problems.append(problem)
        limitations, problem = _text_list(arguments.get("limitations"), "limitations")
        if problem:
            problems.append(problem)
        unresolved, problem = _text_list(
            arguments.get("unresolved_questions"), "unresolved_questions"
        )
        if problem:
            problems.append(problem)

        for value in evidence_refs:
            problem = _evidence_ref(value, ledger, workspace)
            if problem:
                problems.append(problem)

        if scope == "pocket" and not pocket_problems:
            supported = [
                item for item in pockets if item["evidence_class"] in POCKET_SUPPORT
            ]
            if not supported:
                problems.append(
                    "scope=pocket 时必须至少给一个证据支持的口袋："
                    "experimental_structure / database / literature / user_data；"
                    "模型推断的口袋只能放在 prior_pockets"
                )

        if problems:
            return ToolResult(output=_problems_output(problems), failed=True)

        dossier = {
            "schema_version": 1,
            "question": question,
            "pocket_overview": overview,
            "scope": scope,
            "targets": targets,
            "pockets": pockets,
            "prior_pockets": prior_pockets,
            "ligands": ligands,
            "ligand_space": ligand_space,
            "binding_notes": binding_notes,
            "conclusions": conclusions,
            "evidence_refs": evidence_refs,
            "limitations": limitations,
            "unresolved_questions": unresolved,
        }
        params = {**dossier, "schema_version": 1}
        try:
            target, reused = await asyncio.to_thread(
                products.content_dir,
                dossier_dir(),
                f"{targets[0]['uniprot']}-dossier",
                params,
                (DOSSIER_FILE, products.PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(
                output=f"档案产物目录失败（{type(error).__name__}：{error}）",
                failed=True,
            )
        if not reused:
            def _write_dossier() -> None:
                products.write_json_atomic(target / DOSSIER_FILE, dossier)
                products.write_json_atomic(target / products.PARAMS_FILE, params)

            try:
                await asyncio.to_thread(_write_dossier)
            except OSError as error:
                return ToolResult(
                    output=f"写档案失败（{type(error).__name__}：{error}）",
                    failed=True,
                )

        fingerprint = await asyncio.to_thread(fingerprint_path, target)
        existing = await asyncio.to_thread(
            ledger.find, kind="artifact", fingerprint=fingerprint, include_archived=True
        )
        entry = next(
            (
                item
                for item in existing
                if str(item.meta.get("kind") or "") == "research_dossier"
            ),
            None,
        )
        if entry is None:
            entry = await asyncio.to_thread(
                ledger.add,
                "artifact",
                path=target,
                summary=(
                    f"调研档案 · {question[:40]} · {len(targets)} 个靶点"
                    f" · {len(pockets)} 处口袋 · {len(ligands)} 个配体集"
                ),
                fingerprint=fingerprint,
                meta={
                    "kind": "research_dossier",
                    "stage": "dossier",
                    "question": question,
                    "scope": scope,
                    "targets": [item["ref"] for item in targets],
                    "pockets": [item["ref"] for item in pockets],
                    "ligands": [item["ref"] for item in ligands],
                    "ligand_space": bool(ligand_space),
                    "binding_notes": len(binding_notes),
                    "evidence_refs": evidence_refs,
                },
                link_current_receptor=False,
            )
        handle = str(entry.handle)

        target_ids: list[str] = []
        for accession in dict.fromkeys(pending_targets):
            item = next(
                (row for row in targets if row["uniprot"] == accession), {}
            )
            try:
                obj = workspace.register(
                    "target",
                    accession,
                    label=str(item.get("name") or ""),
                    source="submit_dossier",
                    refs=[handle],
                    agent_role="research",
                )
            except ObjectError as error:
                return ToolResult(output=f"登记靶点对象失败：{error}", failed=True)
            target_ids.append(obj.id)
        for item in targets:
            if item["ref"] not in target_ids:
                try:
                    obj = workspace.link(item["ref"], handle)
                except ObjectError as error:
                    return ToolResult(output=f"挂接靶点对象失败：{error}", failed=True)
                target_ids.append(obj.id)
        for item in pockets:
            try:
                workspace.link(item["ref"], handle)
            except ObjectError as error:
                return ToolResult(output=f"挂接口袋对象失败：{error}", failed=True)
        report_key = f"dossier:{targets[0]['uniprot']}"
        try:
            report = workspace.register(
                "report",
                report_key,
                label=question,
                source="submit_dossier",
                refs=[handle],
                agent_role="research",
            )
        except ObjectError as error:
            return ToolResult(output=f"登记报告对象失败：{error}", failed=True)
        await asyncio.to_thread(workspace.save)

        return ToolResult(
            output=_render(
                handle,
                dossier,
                targets=target_ids,
                pockets=[item["ref"] for item in pockets],
                ligands=[item["ref"] for item in ligands],
                report_id=report.id,
            ),
            meta={
                "handle": handle,
                "question": question,
                "scope": scope,
                "targets": target_ids,
                "pockets": [item["ref"] for item in pockets],
                "ligands": [item["ref"] for item in ligands],
                "ligand_space": ligand_space,
                "binding_notes": len(binding_notes),
                "evidence_refs": evidence_refs,
                "limitations": limitations,
                "unresolved_questions": unresolved,
                "report": report.id,
                "file": str(target),
                "reused": reused,
            },
        )


def domain_tools() -> list[Tool]:
    return [SubmitDossierTool()]
