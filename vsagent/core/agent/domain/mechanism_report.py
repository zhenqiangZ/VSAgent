from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core.agent.research import references
from vsagent.core.agent.research.evidence_registry import EXPERIMENTAL
from vsagent.core.agent.research.research_objects import ObjectError
from vsagent.core.agent.state.hypothesis_rules import (
    discriminator_problem,
    expected_problem,
    rivals_problem,
)
from vsagent.core.agent.state.ledger import (
    LedgerError,
    SessionLedger,
    fingerprint_path,
)
from vsagent.core.paths import config_home
from ..tools import FailureKind, Tool, ToolResult, ToolSpec
from . import products

__all__ = [
    "SubmitMechanismReportTool",
    "ValidateMechanismReportTool",
    "mechanism_report_dir",
    "domain_tools",
]

REPORT_FILE = "mechanism_report.json"
CLAIM_SCOPES = ("binding", "functional")
MECHANISM_LEVELS = ("site", "pose", "interaction", "functional")
SUBJECT_ROLES = ("candidate", "control", "reference", "probe")
EVIDENCE_CLASSES = ("literature", "experimental", "computed", "inference")
CONCLUSION_GRADES = ("established", "supported", "inferred", "unresolved")
CONCLUSION_GRADE_LABELS = {
    "established": "已确立",
    "supported": "有支持",
    "inferred": "推断",
    "unresolved": "未解决",
}
CONCLUSION_FIELDS = {"text", "grade", "evidence_refs"}
MAX_CONCLUSIONS = 20
PRIORITIES = ("high", "medium", "low")
MAX_SUBJECTS = 20
MAX_OBSERVATIONS = 40
MAX_PROPOSALS = 8
MAX_EXPLANATIONS = 12
MAX_VALIDATIONS = 12

SUBJECT_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,15}$")
OBSERVATION_PATTERN = re.compile(r"^obs?_[A-Za-z0-9_-]{1,24}$")
PROPOSAL_PATTERN = re.compile(r"^proposal_[A-Za-z0-9_-]{1,24}$")
HYPOTHESIS_PATTERN = re.compile(r"^hyp#[0-9]+$")

TOP_FIELDS = {
    "schema_version",
    "question",
    "claim_scope",
    "mechanism_level",
    "subjects",
    "observations",
    "proposed_hypotheses",
    "competing_explanations",
    "selectivity",
    "validation_plan",
    "conclusions",
    "unexplained",
    "evidence_refs",
    "limitations",
}
SUBJECT_FIELDS = {"subject_id", "molecule", "role", "note"}
MOLECULE_FIELDS = {"id", "source"}
OBSERVATION_FIELDS = {
    "observation_id",
    "subject_refs",
    "text",
    "evidence_class",
    "evidence_refs",
}
PROPOSAL_FIELDS = {
    "proposal_id",
    "claim",
    "mechanism",
    "evidence",
    "test",
    "expected",
    "rivals",
    "discriminator",
    "evidence_refs",
    "revision_of",
}
EXPLANATION_FIELDS = {
    "explanation",
    "hypothesis_refs",
    "proposal_refs",
    "assessment",
    "evidence_refs",
}
VALIDATION_FIELDS = {
    "experiment",
    "readout",
    "hypothesis_refs",
    "proposal_refs",
    "controls",
    "priority",
}
SELECTIVITY_FIELDS = {"off_targets", "assessment", "evidence_refs", "risks"}


def mechanism_report_dir() -> Path:
    return config_home() / "mechanism_reports"


def _extra(raw: Mapping[str, Any], allowed: set[str], label: str) -> str:
    extra = sorted(set(raw) - allowed)
    if not extra:
        return ""
    return (
        f"{label}里有不认识的字段：{'、'.join(extra)}；"
        f"可用字段：{'、'.join(sorted(allowed))}"
    )


@dataclass(frozen=True)
class ReportProblem:
    """一处报告问题，路径与错误码组成模型用来定点修正的坐标。"""

    path: str
    code: str
    message: str

    def render(self) -> str:
        head = f"{self.path} [{self.code}] " if self.path else ""
        return f"{head}{self.message}"


# 一次最多列出这么多条：再多的条目模型也改不过来，先修能看见的，再复查。
PROBLEM_LINES = 40


def _problems_output(problems: Sequence[str | ReportProblem]) -> str:
    lines = [f"机制报告有 {len(problems)} 处问题："]
    for item in problems[:PROBLEM_LINES]:
        lines.append(f"- {item.render() if isinstance(item, ReportProblem) else item}")
    if len(problems) > PROBLEM_LINES:
        lines.append(
            f"- 还有 {len(problems) - PROBLEM_LINES} 处未列出；"
            "先修已列出的，再用 validate_mechanism_report 复查。"
        )
    return "\n".join(lines)


def _problem_records(
    problems: Sequence[str | ReportProblem],
) -> list[dict[str, str]]:
    """给 meta 用的结构化清单；没有路径的旧消息保留原文。"""
    records: list[dict[str, str]] = []
    for item in problems:
        if isinstance(item, ReportProblem):
            records.append(
                {"path": item.path, "code": item.code, "message": item.message}
            )
        else:
            records.append({"path": "", "code": "", "message": str(item)})
    return records


def _declared_map(raw: Any) -> dict[str, str]:
    """先登记本报告声明了哪些提案编号，再逐条校验。

    先有这份索引，后面引用一个没通过校验的提案时才能说「已声明但本身有错」，
    不会与 `rivals` 提示里的「现有的」自相矛盾。
    """
    declared: dict[str, str] = {}
    if not isinstance(raw, list):
        return declared
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        value = str(item.get("proposal_id") or "").strip()
        if PROPOSAL_PATTERN.fullmatch(value):
            declared.setdefault(value, "")
    return declared


def _declared_problem(proposal_id: str, declared: Mapping[str, str]) -> str:
    if proposal_id not in declared:
        return f"提案编号不存在：{proposal_id}"
    if not declared[proposal_id]:
        return f"{proposal_id} 已声明且通过校验，可以直接引用"
    return f"{proposal_id} 已在本报告声明，但它本身未通过校验：{declared[proposal_id]}"


def _proposal_ref_problems(
    refs: Sequence[str],
    accepted: Mapping[str, Any],
    declared: Mapping[str, str],
    collection: str,
    index: int,
) -> list[ReportProblem]:
    problems: list[ReportProblem] = []
    for ref in refs:
        if ref in accepted:
            continue
        if ref in declared:
            code = "declared_invalid"
            message = _declared_problem(ref, declared)
        else:
            code = "unknown_ref"
            message = f"提案编号不存在：{ref}；本报告只声明了 {'、'.join(declared) or '无'}"
        problems.append(
            _field_problem(collection, index, "proposal_refs", code, message)
        )
    return problems


def _field_problem(
    collection: str, index: int, field: str, code: str, message: str
) -> ReportProblem:
    path = f"{collection}[{index - 1}]"
    if field:
        path = f"{path}.{field}"
    return ReportProblem(path, code, message)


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


