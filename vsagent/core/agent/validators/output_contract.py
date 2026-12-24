"""输出合同：每种交付物**怎么验**。

模板里的交付物是逻辑名（`PocketCatalog`、`CandidateSet`），登记表里存的是句柄
（`ligandset#1`、`artifact#2`），磁盘上是运行目录。两者之间没有天然对应关系——
这一层就是把对应关系写下来，免得交付校验变成猜名字。

四种验法，对应四种真实情况：

- `handle`：登记表里有没有这一类条目（配体集、受体、产物）；
- `path`：工作区里有没有这个目录或文件；
- `table`：候选表在不在，字段、计数与分位数是否自洽，来源句柄能否追溯；
- `manual`：**无法机械验证**——报告类交付物就是这一类。把它标成 manual 而不是
  编一个"回答非空"的假判据，是因为假判据会让交付校验永远通过，等于没有。

`manual` 不是失败：它明确交给评审 Agent 或人，这与 `AGENTS.md` 里"科学结论由
专业判断"的分工一致。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vsagent.core.agent.domain.constants import CANDIDATE_OBJECTIVES

from .base import Finding

NAME = "output_contract"
MANUAL = "manual"
TARGET_SCHEMES: tuple[str, ...] = ("artifact", "handle", "path", "approval")


@dataclass(frozen=True)
class Contract:
    output: str
    kind: str
    target: str = ""
    note: str = ""
    # `handle` 的细分类别：登记条目的 `meta["kind"]`。结构全景写 `survey`、
    # 口袋集写 `pockets`；为空时只按句柄类别（receptor/ligandset/artifact）判。
    meta_kind: str = ""


CONTRACTS: dict[str, Contract] = {
    "TargetBrief": Contract("TargetBrief", MANUAL, note="靶点简报是文字结论，由评审判断"),
    "ResearchDossier": Contract(
        "ResearchDossier",
        "handle",
        "artifact",
        "结构化调研档案是 artifact（kind=research_dossier）",
        meta_kind="research_dossier",
    ),
    "PocketAtlas": Contract(
        "PocketAtlas",
        "handle",
        "artifact",
        "口袋图谱包含结构、口袋与画像",
        meta_kind="pockets",
    ),
    "LigandDossier": Contract(
        "LigandDossier", "handle", "ligandset", "配体清单要有一份配体集"
    ),
    "ViewPage": Contract(
        "ViewPage",
        "handle",
        "artifact",
        "视图页是登记过的页面产物",
        meta_kind="view",
    ),
    "StructureCatalog": Contract(
        "StructureCatalog",
        "handle",
        "artifact",
        "结构全景是 artifact（kind=survey）",
        meta_kind="survey",
    ),
    "PocketCatalog": Contract(
        "PocketCatalog",
        "handle",
        "artifact",
        "口袋集是 artifact（kind=pockets）",
        meta_kind="pockets",
    ),
    "PocketProfile": Contract("PocketProfile", MANUAL, note="口袋画像由评审判断"),
    "LigandCatalog": Contract(
        "LigandCatalog", "handle", "ligandset", "配体清单要有一份配体集"
    ),
    "PreparedReceptor": Contract(
        "PreparedReceptor", "handle", "receptor", note="准备后的受体仍登记成受体"
    ),
    "PreparedLigandSet": Contract(
        "PreparedLigandSet", "handle", "ligandset", note="准备后的配体集仍是配体集"
    ),
    "CandidateSet": Contract("CandidateSet", "handle", "ligandset", note="候选集应当是配体集"),
    "DockingRun": Contract(
        "DockingRun",
        "handle",
        "artifact",
        "对接产物是 artifact（kind=docking）",
        meta_kind="docking",
    ),
    "AffinityModel": Contract(
        "AffinityModel",
        "handle",
        "artifact",
        "微调产出的模型是 artifact（kind=model）",
        meta_kind="model",
    ),
    "AffinityPrediction": Contract(
        "AffinityPrediction",
        "handle",
        "artifact",
        "亲和力预测表是 artifact（kind=affinity）",
        meta_kind="affinity",
    ),
    "ScoringReport": Contract(
        "ScoringReport",
        "table",
        "candidates",
        note="候选表要带摘要、分位数与逐分子分数，来源句柄可追溯",
    ),
    "MechanismReport": Contract(
        "MechanismReport",
        "handle",
        "artifact",
        "机制报告是 artifact（kind=mechanism_report）",
        meta_kind="mechanism_report",
    ),
    "CandidateEvaluationReport": Contract(
        "CandidateEvaluationReport",
        "handle",
        "artifact",
        "候选决策报告是 artifact（kind=candidate_evaluation）",
        meta_kind="candidate_evaluation",
    ),
    "InteractionKnowledge": Contract(
        "InteractionKnowledge",
        "handle",
        "artifact",
        "一批位姿或共晶配体的相互作用汇总（kind=interaction_knowledge）",
        meta_kind="interaction_knowledge",
    ),
    "EvidenceReport": Contract("EvidenceReport", MANUAL, note="证据整理由评审判断"),
    "HypothesisReview": Contract(
        "HypothesisReview",
        "handle",
        "artifact",
        "假设评审意见（支持、反证与建议状态）",
        meta_kind="hypothesis_review",
    ),
    "TaskReport": Contract("TaskReport", MANUAL, note="通用模板的交付物"),
}


def contract_for(output: str) -> Contract:
    return CONTRACTS.get(
        output,
        Contract(output, MANUAL, note="没有登记合同，按无法机械验证处理"),
    )


def parse_target(target: str) -> tuple[str, str]:
    """把 `artifact:pockets` 这类固定写法分成（类别, 取值）。

    认不出的写法原样返回，类别为空。旧数据里的 `target` 是自由文本，
    仍然要能读；认不出来时由调用方按 `output` 的合同补足。
    """
    text = str(target or "").strip()
    head, sep, tail = text.partition(":")
    value = tail.strip()
    if sep and head in TARGET_SCHEMES and value:
        return head, value
    return "", text


def default_criterion(output: str) -> dict[str, str]:
    """按交付物合同生成一条默认验收条件。

    交付物由角色模板定，验法由合同定；两者都齐了还缺条件时，用这一条补上，
    免得每个调用方各写一份 `artifact_exists`。
    """
    contract = contract_for(output)
    if contract.kind == "handle":
        kind = "handle_registered"
        if contract.meta_kind:
            target = f"artifact:{contract.meta_kind}"
        else:
            target = f"handle:{contract.target}"
    elif contract.kind == "path":
        kind = "artifact_exists"
        target = f"path:{contract.target}"
    elif contract.kind == "table":
        kind = "artifact_exists"
        target = f"artifact:{contract.target}"
    else:
        kind = "review_required"
        target = contract.note or f"由评审判断 {output}"
    return {"kind": kind, "target": target, "output": output}


def unverifiable(outputs: list[str]) -> list[str]:
    """这些交付物只能人工或评审判断。交付校验会用它们说明"没验"而不是"验过了"。"""
    return [name for name in outputs if contract_for(name).kind == MANUAL]


def _available(entries: Any, limit: int = 6) -> str:
    """登记表里现有的句柄与 kind，给「没找到」那句一个可核对的方向。"""
    labels: list[str] = []
    for entry in entries:
        handle = str(getattr(entry, "handle", "") or "")
        if not handle:
            continue
        kind = str((getattr(entry, "meta", None) or {}).get("kind") or "")
        label = f"{handle}（{kind}）" if kind else handle
        if label not in labels:
            labels.append(label)
        if len(labels) >= limit:
            break
    return "、".join(labels)


USABLE_STATUSES = ("active", "provisional")


def _status_finding(output: str, entry: Any) -> Finding:
    """同一条目在，但状态不许继续当交付物用。"""
    status = str(getattr(entry, "status", "active") or "active")
    reason = str(getattr(entry, "invalid_reason", "") or "").strip()
    detail = f"（{reason}）" if reason else ""
    code = (
        "artifact_needs_revalidation"
        if status == "needs_revalidation"
        else "artifact_invalidated"
    )
    return Finding(
        validator=NAME,
        code=code,
        message=(
            f"{output} 对应的 {getattr(entry, 'handle', '')} 状态为 {status}{detail}，"
            "不能作为本次交付"
        ),
        severity="warn",
    )


def _lineage_finding(output: str, entry: Any, ledger: Any) -> Finding | None:
    """交付物的上游已经不能用了，它自己也不该被当成可用。"""
    getter = getattr(ledger, "get", None)
    if not callable(getter):
        return None
    for parent in getattr(entry, "parents", ()) or ():
        try:
            upstream = getter(parent)
        except Exception:
            return Finding(
                validator=NAME,
                code="stale_input",
                message=f"{output} 的上游 {parent} 在登记表里找不到了",
                severity="warn",
            )
        status = str(getattr(upstream, "status", "active") or "active")
        if status not in USABLE_STATUSES:
            return Finding(
                validator=NAME,
                code="stale_input",
                message=(
                    f"{output} 依赖的上游 {parent} 状态为 {status}，"
                    "先重跑上游再交付"
                ),
                severity="warn",
            )
    return None


def verify_handle(
    output: str,
    *,
    ledger: Any = None,
    kind: str = "",
    meta_kind: str = "",
    exact: str = "",
    site: str = "",
    frame: str = "",
    purpose: str = "",
    stage: str = "",
    source: str = "",
    require_active: bool = False,
    require_frame: bool = False,
    content_sha256: str = "",
    declared: Any = None,
) -> Finding | None:
    """验登记表里有没有这一类条目，或有没有指定的那一条。

    正式 Prepare 输出应给 ``exact``（或 ``declared`` 限定本次声明集合）并同时
    核对对象类型、状态、用途、来源、文件版本与坐标参照；不再用 ``hit[-1]``
    从全表同类条目里猜。
    """
    if ledger is None:
        return Finding(
            validator=NAME,
            code="no_ledger",
            message=f"{output} 要验登记表，但这次没有登记表可用",
            severity="warn",
        )
    reconcile = getattr(ledger, "reconcile", None)
    if callable(reconcile):
        try:
            reconcile()
        except Exception:
            pass
    try:
        entries = ledger.entries()
    except Exception as error:
        return Finding(
            validator=NAME,
            code="ledger_unreadable",
            message=f"{output} 读登记表失败：{error}",
            severity="warn",
        )
    selector = getattr(ledger, "find", None)
    if callable(selector):
        merged = {str(getattr(entry, "handle", "")): entry for entry in entries}
        try:
            extra = selector(include_inactive=True, include_archived=True)
        except TypeError:
            try:
                extra = selector(include_inactive=True)
            except TypeError:
                extra = ()
        for entry in extra or ():
            merged.setdefault(str(getattr(entry, "handle", "")), entry)
        entries = list(merged.values())
    if declared is not None:
        allowed = {str(item) for item in declared if str(item).strip()}
        entries = [
            entry for entry in entries
            if str(getattr(entry, "handle", "")) in allowed
        ]
    if exact:
        hit = [
            entry for entry in entries
            if str(getattr(entry, "handle", "")) == exact
        ]
        if not hit:
            if declared is not None:
                return Finding(
                    validator=NAME,
                    code="missing_handle",
                    message=f"{output} 声明的 {exact} 不在本次任务可核实的登记引用中",
                    severity="warn",
                )
            return Finding(
                validator=NAME,
                code="missing_handle",
                message=(
                    f"{output} 要求登记表里有 {exact}，实际没有。"
                    f"现有：{_available(entries) or '一条也没有'}"
                ),
                severity="warn",
            )
        entry = hit[-1]
        actual_kind = getattr(getattr(entry, "handle", None), "kind", "")
        if kind and actual_kind != kind:
            return Finding(
                validator=NAME,
                code="handle_kind_mismatch",
                message=(
                    f"{output} 要求 {kind} 类型，但 {exact} 是 {actual_kind or '未知类型'}"
                ),
                severity="warn",
            )
        return _usable_finding(
            output, entry, ledger, site=site, frame=frame,
            meta_kind=meta_kind, purpose=purpose, stage=stage, source=source,
            require_active=require_active, require_frame=require_frame,
            content_sha256=content_sha256,
        )
    matched = [
        entry
        for entry in entries
        if getattr(getattr(entry, "handle", None), "kind", getattr(entry, "kind", "")) == kind
    ]
    if meta_kind:
        matched = [
            entry for entry in matched
            if str((getattr(entry, "meta", None) or {}).get("kind") or "") == meta_kind
        ]
    hit = [
        entry for entry in matched
        if str(getattr(entry, "status", "active") or "active") in USABLE_STATUSES
    ]
    if hit:
        if len(hit) > 1:
            return Finding(
                validator=NAME,
                code="ambiguous_handle",
                message=(
                    f"{output} 命中多条同类型条目（{_available(hit)}），"
                    "需要本次声明的精确 handle，不能沿用全表最后一条"
                ),
                severity="warn",
            )
        return _usable_finding(
            output, hit[0], ledger, site=site, frame=frame,
            meta_kind=meta_kind, purpose=purpose, stage=stage, source=source,
            require_active=require_active, require_frame=require_frame,
            content_sha256=content_sha256,
        )
    if matched:
        return _status_finding(output, matched[-1])
    wanted = kind or "条目"
    if meta_kind:
        wanted += f"（kind={meta_kind}）"
    return Finding(
        validator=NAME,
        code="missing_handle",
        message=(
            f"{output} 要求登记表里有 {wanted}，实际一条也没有。"
            f"现有：{_available(entries) or '一条也没有'}"
        ),
        severity="warn",
    )


SITE_SPECIFICITY = ("established", "not_established")


def _site_attribution_finding(output: str, entry: Any) -> Finding | None:
    """模型的位点归属要自洽：计算位点与实验位点分开记，实验位点要有实验依据。

    没有这四个字段的是旧模型，不据此拦；只有新模型才按这条规则验。
    """
    meta = getattr(entry, "meta", None) or {}
    if str(meta.get("site_specificity") or "") not in SITE_SPECIFICITY:
        if not str(meta.get("site_assignment_evidence") or "").strip():
            return None
        return Finding(
            validator=NAME,
            code="site_attribution",
            message=(
                f"{output} 的 {getattr(entry, 'handle', '')} 记了位点归属依据，"
                f"但 site_specificity 不是 {'/'.join(SITE_SPECIFICITY)}"
            ),
            severity="warn",
        )
    computational = str(meta.get("computational_site") or "").strip()
    if not computational:
        return Finding(
            validator=NAME,
            code="site_attribution",
            message=f"{output} 的 {getattr(entry, 'handle', '')} 没有记计算位点",
            severity="warn",
        )
    experimental = str(meta.get("experimental_site") or "").strip()
    evidence = str(meta.get("site_assignment_evidence") or "").strip()
    if experimental and experimental != "unknown" and evidence != "experimental":
        return Finding(
            validator=NAME,
            code="site_attribution",
            message=(
                f"{output} 的 {getattr(entry, 'handle', '')} 把实验位点写成 {experimental}，"
                f"归属依据却是 {evidence or '空'}；先有实验位点归属审查再改这一项"
            ),
            severity="warn",
        )
    if str(meta.get("site_specificity")) == "established" and experimental in (
        "",
        "unknown",
    ):
        return Finding(
            validator=NAME,
            code="site_attribution",
            message=(
                f"{output} 的 {getattr(entry, 'handle', '')} 声称位点特异，"
                "却没有实验位点"
            ),
            severity="warn",
        )
    return None


def _path_finding(output: str, entry: Any) -> Finding | None:
    raw = getattr(entry, "path", None)
    if raw is None or str(raw).strip() == "":
        return None
    path = Path(raw)
    try:
        if path.is_symlink():
            return Finding(NAME, "artifact_path_invalid", f"{output} 的 {getattr(entry, 'handle', '')} 指向符号链接，不能作为交付", "warn")
        if not path.exists():
            return Finding(NAME, "artifact_missing", f"{output} 的 {getattr(entry, 'handle', '')} 文件不在了：{path}", "warn")
        if path.is_dir():
            if not os.access(path, os.R_OK | os.X_OK):
                return Finding(NAME, "artifact_unreadable", f"{output} 的 {getattr(entry, 'handle', '')} 目录不可读", "warn")
            try:
                next(path.iterdir(), None)
            except OSError:
                return Finding(NAME, "artifact_unreadable", f"{output} 的 {getattr(entry, 'handle', '')} 目录无法列出", "warn")
            return None
        if not path.is_file() or path.stat().st_size == 0:
            return Finding(NAME, "artifact_empty", f"{output} 的 {getattr(entry, 'handle', '')} 文件为空或不是普通文件", "warn")
        with path.open("rb") as handle:
            handle.read(1)
    except OSError as error:
        return Finding(NAME, "artifact_unreadable", f"{output} 的 {getattr(entry, 'handle', '')} 文件不可读（{error}）", "warn")
    return None


def _purpose_matches(meta: dict[str, Any], purpose: str) -> bool:
    actual = str(meta.get("purpose") or "").strip()
    if actual:
        return actual == purpose
    stage = str(meta.get("stage") or "").strip()
    if purpose == "prepared_receptor":
        return stage == "prepared" and (bool(meta.get("prepared_from")) or bool(meta.get("pdbqt_file")))
    if purpose == "prepared_ligand_set":
        return stage == "prepared" and bool(meta.get("kind") == "ligandset" or meta.get("file") == "manifest.json")
    return False


def _content_finding(entry: Any, expected: str) -> Finding | None:
    if not expected:
        return None
    meta = getattr(entry, "meta", None) or {}
    validation = meta.get("validation") if isinstance(meta.get("validation"), dict) else {}
    actual = str(validation.get("content_sha256") or meta.get("content_sha256") or "").strip()
    if actual:
        return None if actual == expected else Finding(
            NAME, "file_version_mismatch",
            f"{getattr(entry, 'handle', '')} 的文件版本与本次声明不一致", "warn",
        )
    raw = getattr(entry, "path", None)
    if raw and Path(raw).is_file():
        try:
            digest = hashlib.sha256(Path(raw).read_bytes()).hexdigest()
        except OSError:
            digest = ""
        if digest and digest != expected:
            return Finding(
                NAME, "file_version_mismatch",
                f"{getattr(entry, 'handle', '')} 的文件版本与本次声明不一致", "warn",
            )
    return None


def _usable_finding(
    output: str,
    entry: Any,
    ledger: Any,
    *,
    site: str = "",
    frame: str = "",
    meta_kind: str = "",
    purpose: str = "",
    stage: str = "",
    source: str = "",
    require_active: bool = False,
    require_frame: bool = False,
    content_sha256: str = "",
) -> Finding | None:
    """可用条目的细检查：状态、文件、位点、用途、来源、版本与血缘。"""
    status = str(getattr(entry, "status", "active") or "active")
    if require_active and status != "active":
        return Finding(
            NAME, "artifact_invalidated",
            f"{output} 对应的 {getattr(entry, 'handle', '')} 状态为 {status}，不能作为本次正式交付",
            "warn",
        )
    if status not in USABLE_STATUSES:
        return _status_finding(output, entry)
    meta = getattr(entry, "meta", None) or {}
    if meta_kind and str(meta.get("kind") or "") != meta_kind:
        return Finding(
            NAME, "meta_kind_mismatch",
            f"{output} 要求 {meta_kind}，但 {getattr(entry, 'handle', '')} 的对象类别是 {meta.get('kind') or '空'}",
            "warn",
        )
    if purpose and not _purpose_matches(meta, purpose):
        return Finding(
            NAME, "purpose_mismatch",
            f"{output} 要求用途 {purpose}，但 {getattr(entry, 'handle', '')} 的用途是 {meta.get('purpose') or '空'}",
            "warn",
        )
    if stage and str(meta.get("stage") or "") != stage:
        return Finding(
            NAME, "stage_mismatch",
            f"{output} 要求阶段 {stage}，但 {getattr(entry, 'handle', '')} 的阶段是 {meta.get('stage') or '空'}",
            "warn",
        )
    if source:
        parents = {str(item) for item in (getattr(entry, "parents", ()) or ())}
        meta_source = str(meta.get("source_handle") or meta.get("prepared_from") or "")
        if source not in parents and meta_source != source:
            return Finding(
                NAME, "source_mismatch",
                f"{output} 要求来源 {source}，但 {getattr(entry, 'handle', '')} 的血缘中没有它",
                "warn",
            )
    file_state = str(getattr(entry, "file_state", "ok") or "ok")
    if file_state != "ok":
        return Finding(
            validator=NAME, code="artifact_invalidated",
            message=f"{output} 对应的 {getattr(entry, 'handle', '')} 文件状态为 {file_state}",
            severity="warn",
        )
    path_problem = _path_finding(output, entry)
    if path_problem is not None:
        return path_problem
    version_problem = _content_finding(entry, content_sha256)
    if version_problem is not None:
        return version_problem
    actual_site = str(getattr(entry, "site", "") or "").strip()
    if site and actual_site and actual_site != site:
        return Finding(
            validator=NAME, code="site_mismatch",
            message=f"{output} 属于位点 {actual_site}，这次任务要的是 {site}",
            severity="warn",
        )
    actual_frame = str(getattr(entry, "frame", "") or "").strip()
    if require_frame and frame:
        if actual_frame != frame:
            return Finding(
                NAME, "frame_mismatch",
                f"{output} 的坐标参照是 {actual_frame or '空'}，这次任务用的是 {frame}；先叠合到同一参照",
                "warn",
            )
    elif frame and actual_frame and actual_frame != frame:
        return Finding(
            validator=NAME, code="frame_mismatch",
            message=f"{output} 的坐标参照是 {actual_frame}，这次任务用的是 {frame}；先叠合到同一参照",
            severity="warn",
        )
    attribution = _site_attribution_finding(output, entry)
    if attribution is not None:
        return attribution
    return _lineage_finding(output, entry, ledger)

def verify_path(
    output: str,
    *,
    workspace: Path | None = None,
    path: str = "",
) -> Finding | None:
    """验工作区里有没有这个目录或文件。"""
    if workspace is None:
        return Finding(
            validator=NAME,
            code="no_workspace",
            message=f"{output} 要验目录，但没有工作区可用",
            severity="warn",
        )
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = Path(workspace) / candidate
    if candidate.exists():
        try:
            if candidate.is_file() and candidate.stat().st_size == 0:
                return Finding(
                    validator=NAME,
                    code="empty_path",
                    message=f"{output} 要求 {path} 有可核验内容，实际是空文件",
                    severity="warn",
                )
        except OSError:
            pass
        return None
    return Finding(
        validator=NAME,
        code="missing_path",
        message=f"{output} 要求 {path} 存在，实际没有",
        severity="warn",
    )


def _candidates_entry(entries: list[Any]) -> Any:
    picked: Any = None
    picked_at = -1
    for entry in entries:
        meta = getattr(entry, "meta", None) or {}
        if str(meta.get("kind") or "") != "candidates":
            continue
        seq = int(getattr(getattr(entry, "handle", None), "seq", 0) or 0)
        if picked is None or seq >= picked_at:
            picked = entry
            picked_at = seq
    return picked


def _table_error(code: str, message: str) -> Finding:
    return Finding(validator=NAME, code=code, message=message, severity="warn")


def verify_table(output: str, *, ledger: Any = None) -> Finding | None:
    """三层检查候选表的可复核性：字段、语义、来源。

    字段只证明表结构在；分位数顺序、计数与行数一致说明数值没被拼错；
    来源句柄要在登记表里找得到，否则这份表可能是另一批分子的结果。
    """
    if ledger is None:
        return Finding(
            validator=NAME,
            code="no_ledger",
            message=f"{output} 要验候选表，但这次没有登记表可用",
            severity="warn",
        )
    try:
        entries = list(ledger.entries())
    except Exception as error:
        return Finding(
            validator=NAME,
            code="ledger_unreadable",
            message=f"{output} 读登记表失败：{error}",
            severity="warn",
        )
    entry = _candidates_entry(entries)
    if entry is None:
        return _table_error("missing_handle", f"{output} 要求登记表里有候选表，实际一条也没有")
    directory = getattr(entry, "path", None)
    if directory is None:
        return _table_error("table_missing", f"{output} 的候选表没有产物目录")
    manifest = Path(directory) / "candidates.json"
    if not manifest.is_file():
        return _table_error("table_missing", f"{output} 的候选表缺少 candidates.json：{directory}")
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return _table_error(
            "table_schema", f"{output} 的候选表读不出来（{type(error).__name__}：{error}）"
        )
    if not isinstance(payload, dict):
        return _table_error("table_schema", f"{output} 的候选表不是对象")
    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows:
        return _table_error("table_schema", f"{output} 的候选表没有逐分子结果")
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not str(row.get("id") or "").strip():
            return _table_error("table_schema", f"{output} 的第 {index + 1} 行缺 id")
        scores = row.get("scores")
        if not isinstance(scores, dict) or not any(
            isinstance(value, (int, float)) for value in scores.values()
        ):
            return _table_error("table_schema", f"{output} 的第 {index + 1} 行没有分数")
        purpose = row.get("purpose")
        if purpose in (None, "", []):
            continue
        if not isinstance(purpose, list) or any(
            not isinstance(item, str) for item in purpose
        ):
            return _table_error(
                "table_purpose",
                f"{output} 的第 {index + 1} 行 purpose 应当是字符串数组",
            )
        unknown = sorted(set(purpose) - set(CANDIDATE_OBJECTIVES))
        if unknown:
            return _table_error(
                "table_purpose",
                f"{output} 的第 {index + 1} 行有不认识的用途：{'、'.join(unknown)}；"
                f"可用：{'、'.join(CANDIDATE_OBJECTIVES)}",
            )
        if "mechanism_probe" in purpose:
            refs = row.get("hypothesis_refs")
            readout = str(row.get("expected_readout") or "").strip()
            if not isinstance(refs, list) or not refs or not readout:
                return _table_error(
                    "table_purpose",
                    f"{output} 的第 {index + 1} 行标了 mechanism_probe，"
                    "但缺少 hypothesis_refs 或 expected_readout",
                )

    summary = payload.get("summary")
    if not isinstance(summary, dict):
        return _table_error("table_counts", f"{output} 缺总体计数")
    try:
        total = int(summary.get("total"))
        analyzed = int(summary.get("analyzed"))
        excluded = int(summary.get("excluded"))
    except (TypeError, ValueError):
        return _table_error("table_counts", f"{output} 的总体计数不是整数")
    if total != len(rows) or analyzed > len(rows) or excluded > len(rows):
        return _table_error(
            "table_counts",
            f"{output} 的计数与逐分子结果对不上：总 {total}、已分析 {analyzed}、"
            f"已排除 {excluded}，实际 {len(rows)} 行",
        )
    counts = payload.get("counts")
    if isinstance(counts, dict):
        try:
            tier_total = sum(int(value) for value in counts.values())
        except (TypeError, ValueError):
            return _table_error("table_counts", f"{output} 的分档计数不是整数")
        if tier_total != len(rows):
            return _table_error(
                "table_counts",
                f"{output} 的分档计数之和 {tier_total} 与行数 {len(rows)} 不一致",
            )

    quantiles = payload.get("quantiles")
    if not isinstance(quantiles, dict) or not quantiles:
        return _table_error("table_quantiles", f"{output} 缺分数分位数")
    for label, stats in quantiles.items():
        if not isinstance(stats, dict):
            return _table_error("table_quantiles", f"{output} 的 {label} 分位数格式不对")
        actual = sum(1 for row in rows if label in (row.get("scores") or {}))
        try:
            sampled = int(stats.get("n"))
        except (TypeError, ValueError):
            return _table_error("table_quantiles", f"{output} 的 {label} 样本数不是整数")
        if sampled != actual:
            return _table_error(
                "table_quantiles",
                f"{output} 的 {label} 样本数 {sampled} 与表里 {actual} 行不一致",
            )
        q25, q50, q75 = (
            stats.get("q25"),
            stats.get("q50"),
            stats.get("q75"),
        )
        if any(value is None for value in (q25, q50, q75)):
            continue
        try:
            ordered = float(q25) <= float(q50) <= float(q75)
        except (TypeError, ValueError):
            return _table_error("table_quantiles", f"{output} 的 {label} 分位数不是数")
        if not ordered:
            return _table_error(
                "table_quantiles",
                f"{output} 的 {label} 分位数顺序不对：{q25}、{q50}、{q75}",
            )

    sources = payload.get("sources")
    if not isinstance(sources, list):
        return _table_error("table_provenance", f"{output} 没有写来源句柄")
    known = {
        str(getattr(entry, "handle", "") or "")
        for entry in entries
        if getattr(entry, "handle", None) is not None
    }
    if known:
        missing = [str(item) for item in sources if str(item) and str(item) not in known]
        if missing:
            return _table_error(
                "table_provenance",
                f"{output} 的来源不在登记表里：{'、'.join(missing)}",
            )
    return None


def verify(output: str, *, ledger: Any = None, workspace: Path | None = None) -> Finding | None:
    """验一个交付物。返回发现或 None；`manual` 一律返回 None（不算失败）。"""
    contract = contract_for(output)
    if contract.kind == MANUAL:
        return None
    if contract.kind == "handle":
        return verify_handle(
            output,
            ledger=ledger,
            kind=contract.target,
            meta_kind=contract.meta_kind,
        )
    if contract.kind == "path":
        return verify_path(output, workspace=workspace, path=contract.target)
    if contract.kind == "table":
        return verify_table(output, ledger=ledger)
    return Finding(
        validator=NAME,
        code="bad_contract",
        message=f"{output} 的合同写法不认识：{contract.kind}",
        severity="warn",
    )