def _ref_kind(ref: str, ledger: SessionLedger, workspace: Any) -> tuple[str, str]:
    if "#" in ref and ref.split("#", 1)[0] in {"receptor", "ligandset", "artifact"}:
        try:
            entry = ledger.get(ref)
        except LedgerError:
            return "", ""
        return str(entry.handle.kind), str(entry.meta.get("kind") or "")
    if ":" in ref:
        obj = workspace.get(ref)
        if obj is None:
            return "", ""
        return str(obj.kind), str(getattr(obj, "evidence_class", "") or "")
    return "", ""


def _is_literature(ref: str, ledger: SessionLedger, workspace: Any) -> bool:
    kind, evidence_class = _ref_kind(ref, ledger, workspace)
    return kind == "evidence" and evidence_class == "literature"


def _is_experimental(ref: str, ledger: SessionLedger, workspace: Any) -> bool:
    kind, evidence_class = _ref_kind(ref, ledger, workspace)
    if kind == "evidence":
        return evidence_class in EXPERIMENTAL or evidence_class == "user_data"
    return kind == "artifact" and evidence_class == "assay"


def _is_computed(ref: str, ledger: SessionLedger, workspace: Any) -> bool:
    kind, evidence_class = _ref_kind(ref, ledger, workspace)
    if kind in ("artifact", "receptor"):
        return True
    if kind in ("pocket", "structure", "ligand", "target"):
        return True
    return kind == "evidence" and evidence_class == "prediction"


def _ref_category(ref: str, ledger: SessionLedger, workspace: Any) -> str:
    """一个引用在报告里能支撑哪一类观察；由登记元数据算出。"""
    if _is_experimental(ref, ledger, workspace):
        return "experimental"
    if _is_literature(ref, ledger, workspace):
        return "literature"
    if _is_computed(ref, ledger, workspace):
        return "computed"
    return "unknown"


def _matching_refs(
    category: str, ledger: SessionLedger, workspace: Any, limit: int = 3
) -> str:
    """报错时给几条现成可用的引用，模型不用凭记忆猜。"""
    found: list[str] = []
    for entry in ledger.entries()[-20:]:
        ref = str(entry.handle)
        if ref not in found and _ref_category(ref, ledger, workspace) == category:
            found.append(ref)
    for obj in workspace.find():
        if obj.id not in found and _ref_category(obj.id, ledger, workspace) == category:
            found.append(obj.id)
    return "、".join(found[:limit])


def _ligand_ids(entry: Any) -> set[str]:
    directory = Path(str(getattr(entry, "path", "") or ""))
    csv_path = directory / "ligands.csv"
    if not csv_path.is_file():
        return set()
    with csv_path.open(encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return {
            str(row.get("id") or "").strip()
            for row in reader
            if str(row.get("id") or "").strip()
        }


def _subject_source(
    source: str,
    molecule_id: str,
    ledger: SessionLedger,
    workspace: Any,
    ligand_cache: dict[str, set[str]],
) -> str:
    if source.startswith("ligandset#"):
        try:
            entry = ledger.get(source)
        except LedgerError as error:
            return str(error)
        if entry.handle.kind != "ligandset":
            return f"molecule.source 必须是配体集，{source} 是 {entry.handle.kind}"
        if source not in ligand_cache:
            ligand_cache[source] = _ligand_ids(entry)
        ids = ligand_cache[source]
        if ids and molecule_id not in ids:
            return f"molecule.id {molecule_id!r} 不在 {source} 里"
        return ""
    if source.startswith("ligand:"):
        obj = workspace.get(source)
        if obj is None:
            return f"molecule.source 指向的配体不在工作区里：{source}"
        if getattr(obj, "kind", "") != "ligand":
            return f"molecule.source 应当是 ligand 对象，{source} 是 {obj.kind}"
        if getattr(obj, "status", "active") != "active":
            return f"molecule.source 指向的配体已经停用：{source}"
        key = str(getattr(obj, "key", "") or "")
        if key and key != molecule_id:
            return f"molecule.id {molecule_id!r} 与 {source} 的 key {key!r} 不一致"
        return ""
    if source.startswith("artifact#"):
        try:
            entry = ledger.get(source)
        except LedgerError as error:
            return str(error)
        if entry.handle.kind != "artifact":
            return f"molecule.source 必须是产物，{source} 是 {entry.handle.kind}"
        return ""
    return "molecule.source 要写成 ligandset#N、artifact#N 或 ligand:对象 ID"


def _normalize_subjects(
    raw: Any, ledger: SessionLedger, workspace: Any
) -> tuple[
    list[dict[str, Any]], list[str | ReportProblem], dict[str, dict[str, Any]]
]:
    if not isinstance(raw, list):
        return [], ["subjects 应当是数组"], {}
    if not 1 <= len(raw) <= MAX_SUBJECTS:
        return [], [f"subjects 要有 1–{MAX_SUBJECTS} 条"], {}
    out: list[dict[str, Any]] = []
    problems: list[str | ReportProblem] = []
    by_id: dict[str, dict[str, Any]] = {}
    ligand_cache: dict[str, set[str]] = {}
    for index, item in enumerate(raw, start=1):
        label = f"subjects 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, SUBJECT_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        subject_id = str(item.get("subject_id") or "").strip()
        if not SUBJECT_PATTERN.fullmatch(subject_id):
            problems.append(
                ReportProblem(
                    f"subjects[{index - 1}].subject_id",
                    "invalid_id",
                    f"{label} 的 subject_id 不合法（{subject_id!r}）："
                    "用字母开头、至多 16 位的字母数字下划线或连字符，"
                    "例如 S1、toxin_9sl；不要写 ligandset#1 或 6J8G:9SL",
                )
            )
            continue
        if subject_id in by_id:
            problems.append(
                ReportProblem(
                    f"subjects[{index - 1}].subject_id",
                    "duplicate_id",
                    f"{label} 的 subject_id 重复：{subject_id}",
                )
            )
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in SUBJECT_ROLES:
            problems.append(
                ReportProblem(
                    f"subjects[{index - 1}].role",
                    "invalid_enum",
                    f"{label} 的 role 只能是 {' / '.join(SUBJECT_ROLES)}",
                )
            )
            continue
        molecule = item.get("molecule")
        if not isinstance(molecule, Mapping):
            problems.append(f"{label} 的 molecule 应当是对象")
            continue
        problem = _extra(molecule, MOLECULE_FIELDS, f"{label} 的 molecule")
        if problem:
            problems.append(problem)
            continue
        molecule_id, problem = _text(
            molecule.get("id"), f"{label} 的 molecule.id"
        )
        if problem:
            problems.append(problem)
            continue
        source, problem = _text(
            molecule.get("source"), f"{label} 的 molecule.source"
        )
        if problem:
            problems.append(problem)
            continue
        problem = _subject_source(
            source, molecule_id, ledger, workspace, ligand_cache
        )
        if problem:
            problems.append(
                ReportProblem(
                    f"subjects[{index - 1}].molecule.source",
                    "unknown_ref",
                    f"{label}：{problem}",
                )
            )
            continue
        row = {
            "subject_id": subject_id,
            "molecule": {"id": molecule_id, "source": source},
            "role": role,
            "note": str(item.get("note") or "").strip(),
        }
        out.append(row)
        by_id[subject_id] = row
    return out, problems, by_id


def _normalize_observations(
    raw: Any,
    ledger: SessionLedger,
    workspace: Any,
    subjects: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str | ReportProblem]]:
    if not isinstance(raw, list):
        return [], ["observations 应当是数组"]
    if not 1 <= len(raw) <= MAX_OBSERVATIONS:
        return [], [f"observations 要有 1–{MAX_OBSERVATIONS} 条"]
    out: list[dict[str, Any]] = []
    problems: list[str | ReportProblem] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        label = f"observations 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, OBSERVATION_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        observation_id = str(item.get("observation_id") or "").strip()
        if not OBSERVATION_PATTERN.fullmatch(observation_id):
            problems.append(
                ReportProblem(
                    f"observations[{index - 1}].observation_id",
                    "invalid_id",
                    f"{label} 的 observation_id 不合法（{observation_id!r}）："
                    "用 obs_ 或 ob_ 开头、至多 28 位的字母数字下划线或连字符，"
                    "例如 obs_pose_1；不要写 O1",
                )
            )
            continue
        if observation_id in seen:
            problems.append(
                ReportProblem(
                    f"observations[{index - 1}].observation_id",
                    "duplicate_id",
                    f"{label} 的 observation_id 重复：{observation_id}",
                )
            )
            continue
        seen.add(observation_id)
        subject_refs, problem = _text_list(
            item.get("subject_refs"), f"{label} 的 subject_refs"
        )
        if problem:
            problems.append(
                ReportProblem(
                    f"observations[{index - 1}].subject_refs",
                    "invalid_type",
                    problem,
                )
            )
            continue
        if not subject_refs:
            problems.append(
                ReportProblem(
                    f"observations[{index - 1}].subject_refs",
                    "missing",
                    f"{label} 的 subject_refs 不能为空：每条观察要写它针对哪个 subject_id",
                )
            )
            continue
        unknown = [value for value in subject_refs if value not in subjects]
        if unknown:
            problems.append(
                ReportProblem(
                    f"observations[{index - 1}].subject_refs",
                    "unknown_ref",
                    f"{label} 的 subject_refs 里有不认识的编号：{'、'.join(unknown)}；"
                    f"本报告的 subject_id：{'、'.join(sorted(subjects)) or '（还没有）'}",
                )
            )
            continue
        text, problem = _text(item.get("text"), f"{label} 的 text")
        if problem:
            problems.append(problem)
            continue
        evidence_class = str(item.get("evidence_class") or "").strip().lower()
        if evidence_class not in EVIDENCE_CLASSES:
            problems.append(
                ReportProblem(
                    f"observations[{index - 1}].evidence_class",
                    "invalid_enum",
                    f"{label} 的 evidence_class 只能是 "
                    f"{' / '.join(EVIDENCE_CLASSES)}",
                )
            )
            continue
        ref_problems, resolved = references.check(
            item.get("evidence_refs"),
            ledger,
            workspace,
            required=(evidence_class != "inference"),
            label=f"{label} 的 evidence_refs",
        )
        if ref_problems:
            problems.extend(
                ReportProblem(
                    f"observations[{index - 1}].evidence_refs",
                    "unknown_ref",
                    value,
                )
                for value in ref_problems
            )
            continue
        refs = [entry.ref for entry in resolved]
        checker = {
            "literature": _is_literature,
            "experimental": _is_experimental,
            "computed": _is_computed,
        }.get(evidence_class)
        if checker is not None and not any(
            checker(entry.ref, ledger, workspace) for entry in resolved
        ):
            cited = "、".join(
                f"{entry.ref}={_ref_category(entry.ref, ledger, workspace)}"
                for entry in resolved
            )
            hint = _matching_refs(evidence_class, ledger, workspace)
            problems.append(
                ReportProblem(
                    f"observations[{index - 1}].evidence_class",
                    "evidence_class_mismatch",
                    f"{label} 标成 {evidence_class}，但引用里没有能支撑这一类的对象"
                    f"（{cited}）"
                    + (f"；可用的 {evidence_class} 引用：{hint}" if hint else ""),
                )
            )
            continue
        out.append(
            {
                "observation_id": observation_id,
                "subject_refs": subject_refs,
                "text": text,
                "evidence_class": evidence_class,
                "evidence_refs": refs,
            }
        )
    return out, problems


def _normalize_proposals(
    raw: Any,
    *,
    ledger: SessionLedger,
    workspace: Any,
    state: Any,
) -> tuple[
    list[dict[str, Any]], list[str | ReportProblem], dict[str, str]
]:
    if not isinstance(raw, list):
        return [], ["proposed_hypotheses 应当是数组"], {}
    if len(raw) > MAX_PROPOSALS:
        return [], [f"proposed_hypotheses 至多 {MAX_PROPOSALS} 条"], {}
    out: list[dict[str, Any]] = []
    problems: list[str | ReportProblem] = []
    seen: set[str] = set()
    claims: set[str] = set()
    proposal_ids: set[str] = set()
    for item in raw:
        if isinstance(item, Mapping):
            value = str(item.get("proposal_id") or "").strip()
            if PROPOSAL_PATTERN.fullmatch(value):
                proposal_ids.add(value)
    known_hypotheses = {
        other.id for other in getattr(state, "hypotheses", []) if other.id
    }
    for index, item in enumerate(raw, start=1):
        label = f"proposed_hypotheses 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(_field_problem("proposed_hypotheses", index, "", "invalid_type", f"{label} 应当是对象"))
            continue
        problem = _extra(item, PROPOSAL_FIELDS, label)
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "", "unknown_field", problem))
            continue
        proposal_id = str(item.get("proposal_id") or "").strip()
        if not PROPOSAL_PATTERN.fullmatch(proposal_id):
            problems.append(
                _field_problem(
                    "proposed_hypotheses", index, "proposal_id", "invalid_id",
                    f"{label} 的 proposal_id 不合法（{proposal_id!r}）："
                    "用 proposal_ 开头、至多 33 位的字母数字下划线或连字符",
                )
            )
            continue
        if proposal_id in seen:
            problems.append(
                _field_problem(
                    "proposed_hypotheses", index, "proposal_id", "duplicate_id",
                    f"{label} 的 proposal_id 重复：{proposal_id}",
                )
            )
            continue
        seen.add(proposal_id)
        claim, problem = _text(item.get("claim"), f"{label} 的 claim")
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "claim", "missing", problem))
            continue
        revision_of = str(item.get("revision_of") or "").strip()
        target = None
        if revision_of:
            if not HYPOTHESIS_PATTERN.fullmatch(revision_of):
                problems.append(
                    _field_problem(
                        "proposed_hypotheses", index, "revision_of", "invalid_id",
                        f"{label} 的 revision_of 要写成 hyp#N，收到 {revision_of!r}",
                    )
                )
                continue
            target = next(
                (other for other in state.hypotheses if other.id == revision_of),
                None,
            )
            if target is None:
                problems.append(
                    _field_problem(
                        "proposed_hypotheses", index, "revision_of", "unknown_ref",
                        f"{label} 的 revision_of 指向不存在的假设：{revision_of}",
                    )
                )
                continue
            if target.kind != "mechanism":
                problems.append(
                    _field_problem(
                        "proposed_hypotheses", index, "revision_of", "invalid_reference",
                        f"{label} 的 revision_of 要指向机制假设，{revision_of} 是 {target.kind}",
                    )
                )
                continue
        if claim in claims:
            problems.append(
                _field_problem(
                    "proposed_hypotheses", index, "claim", "duplicate_claim",
                    f"{label} 的主张与另一条提案重复：{claim}",
                )
            )
            continue
        claims.add(claim)
        duplicate = None
        for existing in getattr(state, "hypotheses", []):
            if existing.claim == claim and existing.id != revision_of:
                duplicate = existing
                break
        if duplicate is not None:
            problems.append(
                _field_problem(
                    "proposed_hypotheses", index, "claim", "duplicate_claim",
                    f"{label} 的主张已经是正式假设 {duplicate.id}；"
                    "要修订用 hypothesis(action=propose, revision_of=...)，不要重复提出",
                )
            )
            continue
        mechanism, problem = _text(
            item.get("mechanism"), f"{label} 的 mechanism"
        )
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "mechanism", "missing", problem))
            continue
        evidence, problem = _text(
            item.get("evidence"), f"{label} 的 evidence"
        )
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "evidence", "missing", problem))
            continue
        test, problem = _text(item.get("test"), f"{label} 的 test")
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "test", "missing", problem))
            continue
        expected, problem = _text(
            item.get("expected"), f"{label} 的 expected"
        )
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "expected", "missing", problem))
            continue
        problem = expected_problem(expected, label=f"{label} 的 expected")
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "expected", "vague", problem))
            continue
        if target is not None:
            unchanged = (
                target.claim == claim
                and target.mechanism == mechanism
                and target.evidence == evidence
                and target.test == test
                and target.expected == expected
                and target.discriminator == str(item.get("discriminator") or "").strip()
            )
            if unchanged:
                problems.append(
                    _field_problem(
                        "proposed_hypotheses", index, "revision_of", "unchanged",
                        f"{label} 与 {revision_of} 没有实质变化："
                        "至少改主张、机制、检验或预期中的一项",
                    )
                )
                continue
        rivals, problem = rivals_problem(
            item.get("rivals"),
            proposal_ids | known_hypotheses,
            label=f"{label} 的 rivals",
        )
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "rivals", "invalid_reference", problem))
            continue
        if proposal_id in rivals:
            problems.append(
                _field_problem(
                    "proposed_hypotheses", index, "rivals", "self_reference",
                    f"{label} 不能把自己写成对手",
                )
            )
            continue
        discriminator = str(item.get("discriminator") or "").strip()
        problem = discriminator_problem(
            discriminator,
            rivals,
            test,
            label=f"{label} 的 discriminator",
        )
        if problem:
            problems.append(_field_problem("proposed_hypotheses", index, "discriminator", "invalid_value", problem))
            continue
        ref_problems, resolved = references.check(
            item.get("evidence_refs"),
            ledger,
            workspace,
            required=True,
            label=f"{label} 的 evidence_refs",
        )
        if ref_problems:
            problems.extend(
                _field_problem("proposed_hypotheses", index, "evidence_refs", "unknown_ref", value)
                for value in ref_problems
            )
            continue
        refs = [entry.ref for entry in resolved]
        out.append(
            {
                "proposal_id": proposal_id,
                "claim": claim,
                "mechanism": mechanism,
                "evidence": evidence,
                "test": test,
                "expected": expected,
                "rivals": rivals,
                "discriminator": discriminator,
                "evidence_refs": refs,
                "revision_of": revision_of,
            }
        )
    accepted = {entry["proposal_id"] for entry in out}
    declared = _declared_map(raw)
    for proposal_id in list(declared):
        if proposal_id not in accepted:
            declared[proposal_id] = "见 proposed_hypotheses 下同一编号的字段错误"
    return out, problems, declared


def _normalize_explanations(
    raw: Any,
    *,
    ledger: SessionLedger,
    workspace: Any,
    state: Any,
    proposals: dict[str, dict[str, Any]],
    declared: Mapping[str, str],
) -> tuple[list[dict[str, Any]], list[str | ReportProblem]]:
    if not isinstance(raw, list):
        return [], ["competing_explanations 应当是数组"]
    if len(raw) > MAX_EXPLANATIONS:
        return [], [f"competing_explanations 至多 {MAX_EXPLANATIONS} 条"]
    out: list[dict[str, Any]] = []
    problems: list[str | ReportProblem] = []
    for index, item in enumerate(raw, start=1):
        label = f"competing_explanations 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, EXPLANATION_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        explanation, problem = _text(
            item.get("explanation"), f"{label} 的 explanation"
        )
        if problem:
            problems.append(problem)
            continue
        assessment, problem = _text(
            item.get("assessment"), f"{label} 的 assessment"
        )
        if problem:
            problems.append(problem)
            continue
        hypothesis_refs, problem = _text_list(
            item.get("hypothesis_refs") or [], f"{label} 的 hypothesis_refs"
        )
        if problem:
            problems.append(problem)
            continue
        for value in hypothesis_refs:
            if not HYPOTHESIS_PATTERN.fullmatch(value):
                problems.append(f"{label} 的 hypothesis_refs 写法不对：{value}")
                break
            if getattr(state, "find_hypothesis", lambda _value: None)(value) is None:
                problems.append(f"{label} 的假设不在当前会话里：{value}")
                break
        else:
            proposal_refs, problem = _text_list(
                item.get("proposal_refs") or [], f"{label} 的 proposal_refs"
            )
            if problem:
                problems.append(problem)
                continue
            ref_problems = _proposal_ref_problems(
                proposal_refs, proposals, declared, "competing_explanations", index
            )
            if ref_problems:
                problems.extend(ref_problems)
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
            refs = [entry.ref for entry in resolved]
            out.append(
                {
                    "explanation": explanation,
                    "hypothesis_refs": hypothesis_refs,
                    "proposal_refs": proposal_refs,
                    "assessment": assessment,
                    "evidence_refs": refs,
                }
            )
    return out, problems


def _normalize_validation(
    raw: Any,
    *,
    ledger: SessionLedger,
    workspace: Any,
    state: Any,
    proposals: dict[str, dict[str, Any]],
    declared: Mapping[str, str],
) -> tuple[list[dict[str, Any]], list[str | ReportProblem]]:
    if not isinstance(raw, list):
        return [], ["validation_plan 应当是数组"]
    if len(raw) > MAX_VALIDATIONS:
        return [], [f"validation_plan 至多 {MAX_VALIDATIONS} 条"]
    out: list[dict[str, Any]] = []
    problems: list[str | ReportProblem] = []
    for index, item in enumerate(raw, start=1):
        label = f"validation_plan 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(f"{label} 应当是对象")
            continue
        problem = _extra(item, VALIDATION_FIELDS, label)
        if problem:
            problems.append(problem)
            continue
        experiment, problem = _text(
            item.get("experiment"), f"{label} 的 experiment"
        )
        if problem:
            problems.append(problem)
            continue
        readout, problem = _text(item.get("readout"), f"{label} 的 readout")
        if problem:
            problems.append(problem)
            continue
        hypothesis_refs, problem = _text_list(
            item.get("hypothesis_refs") or [], f"{label} 的 hypothesis_refs"
        )
        if problem:
            problems.append(problem)
            continue
        for value in hypothesis_refs:
            if not HYPOTHESIS_PATTERN.fullmatch(value):
                problems.append(f"{label} 的 hypothesis_refs 写法不对：{value}")
                break
            if getattr(state, "find_hypothesis", lambda _value: None)(value) is None:
                problems.append(f"{label} 的假设不在当前会话里：{value}")
                break
        else:
            proposal_refs, problem = _text_list(
                item.get("proposal_refs") or [], f"{label} 的 proposal_refs"
            )
            if problem:
                problems.append(problem)
                continue
            ref_problems = _proposal_ref_problems(
                proposal_refs, proposals, declared, "validation_plan", index
            )
            if ref_problems:
                problems.extend(ref_problems)
                continue
            if not hypothesis_refs and not proposal_refs:
                problems.append(
                    f"{label} 要指向至少一条正式假设或提案；验证计划不能悬空"
                )
                continue
            controls, problem = _text_list(
                item.get("controls") or [], f"{label} 的 controls"
            )
            if problem:
                problems.append(problem)
                continue
            priority = str(item.get("priority") or "medium").strip().lower()
            if priority not in PRIORITIES:
                problems.append(
                    f"{label} 的 priority 只能是 {' / '.join(PRIORITIES)}"
                )
                continue
            out.append(
                {
                    "experiment": experiment,
                    "readout": readout,
                    "hypothesis_refs": hypothesis_refs,
                    "proposal_refs": proposal_refs,
                    "controls": controls,
                    "priority": priority,
                }
            )
    return out, problems


def _normalize_conclusions(
    raw: Any, ledger: SessionLedger, workspace: Any
) -> tuple[list[dict[str, Any]], list[str | ReportProblem]]:
    if not isinstance(raw, list):
        return [], ["conclusions 应当是数组"]
    if len(raw) > MAX_CONCLUSIONS:
        return [], [f"conclusions 至多 {MAX_CONCLUSIONS} 条"]
    out: list[dict[str, Any]] = []
    problems: list[str | ReportProblem] = []
    for index, item in enumerate(raw, start=1):
        label = f"conclusions 第 {index} 条"
        if not isinstance(item, Mapping):
            problems.append(
                _field_problem("conclusions", index, "", "invalid_type", f"{label} 应当是对象")
            )
            continue
        problem = _extra(item, CONCLUSION_FIELDS, label)
        if problem:
            problems.append(
                _field_problem("conclusions", index, "", "unknown_field", problem)
            )
            continue
        text, problem = _text(item.get("text"), f"{label} 的 text")
        if problem:
            problems.append(
                _field_problem("conclusions", index, "text", "missing", problem)
            )
            continue
        grade = str(item.get("grade") or "").strip().lower()
        if grade not in CONCLUSION_GRADES:
            problems.append(
                _field_problem(
                    "conclusions", index, "grade", "invalid_enum",
                    f"{label} 的 grade 只能是 {' / '.join(CONCLUSION_GRADES)}",
                )
            )
            continue
        ref_problems, resolved = references.check(
            item.get("evidence_refs"),
            ledger,
            workspace,
            required=False,
            label=f"{label} 的 evidence_refs",
        )
        if ref_problems:
            problems.extend(
                _field_problem("conclusions", index, "evidence_refs", "unknown_ref", value)
                for value in ref_problems
            )
            continue
        refs = [entry.ref for entry in resolved]
        if grade in ("established", "supported") and not refs:
            problems.append(
                _field_problem(
                    "conclusions", index, "evidence_refs", "missing_evidence",
                    f"{label} 标成 {grade}，但没有 evidence_refs；"
                    "只有推断时用 inferred，现有证据解释不了时用 unresolved",
                )
            )
            continue
        if grade == "established" and not any(
            _is_experimental(entry.ref, ledger, workspace)
            or _is_literature(entry.ref, ledger, workspace)
            for entry in resolved
        ):
            cited = "、".join(
                f"{entry.ref}={_ref_category(entry.ref, ledger, workspace)}"
                for entry in resolved
            )
            hints = "、".join(
                value
                for value in (
                    _matching_refs("experimental", ledger, workspace),
                    _matching_refs("literature", ledger, workspace),
                )
                if value
            )
            problems.append(
                _field_problem(
                    "conclusions", index, "grade", "evidence_class_mismatch",
                    f"{label} 标成 established，但引用里没有实验或文献证据（{cited}）"
                    + (f"；可用的实验或文献引用：{hints}" if hints else "；改用 supported 或 inferred"),
                )
            )
            continue
        out.append({"text": text, "grade": grade, "evidence_refs": refs})
    return out, problems


def _normalize_selectivity(
    raw: Any, ledger: SessionLedger, workspace: Any
) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(raw, Mapping):
        return {}, ["selectivity 应当是对象"]
    problem = _extra(raw, SELECTIVITY_FIELDS, "selectivity")
    if problem:
        return {}, [problem]
    assessment, problem = _text(
        raw.get("assessment"), "selectivity.assessment"
    )
    if problem:
        return {}, [problem]
    off_targets, problem = _text_list(
        raw.get("off_targets") or [], "selectivity.off_targets"
    )
    if problem:
        return {}, [problem]
    risks, problem = _text_list(raw.get("risks") or [], "selectivity.risks")
    if problem:
        return {}, [problem]
    ref_problems, resolved = references.check(
        raw.get("evidence_refs"),
        ledger,
        workspace,
        required=False,
        label="selectivity.evidence_refs",
    )
    if ref_problems:
        return {}, ref_problems
    return (
        {
            "off_targets": off_targets,
            "assessment": assessment,
            "evidence_refs": [entry.ref for entry in resolved],
            "risks": risks,
        },
        [],
    )


def _task_id(session: Any) -> str:
    spec = getattr(session, "task_spec", None)
    if isinstance(spec, Mapping):
        value = str(spec.get("task_id") or "").strip()
        if value:
            return value
    return str(getattr(session, "id", "") or "manual")


def _render(
    handle: str,
    *,
    question: str,
    claim_scope: str,
    mechanism_level: str,
    proposals: Sequence[Mapping[str, Any]],
    subjects: Sequence[Mapping[str, Any]],
    conclusions: Sequence[Mapping[str, Any]],
    selectivity: Mapping[str, Any],
) -> str:
    lines = [
        f"机制报告已登记为 {handle}。",
        f"问题：{question}",
        f"结论范围：{claim_scope}；机制层级：{mechanism_level}。",
        f"对象：{len(subjects)} 个。",
    ]
    if proposals:
        lines.append(f"提案 {len(proposals)} 条：")
        for item in proposals:
            compete = (
                "；竞争：" + "、".join(item.get("rivals") or [])
                if item.get("rivals")
                else ""
            )
            lines.append(
                f"  · {item['proposal_id']}：{item['claim']}{compete}"
            )
        lines.append("这些是提案，不是正式假设；由主控审阅后再决定导入哪几条。")
    else:
        lines.append("这次没有提出新假设；未解释的问题写在报告里。")
    if conclusions:
        lines.append(f"结论 {len(conclusions)} 条：")
        for item in conclusions[:8]:
            label = CONCLUSION_GRADE_LABELS.get(item["grade"], item["grade"])
            lines.append(f"  · [{label}] {item['text']}")
        if all(
            item["grade"] in ("inferred", "unresolved") for item in conclusions
        ):
            lines.append("这些结论只有推断或尚未解决，不能当作实验确认。")
    if selectivity.get("assessment"):
        lines.append(f"选择性：{selectivity['assessment']}")
    return "\n".join(lines)


def _validate_report(
    payload: Mapping[str, Any],
    *,
    ledger: SessionLedger,
    workspace: Any,
    state: Any,
) -> tuple[list[str | ReportProblem], dict[str, Any] | None]:
    problems: list[str | ReportProblem] = []
    problem = _extra(
        payload,
        TOP_FIELDS | {"ledger", "state", "workspace", "session", "report"},
        "机制报告",
    )
    if problem:
        problems.append(ReportProblem("", "unknown_field", problem))
    if payload.get("schema_version") != 1:
        problems.append(
            ReportProblem("schema_version", "invalid_value", "schema_version 只能是 1。")
        )
    question, problem = _text(payload.get("question"), "question")
    if problem:
        problems.append(ReportProblem("question", "missing", problem))
    claim_scope = str(payload.get("claim_scope") or "").strip().lower()
    if claim_scope not in CLAIM_SCOPES:
        problems.append(
            ReportProblem(
                "claim_scope", "invalid_enum",
                "claim_scope 只能是 binding / functional。",
            )
        )
    mechanism_level = str(
        payload.get("mechanism_level") or ""
    ).strip().lower()
    if mechanism_level not in MECHANISM_LEVELS:
        problems.append(
            ReportProblem(
                "mechanism_level", "invalid_enum",
                "mechanism_level 只能是 site / pose / interaction / functional。",
            )
        )
    if claim_scope == "functional" and mechanism_level != "functional":
        problems.append(
            ReportProblem(
                "mechanism_level", "invalid_value",
                "claim_scope=functional 时 mechanism_level 必须是 functional。",
            )
        )
    if claim_scope == "binding" and mechanism_level == "functional":
        problems.append(
            ReportProblem(
                "mechanism_level", "invalid_value",
                "claim_scope=binding 时不能声称功能机制。",
            )
        )

    subjects, section, subject_map = _normalize_subjects(
        payload.get("subjects"), ledger, workspace
    )
    problems.extend(section)
    observations, section = _normalize_observations(
        payload.get("observations"), ledger, workspace, subject_map
    )
    problems.extend(section)
    proposals, section, declared = _normalize_proposals(
        payload.get("proposed_hypotheses"),
        ledger=ledger,
        workspace=workspace,
        state=state,
    )
    problems.extend(section)
    proposal_map = {item["proposal_id"]: item for item in proposals}
    explanations, section = _normalize_explanations(
        payload.get("competing_explanations"),
        ledger=ledger,
        workspace=workspace,
        state=state,
        proposals=proposal_map,
        declared=declared,
    )
    problems.extend(section)
    validation, section = _normalize_validation(
        payload.get("validation_plan"),
        ledger=ledger,
        workspace=workspace,
        state=state,
        proposals=proposal_map,
        declared=declared,
    )
    problems.extend(section)
    selectivity, section = _normalize_selectivity(
        payload.get("selectivity"), ledger, workspace
    )
    problems.extend(section)

    conclusions, section = _normalize_conclusions(
        payload.get("conclusions"), ledger, workspace
    )
    problems.extend(section)
    unexplained, problem = _text_list(
        payload.get("unexplained"), "unexplained"
    )
    if problem:
        problems.append(ReportProblem("unexplained", "invalid_type", problem))
    limitations, problem = _text_list(
        payload.get("limitations"), "limitations"
    )
    if problem:
        problems.append(ReportProblem("limitations", "invalid_type", problem))
    evidence_refs, problem = _text_list(
        payload.get("evidence_refs"), "evidence_refs"
    )
    if problem:
        problems.append(ReportProblem("evidence_refs", "invalid_type", problem))
    ref_problems, resolved = references.check(
        evidence_refs, ledger, workspace, required=False, label="evidence_refs"
    )
    if ref_problems:
        problems.extend(
            ReportProblem("evidence_refs", "unknown_ref", value)
            for value in ref_problems
        )
    refs = [entry.ref for entry in resolved]

    if claim_scope == "functional" and not any(
        item["evidence_class"] in ("experimental", "literature")
        for item in observations
    ):
        problems.append(
            ReportProblem(
                "claim_scope", "missing_experimental",
                "functional 结论需要至少一条 experimental 或 literature 观察；"
                "只有计算与推断时，claim_scope 应当是 binding",
            )
        )
    if proposals and not validation:
        problems.append(
            ReportProblem(
                "validation_plan", "missing",
                "有提案时 validation_plan 不能为空：写清做什么实验、看什么读出",
            )
        )
    if not proposals and not unexplained:
        problems.append(
            ReportProblem(
                "unexplained", "missing",
                "这次没有提出新假设时，unexplained 要写清现有证据解释不了什么",
            )
        )

    if problems:
        return problems, None
    report = {
        "schema_version": 1,
        "question": question,
        "claim_scope": claim_scope,
        "mechanism_level": mechanism_level,
        "subjects": subjects,
        "observations": observations,
        "proposed_hypotheses": proposals,
        "competing_explanations": explanations,
        "selectivity": selectivity,
        "validation_plan": validation,
        "conclusions": conclusions,
        "unexplained": unexplained,
        "evidence_refs": refs,
        "limitations": limitations,
    }
    return [], report


class SubmitMechanismReportTool(Tool):
    spec = ToolSpec(
        name="submit_mechanism_report",
        description=(
            "机制分析做完了，结合模式、相互作用、功能解释与选择性要怎样整理成一份可追溯的报告？\n"
            "输入：question、claim_scope、mechanism_level、subjects、observations、"
            "proposed_hypotheses、selectivity、conclusions、unexplained、evidence_refs、"
            "limitations；conclusions 每条带 grade 与 evidence_refs；"
            "验证计划只写实验组织与读出，预期与否证条件留给假设。\n"
            "输出：内容寻址的 mechanism_report artifact，带正式假设引用与提案清单。\n"
            "边界：不修改正式假设状态；提案不是结论，必须由主控用 adopt_hypothesis 导入；"
            "functional 结论要有实验或文献观察；computed 与 experimental 分开写；"
            "字段缺失或证据失效时整份不写；先用 validate_mechanism_report 自检可提前看到问题。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "schema_version": {"type": "integer", "enum": [1]},
                "question": {"type": "string", "description": "这份报告回答的问题"},
                "claim_scope": {
                    "type": "string",
                    "enum": list(CLAIM_SCOPES),
                    "description": "binding 只解释结合，functional 要解释功能后果",
                },
                "mechanism_level": {
                    "type": "string",
                    "enum": list(MECHANISM_LEVELS),
                    "description": "site 位点 / pose 构象 / interaction 相互作用 / functional 功能",
                },
                "subjects": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "subject_id": {
                                "type": "string",
                                "description": (
                                    "报告内短名，字母开头、至多 16 位字母数字下划线或连字符，"
                                    "如 9SL、cand_1；不要写 ligandset#1 或 6J8G:9SL"
                                ),
                            },
                            "molecule": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "source": {"type": "string"},
                                },
                                "required": ["id", "source"],
                                "additionalProperties": False,
                            },
                            "role": {
                                "type": "string",
                                "enum": list(SUBJECT_ROLES),
                            },
                            "note": {"type": "string"},
                        },
                        "required": ["subject_id", "molecule", "role"],
                        "additionalProperties": False,
                    },
                    "description": "分析对象；molecule.source 写 ligandset#N、artifact#N 或 ligand:对象 ID",
                },
                "observations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "observation_id": {
                                "type": "string",
                                "description": (
                                    "以 obs_ 开头、至多 28 位字母数字下划线或连字符，"
                                    "如 obs_pose_1；不要写 O1 或 1"
                                ),
                            },
                            "subject_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "text": {"type": "string"},
                            "evidence_class": {
                                "type": "string",
                                "enum": list(EVIDENCE_CLASSES),
                                "description": (
                                    "literature 引文献、experimental 引实验或用户数据、"
                                    "computed 引计算产物、inference 才可只靠推理"
                                ),
                            },
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "除 inference 外至少一项，且类别要与引用对象相符",
                            },
                        },
                        "required": [
                            "observation_id",
                            "subject_refs",
                            "text",
                            "evidence_class",
                        ],
                        "additionalProperties": False,
                    },
                    "description": "逐条观察；除 inference 外都要有 evidence_refs",
                },
                "proposed_hypotheses": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "proposal_id": {
                                "type": "string",
                                "description": (
                                    "以 proposal_ 开头、至多 33 位字母数字下划线或连字符，"
                                    "如 proposal_hinge_shift；不要写 P1"
                                ),
                            },
                            "claim": {"type": "string"},
                            "mechanism": {"type": "string"},
                            "evidence": {"type": "string"},
                            "test": {"type": "string"},
                            "expected": {"type": "string"},
                            "rivals": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "本报告内其他提案的 proposal_id 或已有假设的 hyp#N；"
                                    "每条都必须存在，不能写自由文本"
                                ),
                            },
                            "discriminator": {"type": "string"},
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "登记表 handle 或工作区对象 ID，要能被证据类别支撑"
                                ),
                            },
                            "revision_of": {
                                "type": "string",
                                "description": (
                                    "修订已有正式假设时填 hyp#N；主张、机制、检验或"
                                    "预期有实质变化才新建，原假设保留原状态"
                                ),
                            },
                        },
                        "required": [
                            "proposal_id",
                            "claim",
                            "mechanism",
                            "evidence",
                            "test",
                            "expected",
                            "evidence_refs",
                        ],
                        "additionalProperties": False,
                    },
                    "description": (
                        "新假设提案；expected 要有数值、阈值或对照，写 rivals 就要写 discriminator；"
                        "修订已有假设时用 revision_of 指向原编号，原假设保留"
                    ),
                },
                "competing_explanations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "explanation": {"type": "string"},
                            "hypothesis_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "proposal_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "只能引用本报告 proposed_hypotheses 里的 proposal_id；"
                                    "引用未通过校验的编号会报 declared_invalid"
                                ),
                            },
                            "assessment": {"type": "string"},
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["explanation", "assessment"],
                        "additionalProperties": False,
                    },
                    "description": "竞争解释；hypothesis_refs 指正式假设，proposal_refs 指本报告提案",
                },
                "selectivity": {
                    "type": "object",
                    "properties": {
                        "off_targets": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "assessment": {"type": "string"},
                        "evidence_refs": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "risks": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["assessment"],
                    "additionalProperties": False,
                },
                "validation_plan": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "experiment": {"type": "string"},
                            "readout": {"type": "string"},
                            "hypothesis_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "proposal_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "只能引用本报告 proposed_hypotheses 里的 proposal_id；"
                                    "引用未通过校验的编号会报 declared_invalid"
                                ),
                            },
                            "controls": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "priority": {
                                "type": "string",
                                "enum": list(PRIORITIES),
                            },
                        },
                        "required": ["experiment", "readout"],
                        "additionalProperties": False,
                    },
                    "description": "实验组织与读出；指向正式假设或待导入提案，不重复写预期",
                },
                "conclusions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {
                                "type": "string",
                                "description": "一条结论，一句话",
                            },
                            "grade": {
                                "type": "string",
                                "enum": list(CONCLUSION_GRADES),
                                "description": (
                                    "established 有实验或文献直接支持；supported 有计算或"
                                    "文献支持但未实验确认；inferred 只有推断；"
                                    "unresolved 现有证据解释不了"
                                ),
                            },
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "established 与 supported 必须给出；established 里至少"
                                    "一项要是实验或文献证据"
                                ),
                            },
                        },
                        "required": ["text", "grade"],
                        "additionalProperties": False,
                    },
                    "description": "结论逐条标 grade；没有证据的只能写 inferred 或 unresolved",
                },
                "unexplained": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "现有证据解释不了的问题",
                },
                "evidence_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "整份报告的证据引用",
                },
                "limitations": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "方法与数据局限",
                },
            },
            "required": sorted(TOP_FIELDS),
            "additionalProperties": False,
        },
    )
    primary_argument = "question"
    context_argument = "ledger"
    task_argument = "state"
    workspace_argument = "workspace"
    session_argument = "session"
    repair_on_argument = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：submit_mechanism_report 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        workspace = arguments.get("workspace")
        if workspace is None:
            return ToolResult(
                output="内核装配问题：submit_mechanism_report 需要科研工作区，但这次调用没有拿到。",
                failed=True,
            )
        state = arguments.get("state")
        if state is None:
            return ToolResult(
                output="内核装配问题：submit_mechanism_report 需要任务状态，但这次调用没有拿到。",
                failed=True,
            )
        session = arguments.get("session")
        if session is None:
            return ToolResult(
                output="内核装配问题：submit_mechanism_report 需要当前会话，但这次调用没有拿到。",
                failed=True,
            )

        problems, normalized = _validate_report(
            arguments, ledger=ledger, workspace=workspace, state=state
        )
        if problems:
            return ToolResult(
                output=_problems_output(problems),
                failed=True,
                failure_kind=FailureKind.ARGUMENT,
                meta={"repair": True, "problems": _problem_records(problems)},
            )
        report = {"task_id": _task_id(session), **(normalized or {})}
        task_id = report["task_id"]
        question = report["question"]
        claim_scope = report["claim_scope"]
        mechanism_level = report["mechanism_level"]
        subjects = report["subjects"]
        proposals = report["proposed_hypotheses"]
        explanations = report["competing_explanations"]
        conclusions = report["conclusions"]
        selectivity = report["selectivity"]
        refs = report["evidence_refs"]
        limitations = report["limitations"]
        unexplained = report["unexplained"]
        params = {**report, "schema_version": 1}
        try:
            target, reused = products.content_dir(
                mechanism_report_dir(),
                f"{task_id}-mechanism",
                params,
                (REPORT_FILE, products.PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(
                output=f"机制报告目录失败（{type(error).__name__}：{error}）",
                failed=True,
            )
        if not reused:
            try:
                products.write_json_atomic(target / REPORT_FILE, report)
                products.write_json_atomic(target / products.PARAMS_FILE, params)
            except OSError as error:
                return ToolResult(
                    output=f"写机制报告失败（{type(error).__name__}：{error}）",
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
                if str(item.meta.get("kind") or "") == "mechanism_report"
            ),
            None,
        )
        if entry is None:
            entry = ledger.add(
                "artifact",
                path=target,
                summary=(
                    f"机制报告 · {question[:40]} · {claim_scope}"
                    f" · {len(proposals)} 条提案"
                ),
                fingerprint=fingerprint,
                meta={
                    "kind": "mechanism_report",
                    "stage": "mechanism",
                    "tool": "submit_mechanism_report",
                    "task_id": task_id,
                    "question": question,
                    "claim_scope": claim_scope,
                    "mechanism_level": mechanism_level,
                    "subject_ids": [item["subject_id"] for item in subjects],
                    "proposal_ids": [item["proposal_id"] for item in proposals],
                    "proposal_count": len(proposals),
                    "conclusion_grades": {
                        grade: sum(
                            1 for item in conclusions if item["grade"] == grade
                        )
                        for grade in CONCLUSION_GRADES
                    },
                    "hypothesis_refs": sorted(
                        {
                            value
                            for item in explanations
                            for value in item["hypothesis_refs"]
                        }
                    ),
                    "evidence_refs": refs,
                    "file": REPORT_FILE,
                },
                link_current_receptor=False,
            )
        handle = str(entry.handle)

        try:
            workspace.register(
                "report",
                f"{task_id}-{fingerprint[:8]}",
                label=question,
                source="submit_mechanism_report",
                refs=[handle],
                task_id=task_id,
                agent_role="mechanism",
            )
        except ObjectError as error:
            return ToolResult(output=f"登记报告对象失败：{error}", failed=True)
        workspace.save()

        return ToolResult(
            output=_render(
                handle,
                question=question,
                claim_scope=claim_scope,
                mechanism_level=mechanism_level,
                proposals=proposals,
                subjects=subjects,
                conclusions=report["conclusions"],
                selectivity=selectivity,
            ),
            meta={
                "handle": handle,
                "task_id": task_id,
                "claim_scope": claim_scope,
                "mechanism_level": mechanism_level,
                "subject_ids": [item["subject_id"] for item in subjects],
                "proposal_ids": [item["proposal_id"] for item in proposals],
                "proposal_count": len(proposals),
                "conclusion_grades": {
                    grade: sum(1 for item in conclusions if item["grade"] == grade)
                    for grade in CONCLUSION_GRADES
                },
                "hypothesis_refs": sorted(
                    {
                        value
                        for item in explanations
                        for value in item["hypothesis_refs"]
                    }
                ),
                "evidence_refs": refs,
                "limitations": limitations,
                "unexplained": unexplained,
                "selectivity": selectivity,
                "file": str(target),
                "reused": reused,
            },
        )


class ValidateMechanismReportTool(Tool):
    spec = ToolSpec(
        name="validate_mechanism_report",
        description=(
            "提交前想确认机制报告能不能通过校验，又不想留下半份产物？\n"
            "输入：report，结构与 submit_mechanism_report 的参数相同。\n"
            "输出：通过时列出解析后的对象、提案与证据引用，不通过时逐条给出路径、"
            "错误码与修法。\n"
            "边界：只读校验，不写报告、不登记对象、不改正式假设；"
            "校验通过后仍要用 submit_mechanism_report 正式提交。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "report": {
                    "type": "object",
                    "additionalProperties": True,
                    "description": (
                        "与 submit_mechanism_report 相同的报告对象，字段名与结构不要改"
                    ),
                },
            },
            "required": ["report"],
            "additionalProperties": False,
        },
    )
    primary_argument = "report"
    context_argument = "ledger"
    task_argument = "state"
    workspace_argument = "workspace"
    repair_on_argument = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：validate_mechanism_report 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        workspace = arguments.get("workspace")
        if workspace is None:
            return ToolResult(
                output="内核装配问题：validate_mechanism_report 需要科研工作区，但这次调用没有拿到。",
                failed=True,
            )
        state = arguments.get("state")
        if state is None:
            return ToolResult(
                output="内核装配问题：validate_mechanism_report 需要任务状态，但这次调用没有拿到。",
                failed=True,
            )
        report = arguments.get("report")
        if not isinstance(report, Mapping):
            return ToolResult(
                output="validate_mechanism_report 的 report 应当是对象。",
                failed=True,
                failure_kind=FailureKind.ARGUMENT,
                meta={"valid": False, "errors": [], "repair": True},
            )
        problems, normalized = _validate_report(
            report, ledger=ledger, workspace=workspace, state=state
        )
        if problems:
            return ToolResult(
                output=_problems_output(problems),
                failed=True,
                failure_kind=FailureKind.ARGUMENT,
                meta={
                    "valid": False,
                    "errors": _problem_records(problems),
                    "repair": True,
                },
            )
        assert normalized is not None
        resolved = {
            "subject_ids": [item["subject_id"] for item in normalized["subjects"]],
            "proposal_ids": [
                item["proposal_id"] for item in normalized["proposed_hypotheses"]
            ],
            "evidence_refs": normalized["evidence_refs"],
        }
        output = (
            "机制报告校验通过："
            f"对象 {len(resolved['subject_ids'])} 个、"
            f"观察 {len(normalized['observations'])} 条、"
            f"提案 {len(resolved['proposal_ids'])} 条、"
            f"证据引用 {len(resolved['evidence_refs'])} 个。\n"
            f"对象：{'、'.join(resolved['subject_ids']) or '无'}\n"
            f"提案：{'、'.join(resolved['proposal_ids']) or '无'}\n"
            "接下来用 submit_mechanism_report 提交同一份内容。"
        )
        return ToolResult(
            output=output,
            meta={"valid": True, "errors": [], "resolved_refs": resolved},
        )


def domain_tools() -> list[Tool]:
    return [SubmitMechanismReportTool(), ValidateMechanismReportTool()]


if __name__ == "__main__":
    from debug_tools import main

    main(__name__, domain_tools())
