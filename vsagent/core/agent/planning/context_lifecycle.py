"""RT5-S04 任务内上下文生命周期（C4 v1.0.0）。

按任务状态维护上下文项，而不是等窗口耗尽再裁剪：
- C4 字段冻结为 ``source_id``/``version``/``kind``/``status``/``relevance``/
  ``recoverable``/``superseded_by``/``reason``；
- 只有明确替代关系、成功重试、正式结果已保存（以及撤权）才改变状态；
  冲突证据保持双方 active，不自动归为旧版；
- 组装前固定用户约束、当前任务、输入身份、未解决异常、关键引用与工具
  调用/返回配对；只折叠可恢复的旧版本与已解决流水，保留简明结论、适用
  条件、版本和恢复入口；
- 恢复受权限、版本、过期、撤权与跨任务约束；用户要求重新执行时不得
  用旧答案冒充本次结果。

本模块不直接修改共享入口；P10 通过 ``prepare_context_lifecycle`` 接入
``ContextAssembler`` 与 ``AgentLoop``。所有夹具与取证均为合成数据。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from vsagent.core.models import Part, PartType, Session, ToolStatus

CONTRACT_VERSION = "rt5-parallel-contracts/1.0.0"
CONTEXT_ITEM_SCHEMA = "C4 v1.0.0"

STATUS_ACTIVE = "active"
STATUS_RESOLVED = "resolved"
STATUS_SUPERSEDED = "superseded"
STATUS_ARCHIVED = "archived"
STATUS_INVALIDATED = "invalidated"
STATUSES = (
    STATUS_ACTIVE,
    STATUS_RESOLVED,
    STATUS_SUPERSEDED,
    STATUS_ARCHIVED,
    STATUS_INVALIDATED,
)
NON_ACTIVE_STATUSES = frozenset(STATUSES) - {STATUS_ACTIVE}

RELEVANCE_CURRENT = "current"
RELEVANCE_SUPPORTING = "supporting"
RELEVANCE_HISTORICAL = "historical"
RELEVANCE_NONE = "none"
RELEVANCES = (
    RELEVANCE_CURRENT,
    RELEVANCE_SUPPORTING,
    RELEVANCE_HISTORICAL,
    RELEVANCE_NONE,
)

EVIDENCE_EXPLICIT_SUPERSESSION = "explicit_supersession"
EVIDENCE_SUCCESSFUL_RETRY = "successful_retry"
EVIDENCE_FORMAL_RESULT_SAVED = "formal_result_saved"
EVIDENCE_PERMISSION_REVOKED = "permission_revoked"
EVIDENCE_KINDS = (
    EVIDENCE_EXPLICIT_SUPERSESSION,
    EVIDENCE_SUCCESSFUL_RETRY,
    EVIDENCE_FORMAL_RESULT_SAVED,
    EVIDENCE_PERMISSION_REVOKED,
)

# 折叠占位行前缀与 ``planning.context.TOOL_ARCHIVE_MARK`` 同源；loop 的
# 请求注入计量据此把折叠结果标为 archived。
FOLD_MARK = "（输出已归档："
CONTEXT_LIFECYCLE_NOTICE = (
    "优先使用当前有效结果。已解决的过程可通过记录按需回看。旧版本只用于追溯，"
    "不代表最新结论。来源相互冲突时保留差异，核对会改变判断的证据。"
    "用户要求复查原文时，恢复指定范围并标明版本。"
)
_LARGE_INPUT_KEYS = ("content", "patch", "text", "code", "body", "script")
_RECORD_EXCERPT = 160


class ContextLifecycleError(ValueError):
    """上下文项注册或状态转换违反 C4 契约。"""


class ContextTransitionError(ContextLifecycleError):
    """缺少合法证据、版本不符或冲突项被自动改状态。"""


class RecoveryError(ContextLifecycleError):
    """恢复参数或权限校验失败。"""


def _digest(value: Any, size: int = 16) -> str:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:size]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _one_line(text: str, limit: int = 160) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(1, limit - 1)] + "…"


@dataclass(frozen=True)
class ContextItem:
    """C4 上下文项。字段与顺序与共享契约一致。"""

    source_id: str
    version: str
    kind: str
    status: str = STATUS_ACTIVE
    relevance: str = RELEVANCE_SUPPORTING
    recoverable: bool = True
    superseded_by: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "version": self.version,
            "kind": self.kind,
            "status": self.status,
            "relevance": self.relevance,
            "recoverable": bool(self.recoverable),
            "superseded_by": self.superseded_by,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ContextItem":
        item = cls(
            source_id=str(value.get("source_id") or ""),
            version=str(value.get("version") or ""),
            kind=str(value.get("kind") or ""),
            status=str(value.get("status") or STATUS_ACTIVE),
            relevance=str(value.get("relevance") or RELEVANCE_SUPPORTING),
            recoverable=bool(value.get("recoverable", True)),
            superseded_by=(
                str(value["superseded_by"])
                if value.get("superseded_by") is not None
                else None
            ),
            reason=str(value.get("reason") or ""),
        )
        validate_item(item.to_dict())
        return item

    def as_dict(self) -> dict[str, Any]:
        return self.to_dict()


def validate_item(item: Mapping[str, Any]) -> dict[str, Any]:
    """校验 C4 冻结字段与不变量；返回规范化字典。"""
    source_id = str(item.get("source_id") or "").strip()
    version = str(item.get("version") or "").strip()
    kind = str(item.get("kind") or "").strip()
    status = str(item.get("status") or "")
    relevance = str(item.get("relevance") or "")
    reason = str(item.get("reason") or "")
    superseded_by = item.get("superseded_by")
    if not source_id or not version or not kind:
        raise ContextLifecycleError("source_id/version/kind 必填")
    if status not in STATUSES:
        raise ContextLifecycleError(f"未知状态：{status!r}")
    if relevance not in RELEVANCES:
        raise ContextLifecycleError(f"未知相关性：{relevance!r}")
    if status != STATUS_ACTIVE and not reason.strip():
        raise ContextLifecycleError("非 active 状态必须有 reason")
    if status == STATUS_SUPERSEDED:
        if not superseded_by or str(superseded_by).strip() in ("", source_id):
            raise ContextTransitionError("superseded 必须给出不同的 superseded_by")
        superseded_by = str(superseded_by).strip()
    elif superseded_by not in (None, ""):
        raise ContextLifecycleError("仅 superseded 状态可填写 superseded_by")
    else:
        superseded_by = None
    return {
        "source_id": source_id,
        "version": version,
        "kind": kind,
        "status": status,
        "relevance": relevance,
        "recoverable": bool(item.get("recoverable", True)),
        "superseded_by": superseded_by,
        "reason": reason,
    }


@dataclass
class ItemMeta:
    """生命周期内部元数据；不进入 C4 ``items()`` 契约形状。"""

    session_id: str = ""
    task_id: str = ""
    attempt: int = 0
    step_no: int = 0
    message_index: int = -1
    part_index: int = -1
    part_id: str = ""
    result_id: str = ""
    expiry: str = ""
    summary: str = ""
    conditions: str = ""
    recovery_ref: str = ""
    pinned: bool = False
    revoked: bool = False
    conflict: bool = False
    formal_saved: bool = False
    reliable_summary: bool = False
    unresolved: bool = False
    delivered: bool = False
    output_digest: str = ""
    call_key: str = ""
    target_path: str = ""
    target_paths: list[str] = field(default_factory=list)
    fold_reason: str = ""
    tool_name: str = ""
    tool_status: str = ""


@dataclass(frozen=True)
class ConflictRecord:
    key: str
    source_a: str
    version_a: str
    value_a: Any
    source_b: str
    version_b: str
    value_b: Any
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "source_a": self.source_a,
            "version_a": self.version_a,
            "value_a": self.value_a,
            "source_b": self.source_b,
            "version_b": self.version_b,
            "value_b": self.value_b,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class FoldPlan:
    source_id: str
    version: str
    kind: str
    status: str
    relevance: str
    part_id: str
    step_no: int
    status_reason: str
    superseded_by: str | None
    summary: str
    conditions: str
    recovery_entry: str
    result_id: str = ""
    fold_call_args: bool = False
    content_line: str = ""
    hidden_body: str = ""
    remove: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "version": self.version,
            "kind": self.kind,
            "status": self.status,
            "step_no": self.step_no,
            "superseded_by": self.superseded_by,
            "reason": self.status_reason,
            "summary": self.summary,
            "conditions": self.conditions,
            "recovery_entry": self.recovery_entry,
            "result_id": self.result_id,
            "fold_call_args": self.fold_call_args,
            "remove": self.remove,
        }


@dataclass
class PinnedContext:
    constraints: list[str] = field(default_factory=list)
    goal: str = ""
    todo: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    input_identity: list[dict[str, Any]] = field(default_factory=list)
    unresolved_exceptions: list[str] = field(default_factory=list)
    key_refs: list[str] = field(default_factory=list)
    current_user_text: str = ""
    protected_source_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "constraints": list(self.constraints),
            "goal": self.goal,
            "todo": list(self.todo),
            "blockers": list(self.blockers),
            "input_identity": [dict(row) for row in self.input_identity],
            "unresolved_exceptions": list(self.unresolved_exceptions),
            "key_refs": list(self.key_refs),
            "current_user_text": self.current_user_text,
            "protected_source_ids": list(self.protected_source_ids),
        }


@dataclass(frozen=True)
class RecoveryResult:
    ok: bool
    output: str = ""
    denied_reason: str = ""
    note: str = ""
    reexecute_required: bool = False
    source_id: str = ""
    version: str = ""
    status: str = ""
    superseded_by: str | None = None
    audit: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "output": self.output,
            "denied_reason": self.denied_reason,
            "note": self.note,
            "reexecute_required": self.reexecute_required,
            "source_id": self.source_id,
            "version": self.version,
            "status": self.status,
            "superseded_by": self.superseded_by,
            "audit": dict(self.audit),
        }


@dataclass
class LifecycleContext:
    lifecycle: "ContextLifecycle"
    pinned: PinnedContext
    fold_by_part_id: dict[str, FoldPlan]
    remove_part_ids: set[str]
    folded_plans: list[FoldPlan]
    conflicts: list[ConflictRecord]
    status_counts: dict[str, int]
    skipped: list[dict[str, str]] = field(default_factory=list)
    remove_plans: list[FoldPlan] = field(default_factory=list)

    @property
    def has_activity(self) -> bool:
        return bool(self.folded_plans or self.remove_part_ids or self.conflicts)

    def notice(self) -> str:
        if not self.folded_plans and not self.remove_part_ids:
            return ""
        entries = []
        for plan in self.folded_plans:
            label = f"step {plan.step_no}" if plan.step_no else plan.source_id
            status = plan.status
            if plan.superseded_by:
                status += f"→{plan.superseded_by}"
            entries.append(f"{label}({status}；{plan.recovery_entry})")
        if not entries:
            return ""
        return (
            "（上下文状态提示："
            + CONTEXT_LIFECYCLE_NOTICE
            + " 本步已折叠："
            + "、".join(entries[:8])
            + ("等" if len(entries) > 8 else "")
            + "）"
        )

    def metrics(self) -> dict[str, Any]:
        return {
            "contract": CONTEXT_ITEM_SCHEMA,
            "status_counts": dict(self.status_counts),
            "folded": len(self.folded_plans),
            "folded_source_ids": [
                plan.part_id or plan.source_id for plan in self.folded_plans
            ],
            "removed": len(self.remove_part_ids),
            "removed_source_ids": sorted(self.remove_part_ids),
            "conflicts": len(self.conflicts),
            "conflict_keys": [record.key for record in self.conflicts],
            "fold_reasons": self._fold_reason_counts(),
            "pinned": {
                "constraints": len(self.pinned.constraints),
                "unresolved": len(self.pinned.unresolved_exceptions),
                "key_refs": len(self.pinned.key_refs),
                "inputs": len(self.pinned.input_identity),
            },
            "skipped": list(self.skipped),
        }

    def _fold_reason_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for plan in self.folded_plans:
            meta = self.lifecycle.meta(plan.source_id, plan.version)
            reason = str(meta.fold_reason if meta is not None else "").strip()
            if not reason and meta is not None and meta.revoked:
                reason = "permission_revoked"
            if not reason:
                reason = "other"
            counts[reason] = counts.get(reason, 0) + 1
        return dict(sorted(counts.items()))


def _part_tool_version(part: Part) -> str:
    payload = {
        "tool": part.tool_name,
        "input": part.tool_input or {},
        "status": part.tool_status.value if part.tool_status else "",
        "output": part.tool_output or "",
    }
    return "v:" + _digest(payload)


def _call_key(part: Part) -> str:
    return _digest({"tool": part.tool_name, "input": part.tool_input or {}})


def _output_digest(part: Part) -> str:
    return _digest(part.tool_output or "")


def _normalize_target_path(raw: Any) -> str:
    """把工具路径统一成 work/... 或 outputs/... 的相对视图。"""
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    while "//" in text:
        text = text.replace("//", "/")
    while text.startswith("./"):
        text = text[2:]
    for marker in ("/work/", "/outputs/"):
        index = text.find(marker)
        if index >= 0:
            return text[index + 1 :]
    while text.startswith("../"):
        text = text[3:]
    return text


def _meta_path_values(meta_raw: Mapping[str, Any], key: str) -> list[str]:
    value = meta_raw.get(key) if isinstance(meta_raw, Mapping) else None
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple, set)):
        values = [str(item) for item in value]
    else:
        values = []
    out: list[str] = []
    for item in values:
        path = _normalize_target_path(item)
        if path and path not in out:
            out.append(path)
    return out


def _target_paths(part: Part) -> list[str]:
    """一个工具项写入/修改的规范化路径列表。

    bash 的路径来自快照写回的 ``output_paths`` / ``work_paths``；其他工具
    继续使用输入 path 或 file_path。保留列表而不是只取一个路径，避免多文件
    调用因一个文件更新就整项被替代。
    """
    meta_raw = part.tool_meta if isinstance(part.tool_meta, dict) else {}
    if part.tool_name == "bash":
        paths: list[str] = []
        for key in ("output_paths", "work_paths"):
            for path in _meta_path_values(meta_raw, key):
                if path not in paths:
                    paths.append(path)
        return paths
    paths = []
    raw: Any = ""
    if isinstance(part.tool_input, dict):
        raw = (
            part.tool_input.get("path")
            or part.tool_input.get("filePath")
            or part.tool_input.get("file_path")
            or ""
        )
    if not raw:
        raw = part.file_path or ""
    path = _normalize_target_path(raw)
    if path:
        paths.append(path)
    for item in _meta_path_values(meta_raw, "target_paths"):
        if item not in paths:
            paths.append(item)
    return paths


def _target_path(part: Part) -> str:
    """兼容旧调用方：返回主路径；bash 优先 outputs/，否则按快照路径顺序。"""
    paths = _target_paths(part)
    if not paths:
        return ""
    if part.tool_name == "bash":
        for path in paths:
            if path.startswith("outputs/"):
                return path
    return paths[0]


def _result_ref_of(meta_raw: Mapping[str, Any]) -> Mapping[str, Any]:
    """C3 结果引用：P10 起由 ResultStore.record_part 写入嵌套的 tool_meta.result。"""
    ref = meta_raw.get("result") if isinstance(meta_raw, Mapping) else None
    return ref if isinstance(ref, Mapping) else {}


def _meta_field(
    meta_raw: Mapping[str, Any],
    result_ref: Mapping[str, Any],
    key: str,
    default: Any = None,
) -> Any:
    """读扁平字段；缺失时回退到嵌套结果引用，兼容既有测试桩。"""
    if isinstance(meta_raw, Mapping) and meta_raw.get(key) is not None:
        return meta_raw.get(key)
    if isinstance(result_ref, Mapping) and result_ref.get(key) is not None:
        return result_ref.get(key)
    return default


def _formal_result_signal(
    part: Part, meta_raw: Mapping[str, Any], result_ref: Mapping[str, Any]
) -> bool:
    """正式结果证据：显式标记、显式来源关系，或确实保存交付物的成功调用。

    注意不能把任何 ``stored=True`` 都当成正式结果——那是“有结果引用、可恢复”，
    不是“这份结果已被正式交付采用”；否则每个工具结果都会被固定住而无法折叠。
    """
    if meta_raw.get("formal_result") is True or result_ref.get("formal_result") is True:
        return True
    if str(meta_raw.get("resolves_source") or "").strip():
        return True
    if part.tool_status is not ToolStatus.COMPLETED:
        return False
    if part.tool_name == "register_artifact":
        return True
    if part.tool_name in ("write", "patch"):
        path = _target_path(part)
        if path and "/outputs/" in f"/{path}":
            return True
    # bash 写入 outputs/ 只是文件变更证据（wrote_outputs）；没有显式 formal
    # 标记或 resolves_source 时，不能把任意脚本输出当成正式交付采用，
    # 否则会固定大量中间文件并错误触发来源解析。
    return False


def _part_reference_tokens(part: Part) -> set[str]:
    """一个历史工具项可被显式引用的标识集合（part id、handle、result_id）。"""
    tokens = {str(getattr(part, "id", "") or "")}
    meta = part.tool_meta if isinstance(part.tool_meta, dict) else {}
    result_ref = _result_ref_of(meta)
    for key in ("handle", "ref", "artifact_ref", "result_id", "input_slot"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            tokens.add(value.strip())
    for key in ("handles", "refs", "artifact_refs"):
        values = meta.get(key)
        if isinstance(values, (list, tuple, set)):
            tokens.update(str(item).strip() for item in values if str(item).strip())
    if result_ref:
        for key in ("result_id", "read_handle", "call_id"):
            value = result_ref.get(key)
            if isinstance(value, str) and value.strip():
                tokens.add(value.strip())
    tokens.discard("")
    return tokens


_DERIVED_PATH_TOOLS = ("read", "write", "patch", "load_structure")


def explicit_derived_sources(part: Part, prior_parts: Sequence[Part]) -> list[str]:
    """从显式参数/结果句柄/文件路径指向的历史调用，返回 ``tool:<part_id>`` 列表。

    只认结构化关系：工具的 parents/derived_from 参数、结果 meta 里的显式
    derived_from、同路径文件依赖。不比较命令文本或输出相似度。
    """
    refs: list[str] = []
    seen: set[str] = set()

    def add(prior: Part) -> None:
        part_id = str(getattr(prior, "id", "") or "")
        if not part_id or part_id == str(getattr(part, "id", "") or ""):
            return
        source_id = f"tool:{part_id}"
        if source_id in seen:
            return
        seen.add(source_id)
        refs.append(source_id)

    meta = part.tool_meta if isinstance(part.tool_meta, dict) else {}
    tool_input = part.tool_input if isinstance(part.tool_input, dict) else {}
    raw_values: list[Any] = []
    for source in (
        meta.get("derived_from"),
        meta.get("sources"),
        tool_input.get("derived_from"),
        tool_input.get("parents"),
    ):
        if isinstance(source, str):
            raw_values.append(source)
        elif isinstance(source, (list, tuple, set)):
            raw_values.extend(source)

    tokens_by_part = [
        (prior, _part_reference_tokens(prior))
        for prior in prior_parts
        if getattr(prior, "id", "") and getattr(prior, "id", "") != getattr(part, "id", "")
    ]
    for raw in raw_values:
        value = str(raw or "").strip()
        if not value:
            continue
        for prior, tokens in tokens_by_part:
            if value in tokens or value == f"tool:{prior.id}":
                add(prior)
                break

    if part.tool_name in _DERIVED_PATH_TOOLS:
        path = _target_path(part)
        if path:
            match: Part | None = None
            for prior in prior_parts:
                if prior.tool_status is not ToolStatus.COMPLETED:
                    continue
                if prior.tool_name not in _DERIVED_PATH_TOOLS:
                    continue
                if _target_path(prior) == path:
                    match = prior
            if match is not None:
                add(match)
    return refs


def resolve_sources(
    lifecycle: ContextLifecycle,
    source_ids: Iterable[Any],
    *,
    resolved_by: str,
    reason: str = "",
    evidence: str = EVIDENCE_FORMAL_RESULT_SAVED,
    reason_code: str = "",
) -> list[str]:
    """把正式结果显式覆盖的上游过程项转为 resolved；固定/冲突/未解决项不动。

    只改状态，不生成折叠内容：后续 ``fold_plans`` 仍按可恢复、非固定、非冲突
    过滤，并保留摘要、适用条件、版本与恢复入口。
    """
    resolved: list[str] = []
    for raw in source_ids or ():
        value = str(raw or "").strip()
        if not value:
            continue
        source_id = value
        if lifecycle.item(source_id) is None and not value.startswith("tool:"):
            candidate = f"tool:{value}"
            if lifecycle.item(candidate) is not None:
                source_id = candidate
        item = lifecycle.item(source_id)
        if item is None or item.kind != "tool_result" or item.status != STATUS_ACTIVE:
            continue
        meta = lifecycle.meta(item.source_id, item.version) or ItemMeta()
        if meta.conflict or meta.pinned or meta.revoked or meta.unresolved:
            continue
        if not item.recoverable:
            continue
        try:
            lifecycle.transition(
                item.source_id,
                item.version,
                STATUS_RESOLVED,
                reason or f"正式结果已保存并覆盖该过程：{resolved_by}",
                evidence={"kind": evidence},
            )
        except ContextTransitionError:
            continue
        lifecycle.update_meta(
            item.source_id,
            item.version,
            unresolved=False,
            fold_reason=reason_code or "formal_result",
        )
        resolved.append(item.source_id)
    return resolved


def _conditions_of(part: Part) -> str:
    if not isinstance(part.tool_input, dict):
        return ""
    small: dict[str, Any] = {}
    for key, value in part.tool_input.items():
        if key in _LARGE_INPUT_KEYS:
            continue
        if isinstance(value, (str, int, float, bool)) and len(str(value)) <= 80:
            small[key] = value
        elif isinstance(value, (list, tuple, dict)):
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
            if len(encoded) <= 100:
                small[key] = value
    if not small:
        return ""
    return _one_line(json.dumps(small, ensure_ascii=False, sort_keys=True), 160)


def _extract_summary(part: Part, meta_raw: Mapping[str, Any]) -> tuple[str, bool]:
    summary = str(meta_raw.get("summary") or "").strip()
    if summary:
        return _one_line(summary, 160), True
    handle = str(meta_raw.get("handle") or "").strip()
    if handle:
        counts = meta_raw.get("counts")
        extra = f"；{_one_line(_canonical(counts), 60)}" if counts else ""
        return _one_line(handle + extra, 160), True
    if part.tool_status is ToolStatus.FAILED:
        detail = _extract_exception(part)
        if detail:
            return detail, True
    output = part.tool_output or ""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    key_markers = (
        "结论", "结果", "通过", "失败", "错误", "Error", "Exception",
        "ValueError", "Traceback", "obj_", "UNIQUE", "RESULT", "distance",
    )
    picked = [line for line in lines if any(token in line for token in key_markers)]
    if part.tool_name == "bash" and part.tool_status is ToolStatus.COMPLETED:
        paths: list[str] = []
        for key in ("changed_paths", "work_paths", "output_paths", "changed_files"):
            for item in _meta_path_values(meta_raw, key):
                if item not in paths:
                    paths.append(item)
        if paths:
            path_text = "写入/修改：" + "、".join(paths[:3])
            if len(paths) > 3:
                path_text += f" 等 {len(paths)} 个"
            if picked:
                path_text = f"{path_text}；{picked[0]}"
            return _one_line(path_text, 160), True
    if not lines:
        return "", False
    text = picked[0] if picked else lines[0]
    return _one_line(text, 160), bool(picked)


# 收束阶段拒绝工具调用时写进 tool_output 的临时提示。它们不是任务本身的
# 未解决异常，不能进固定块，也不能被 verify_visibility 当成缺失的固定信息。
_TRANSIENT_FAILURE_PREFIXES = (
    "本轮步数快用完了，",
    "最近连续多步只有查询、没有新产物，本轮收束：",
)


def _is_transient_failure(part: Part) -> bool:
    meta = part.tool_meta if isinstance(part.tool_meta, dict) else {}
    if meta.get("closing") is True:
        return True
    text = str(part.tool_output or "").lstrip()
    return any(text.startswith(prefix) for prefix in _TRANSIENT_FAILURE_PREFIXES)


def _extract_exception(part: Part) -> str:
    output = part.tool_output or ""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in reversed(lines):
        if any(
            token in line
            for token in ("Error", "Exception", "Traceback", "失败", "错误", "缺少", "缺")
        ):
            return _one_line(line, 140)
    return _one_line(lines[0], 140) if lines else ""


def _extract_facts(part: Part, meta_raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从结构化工具输出读取对象/字段/值；解析不了就不猜。"""
    facts: list[dict[str, Any]] = []

    def collect(raw: Any, defaults: Mapping[str, Any] | None = None) -> None:
        defaults = defaults or {}
        if isinstance(raw, list):
            for row in raw:
                collect(row, defaults)
            return
        if not isinstance(raw, dict):
            return
        nested = (
            raw.get("objects")
            or raw.get("results")
            or raw.get("facts")
            or raw.get("records")
        )
        if isinstance(nested, list):
            child_defaults = {
                "condition": raw.get("condition", defaults.get("condition", "")),
                "document_version": raw.get(
                    "version", defaults.get("document_version", "")
                ),
                "supersedes": raw.get("supersedes", defaults.get("supersedes")),
            }
            for row in nested:
                collect(row, child_defaults)
            return
        object_key = raw.get("object_key") or raw.get("objectKey")
        field_name = raw.get("field")
        if object_key and field_name and "value" in raw:
            facts.append(
                {
                    "object_key": str(object_key),
                    "field": str(field_name),
                    "condition": str(
                        raw.get("condition", defaults.get("condition", "")) or ""
                    ),
                    "value": raw.get("value"),
                    "supersedes": raw.get(
                        "supersedes", defaults.get("supersedes")
                    ),
                    "document_version": str(
                        raw.get(
                            "version", defaults.get("document_version", "")
                        )
                        or ""
                    ),
                }
            )

    meta_facts = meta_raw.get("facts")
    if meta_facts is not None:
        collect(meta_facts)
    text = (part.tool_output or "").strip()
    if text:
        try:
            collect(json.loads(text))
        except (ValueError, TypeError):
            pass
    return facts


def _expired(expiry: str, now: float | None = None) -> bool:
    if not expiry:
        return False
    try:
        stamp = expiry.replace("Z", "+00:00")
        when = datetime.fromisoformat(stamp)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        current = (
            datetime.fromtimestamp(now, tz=timezone.utc)
            if now is not None
            else datetime.now(timezone.utc)
        )
        return current >= when
    except (ValueError, TypeError, OverflowError):
        return False


class ContextLifecycle:
    """C4 上下文项状态机（内存、按会话/任务内使用，不落盘第二套结果库）。"""

    def __init__(self, session_id: str = "", task_id: str = "", attempt: int = 0) -> None:
        self.session_id = str(session_id or "")
        self.task_id = str(task_id or "")
        self.attempt = int(attempt or 0)
        self._items: dict[tuple[str, str], ContextItem] = {}
        self._order: list[tuple[str, str]] = []
        self._meta: dict[tuple[str, str], ItemMeta] = {}
        self._conflicts: list[ConflictRecord] = []
        self._audit: list[dict[str, Any]] = []
        self._seq = 0

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _audit_event(self, **fields: Any) -> dict[str, Any]:
        event = {"seq": self._next_seq(), **fields}
        self._audit.append(event)
        return event

    def items(self) -> list[dict[str, Any]]:
        """按 C4 冻结形状返回全部上下文项。"""
        return [self._items[key].to_dict() for key in self._order]

    def item_objects(self) -> list[ContextItem]:
        return [self._items[key] for key in self._order]

    def item(self, source_id: str, version: str | None = None) -> ContextItem | None:
        if version is not None:
            return self._items.get((source_id, version))
        for key in reversed(self._order):
            if key[0] == source_id:
                return self._items[key]
        return None

    def meta(self, source_id: str, version: str | None = None) -> ItemMeta | None:
        if version is not None:
            return self._meta.get((source_id, version))
        item = self.item(source_id)
        if item is None:
            return None
        return self._meta.get((item.source_id, item.version))

    def _find_target(self, superseded_by: str) -> tuple[str, str] | None:
        raw = str(superseded_by or "").strip()
        if not raw:
            return None
        if "@" in raw:
            source, _, version = raw.partition("@")
            key = (source.strip(), version.strip())
            return key if key in self._items else None
        for key in reversed(self._order):
            if key[0] == raw:
                return key
        return None

    def register(
        self,
        source_id: str,
        version: str,
        kind: str,
        *,
        status: str = STATUS_ACTIVE,
        relevance: str = RELEVANCE_SUPPORTING,
        recoverable: bool = True,
        superseded_by: str | None = None,
        reason: str = "",
        meta: ItemMeta | None = None,
    ) -> dict[str, Any]:
        data = validate_item(
            {
                "source_id": source_id,
                "version": version,
                "kind": kind,
                "status": status,
                "relevance": relevance,
                "recoverable": recoverable,
                "superseded_by": superseded_by,
                "reason": reason,
            }
        )
        key = (data["source_id"], data["version"])
        if key in self._items:
            existing = self._items[key]
            # 同一版本不悄悄覆盖状态；只允许收窄可恢复性或更新相关性/元数据。
            merged_recoverable = existing.recoverable and bool(data["recoverable"])
            if merged_recoverable != existing.recoverable:
                existing = replace(existing, recoverable=merged_recoverable)
                self._items[key] = existing
            if data["relevance"] != existing.relevance and existing.status == STATUS_ACTIVE:
                existing = replace(existing, relevance=data["relevance"])
                self._items[key] = existing
            if meta is not None:
                self._meta[key] = self._merge_meta(self._meta.get(key), meta)
            return existing.to_dict()
        item = ContextItem(**data)
        self._items[key] = item
        self._order.append(key)
        self._meta[key] = meta or ItemMeta()
        self._audit_event(
            action="register",
            source_id=item.source_id,
            version=item.version,
            kind=item.kind,
            status=item.status,
            relevance=item.relevance,
        )
        return item.to_dict()

    @staticmethod
    def _merge_meta(old: ItemMeta | None, new: ItemMeta) -> ItemMeta:
        if old is None:
            return new
        merged = replace(old)
        for field_name in (
            "session_id", "task_id", "step_no", "message_index", "part_index",
            "part_id", "result_id", "expiry", "summary", "conditions",
            "recovery_ref", "output_digest", "call_key", "target_path",
            "fold_reason", "tool_name", "tool_status",
        ):
            value = getattr(new, field_name)
            if value not in ("", -1, None):
                setattr(merged, field_name, value)
        if new.target_paths:
            merged.target_paths = list(new.target_paths)
        if new.attempt:
            merged.attempt = new.attempt
        for flag in (
            "pinned", "revoked", "conflict", "formal_saved",
            "reliable_summary", "unresolved", "delivered",
        ):
            if getattr(new, flag):
                setattr(merged, flag, True)
        return merged

    def update_meta(self, source_id: str, version: str, **changes: Any) -> None:
        key = (source_id, version)
        if key not in self._meta:
            return
        meta = self._meta[key]
        for name, value in changes.items():
            if hasattr(meta, name):
                setattr(meta, name, value)

    def transition(
        self,
        source_id: str,
        version: str,
        status: str,
        reason: str,
        superseded_by: str | None = None,
        *,
        evidence: str | Mapping[str, Any] | None = None,
        actor: str = "",
        request_id: str = "",
        allow_conflict: bool = False,
    ) -> dict[str, Any]:
        """按证据转换状态；证据不合法则保持原状态并报错。"""
        key = (str(source_id), str(version))
        item = self._items.get(key)
        if item is None:
            raise ContextTransitionError(f"未知上下文项：{source_id}@{version}")
        if status not in NON_ACTIVE_STATUSES:
            raise ContextTransitionError(f"不支持转换到 {status!r}")
        if not str(reason or "").strip():
            raise ContextTransitionError("状态转换必须给出 reason")
        if isinstance(evidence, Mapping):
            evidence_kind = str(evidence.get("kind") or "")
            evidence_dict: dict[str, Any] = dict(evidence)
        else:
            evidence_kind = str(evidence or "")
            evidence_dict = {}
        if evidence_kind not in EVIDENCE_KINDS:
            raise ContextTransitionError(
                "缺少合法证据：仅 explicit_supersession / successful_retry / "
                "formal_result_saved / permission_revoked 可改变状态"
            )
        meta = self._meta.setdefault(key, ItemMeta())
        if meta.conflict and not allow_conflict and not evidence_dict.get("resolves_conflict"):
            if evidence_kind != EVIDENCE_PERMISSION_REVOKED:
                raise ContextTransitionError(
                    "冲突证据不得自动归为旧版；请保留差异并等待明确核对"
                )
        if evidence_kind == EVIDENCE_PERMISSION_REVOKED:
            if status != STATUS_INVALIDATED:
                raise ContextTransitionError("撤权只能转为 invalidated")
            superseded_by = None
        else:
            if item.status != STATUS_ACTIVE:
                if item.status == status and item.superseded_by == superseded_by:
                    return item.to_dict()
                raise ContextTransitionError(
                    f"仅 active 项可按任务证据转换：当前 {item.status}"
                )
            if status == STATUS_SUPERSEDED:
                if evidence_kind != EVIDENCE_EXPLICIT_SUPERSESSION:
                    raise ContextTransitionError("superseded 需要明确替代关系证据")
                target = self._find_target(str(superseded_by or ""))
                if target is None:
                    raise ContextTransitionError(f"替代项目不存在：{superseded_by}")
                if target == key:
                    raise ContextTransitionError("不能替代自身")
            elif superseded_by not in (None, ""):
                raise ContextTransitionError("非 superseded 状态不得填写 superseded_by")
        data = validate_item(
            {
                "source_id": item.source_id,
                "version": item.version,
                "kind": item.kind,
                "status": status,
                "relevance": item.relevance,
                "recoverable": (
                    False
                    if evidence_kind == EVIDENCE_PERMISSION_REVOKED
                    else item.recoverable
                ),
                "superseded_by": None if status != STATUS_SUPERSEDED else superseded_by,
                "reason": reason,
            }
        )
        updated = ContextItem(**data)
        self._items[key] = updated
        if evidence_kind == EVIDENCE_PERMISSION_REVOKED:
            meta.revoked = True
        self._audit_event(
            action="transition",
            source_id=item.source_id,
            version=item.version,
            from_status=item.status,
            to_status=updated.status,
            reason=updated.reason,
            evidence=evidence_kind,
            superseded_by=updated.superseded_by,
            actor=actor,
            request_id=request_id,
        )
        return updated.to_dict()

    def revoke(
        self,
        source_id: str,
        version: str | None = None,
        reason: str = "permission_revoked",
        *,
        request_id: str = "",
    ) -> dict[str, Any]:
        item = self.item(source_id, version)
        if item is None:
            raise ContextTransitionError(f"未知上下文项：{source_id}")
        return self.transition(
            item.source_id,
            item.version,
            STATUS_INVALIDATED,
            reason,
            evidence={"kind": EVIDENCE_PERMISSION_REVOKED},
            request_id=request_id,
        )

    def record_conflict(
        self,
        key: str,
        left: tuple[str, str],
        value_left: Any,
        right: tuple[str, str],
        value_right: Any,
        detail: str = "",
    ) -> ConflictRecord:
        record = ConflictRecord(
            key=str(key),
            source_a=left[0],
            version_a=left[1],
            value_a=value_left,
            source_b=right[0],
            version_b=right[1],
            value_b=value_right,
            detail=detail,
        )
        existing = {
            (row.key, row.source_a, row.version_a, row.source_b, row.version_b)
            for row in self._conflicts
        }
        marker = (
            record.key, record.source_a, record.version_a,
            record.source_b, record.version_b,
        )
        if marker not in existing:
            self._conflicts.append(record)
            for source_id, version in (left, right):
                self.update_meta(source_id, version, conflict=True)
            self._audit_event(
                action="conflict",
                key=record.key,
                source_a=record.source_a,
                version_a=record.version_a,
                source_b=record.source_b,
                version_b=record.version_b,
                detail=detail,
            )
        return record

    def conflicts(self) -> list[ConflictRecord]:
        return list(self._conflicts)

    def observe_session(
        self,
        session: Session,
        *,
        inputs: Sequence[Mapping[str, Any]] | None = None,
        result_store: Any = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """从会话与正式输入声明派生上下文项，并只按证据转换状态。

        重复调用是幂等的：同版本不覆盖状态，新版本作为新项注册；没有证据的
        项保持 active。冲突来源双方都保留 active。
        """
        sid = str(getattr(session, "id", "") or "")
        if sid and not self.session_id:
            self.session_id = sid
        task_id = str(getattr(session, "task_id", "") or "")
        attempt = int(getattr(session, "task_attempt", 0) or 0)
        if task_id and not self.task_id:
            self.task_id = task_id
        if attempt and not self.attempt:
            self.attempt = attempt

        state = getattr(session, "task_state", None)
        if state is not None and not state.is_empty():
            task_payload = {
                "goal": state.goal,
                "constraints": list(state.constraints),
                "todo": list(state.todo),
                "blockers": list(state.blockers),
                "done": list(state.done),
                "completed": list(state.completed),
            }
            task_version = "v:" + _digest(task_payload)
            task_source = f"task_state:{sid}"
            old_task = self.item(task_source)
            self.register(
                task_source,
                task_version,
                "task_state",
                relevance=RELEVANCE_CURRENT,
                recoverable=True,
                meta=ItemMeta(
                    session_id=sid,
                    task_id=task_id,
                    attempt=attempt,
                    summary=_one_line(state.goal or "任务状态", 160),
                    reliable_summary=True,
                    pinned=True,
                    tool_name="task_state",
                ),
            )
            if (
                old_task is not None
                and old_task.version != task_version
                and old_task.status == STATUS_ACTIVE
            ):
                try:
                    self.transition(
                        old_task.source_id,
                        old_task.version,
                        STATUS_SUPERSEDED,
                        "任务状态已更新为新版本",
                        task_source,
                        evidence={"kind": EVIDENCE_EXPLICIT_SUPERSESSION},
                    )
                except ContextTransitionError:
                    pass

        for row in inputs or ():
            if not isinstance(row, Mapping):
                continue
            ref = str(row.get("ref") or "").strip()
            if not ref:
                continue
            version = str(row.get("version") or "v:" + _digest(dict(row)))
            state_value = str(row.get("state") or "")
            source = f"input:{ref}"
            meta_in = ItemMeta(
                session_id=sid,
                task_id=task_id,
                attempt=attempt,
                summary=_one_line(
                    f"{ref} kind={row.get('kind', '')} purpose={row.get('purpose', '')} "
                    f"state={state_value}",
                    160,
                ),
                conditions=str(row.get("access") or ""),
                reliable_summary=True,
                pinned=True,
                tool_name="input",
            )
            old_input = self.item(source)
            self.register(
                source,
                version,
                "input",
                relevance=RELEVANCE_CURRENT,
                recoverable=(state_value != "denied"),
                meta=meta_in,
            )
            if (
                old_input is not None
                and old_input.version != version
                and old_input.status == STATUS_ACTIVE
            ):
                try:
                    self.transition(
                        old_input.source_id,
                        old_input.version,
                        STATUS_SUPERSEDED,
                        f"输入 {ref} 已更新为新版本",
                        source,
                        evidence={"kind": EVIDENCE_EXPLICIT_SUPERSESSION},
                    )
                except ContextTransitionError:
                    pass

        user_messages = [
            (index, message)
            for index, message in enumerate(getattr(session, "messages", []) or [])
            if getattr(message, "role", "") == "user"
        ]
        for order, (message_index, message) in enumerate(user_messages):
            text = "\n".join(
                part.text
                for part in message.parts
                if part.type is PartType.TEXT and part.text
            )
            if not text.strip():
                continue
            self.register(
                f"user:{message.id}",
                "v:" + _digest(text),
                "user_message",
                relevance=(
                    RELEVANCE_CURRENT
                    if order == len(user_messages) - 1
                    else RELEVANCE_SUPPORTING
                ),
                recoverable=True,
                meta=ItemMeta(
                    session_id=sid,
                    task_id=task_id,
                    attempt=attempt,
                    message_index=message_index,
                    summary=_one_line(text, 160),
                    reliable_summary=True,
                    pinned=(order == len(user_messages) - 1),
                    delivered=(order < len(user_messages) - 1),
                    tool_name="user_message",
                ),
            )

        entries: list[dict[str, Any]] = []
        step_no = 0
        for message_index, message in enumerate(getattr(session, "messages", []) or []):
            for part_index, part in enumerate(getattr(message, "parts", []) or []):
                if part.type is PartType.STEP_START:
                    step_no += 1
                    continue
                if part.type is not PartType.TOOL:
                    continue
                if part.tool_status not in (ToolStatus.COMPLETED, ToolStatus.FAILED):
                    continue
                meta_raw = part.tool_meta if isinstance(part.tool_meta, dict) else {}
                result_ref = _result_ref_of(meta_raw)
                version = _part_tool_version(part)
                source_id = f"tool:{part.id}"
                summary, reliable = _extract_summary(part, meta_raw)
                conditions = _conditions_of(part)
                source_complete = _meta_field(meta_raw, result_ref, "source_complete", True)
                locatable = meta_raw.get("original_locatable")
                explicit_recoverable: Any = _meta_field(
                    meta_raw, result_ref, "recoverable"
                )
                result_id = str(
                    _meta_field(meta_raw, result_ref, "result_id", "") or ""
                ).strip()
                stored_flag = _meta_field(meta_raw, result_ref, "stored") is True
                expiry = str(_meta_field(meta_raw, result_ref, "expiry", "") or "")
                if result_store is not None and result_id:
                    project = getattr(result_store, "project", None)
                    if callable(project):
                        try:
                            ref_now = project(result_id)
                        except KeyError:
                            ref_now = None
                            explicit_recoverable = False
                            stored_flag = False
                        except Exception:  # noqa: BLE001 - 存储异常不阻塞装配
                            ref_now = None
                        if isinstance(ref_now, Mapping):
                            if ref_now.get("source_complete") is False:
                                source_complete = False
                            if ref_now.get("recoverable") is False:
                                explicit_recoverable = False
                            if ref_now.get("stored") is False:
                                stored_flag = False
                            expiry = str(ref_now.get("expiry") or expiry)
                recoverable = not (
                    source_complete is False
                    or locatable is False
                    or explicit_recoverable is False
                )
                stored = bool(
                    stored_flag and source_complete is not False and bool(result_id)
                )
                # stored 只说明有结果引用、可恢复；正式结果标记只认显式证据或交付物。
                formal_saved = bool(
                    stored and _formal_result_signal(part, meta_raw, result_ref)
                )
                tool_status = part.tool_status.value if part.tool_status else ""
                meta = ItemMeta(
                    session_id=sid,
                    task_id=task_id,
                    attempt=attempt,
                    step_no=step_no,
                    message_index=message_index,
                    part_index=part_index,
                    part_id=part.id,
                    result_id=result_id,
                    expiry=expiry,
                    summary=summary,
                    conditions=conditions,
                    recovery_ref=(f"read_turn step={step_no}" if step_no else ""),
                    pinned=meta_raw.get("pinned") is True,
                    formal_saved=formal_saved,
                    reliable_summary=reliable,
                    unresolved=(part.tool_status is ToolStatus.FAILED),
                    output_digest=_output_digest(part),
                    call_key=_call_key(part),
                    target_path=_target_path(part),
                    target_paths=_target_paths(part),
                    tool_name=part.tool_name,
                    tool_status=tool_status,
                )
                self.register(
                    source_id,
                    version,
                    "tool_result",
                    relevance=RELEVANCE_SUPPORTING,
                    recoverable=recoverable,
                    meta=meta,
                )
                entries.append(
                    {
                        "message_index": message_index,
                        "part_index": part_index,
                        "part": part,
                        "meta_raw": meta_raw,
                        "source_id": source_id,
                        "version": version,
                        "document_version": str(
                            meta_raw.get("document_version")
                            or meta_raw.get("version")
                            or ""
                        ),
                        "tool_name": part.tool_name,
                        "tool_status": tool_status,
                        "call_key": meta.call_key,
                        "output_digest": meta.output_digest,
                        "target_path": meta.target_path,
                        "target_paths": list(meta.target_paths),
                    }
                )

        # 1) 结构化事实：显式替代可转换；数值不同的有效来源保留为冲突。
        fact_rows: list[dict[str, Any]] = []
        for entry in entries:
            if entry["tool_status"] != "completed":
                continue
            for fact in _extract_facts(entry["part"], entry["meta_raw"]):
                fact_rows.append(
                    {
                        **entry,
                        "key": (
                            f"{fact['object_key']}::{fact['field']}::"
                            f"{fact['condition']}"
                        ),
                        "value": fact["value"],
                        "supersedes": fact.get("supersedes"),
                        "document_version": (
                            fact.get("document_version")
                            or entry.get("document_version", "")
                        ),
                    }
                )
        fact_groups: dict[str, list[dict[str, Any]]] = {}
        for row in fact_rows:
            fact_groups.setdefault(row["key"], []).append(row)
        for key, rows in fact_groups.items():
            superseded_keys: set[tuple[str, str]] = set()
            for row in rows:
                declared = str(row.get("supersedes") or "").strip()
                if not declared:
                    continue
                for other in rows:
                    if other is row:
                        continue
                    candidates = {
                        other["source_id"],
                        other["version"],
                        str(other["part"].id),
                        other["target_path"],
                        str(other.get("document_version") or ""),
                    }
                    if declared not in candidates:
                        continue
                    current = self.item(other["source_id"], other["version"])
                    if current is not None and current.status == STATUS_ACTIVE:
                        try:
                            self.transition(
                                other["source_id"],
                                other["version"],
                                STATUS_SUPERSEDED,
                                f"来源显式声明替代：{declared}",
                                row["source_id"],
                                evidence={
                                    "kind": EVIDENCE_EXPLICIT_SUPERSESSION,
                                    "resolves_conflict": True,
                                },
                                allow_conflict=True,
                            )
                            self.update_meta(
                                other["source_id"],
                                other["version"],
                                fold_reason="explicit_source",
                            )
                        except ContextTransitionError:
                            pass
                    superseded_keys.add((other["source_id"], other["version"]))
            active_rows = []
            for row in rows:
                current = self.item(row["source_id"], row["version"])
                if (
                    current is not None
                    and current.status == STATUS_ACTIVE
                    and (row["source_id"], row["version"]) not in superseded_keys
                ):
                    active_rows.append(row)
            by_value: dict[str, list[dict[str, Any]]] = {}
            for row in active_rows:
                by_value.setdefault(_canonical(row["value"]), []).append(row)
            if len(by_value) > 1:
                representatives = [group[0] for group in by_value.values()]
                detail = "有效来源在同一对象字段上给出不同取值，保留差异等待核对"
                for left_index in range(len(representatives)):
                    for right_index in range(left_index + 1, len(representatives)):
                        left = representatives[left_index]
                        right = representatives[right_index]
                        self.record_conflict(
                            key,
                            (left["source_id"], left["version"]),
                            left["value"],
                            (right["source_id"], right["version"]),
                            right["value"],
                            detail=detail,
                        )

        def _is_active(entry: dict[str, Any]) -> bool:
            current = self.item(entry["source_id"], entry["version"])
            return current is not None and current.status == STATUS_ACTIVE

        def _is_conflict(entry: dict[str, Any]) -> bool:
            meta_now = self.meta(entry["source_id"], entry["version"])
            return bool(meta_now and meta_now.conflict)

        # 2) 同一路径文件的新版本：write/patch 与 bash 快照统一处理。
        # bash 可能一次改动多个文件：只有旧项的全部写入路径都被后续成功
        # 调用覆盖时才整体替代；只覆盖部分路径时保留旧项，避免隐藏其他
        # 文件的唯一内容。
        by_path: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            if entry["tool_name"] not in ("write", "patch", "bash"):
                continue
            paths = entry.get("target_paths") or (
                [entry["target_path"]] if entry.get("target_path") else []
            )
            for path_value in paths:
                by_path.setdefault(str(path_value), []).append(entry)
        entry_positions = {id(entry): index for index, entry in enumerate(entries)}
        for rows in by_path.values():
            for old in rows:
                if not _is_active(old) or _is_conflict(old):
                    continue
                old_paths = list(
                    dict.fromkeys(
                        str(item)
                        for item in (
                            old.get("target_paths")
                            or ([old["target_path"]] if old.get("target_path") else [])
                        )
                        if str(item)
                    )
                )
                if not old_paths:
                    continue
                old_pos = entry_positions.get(id(old), -1)
                cover: dict[str, dict[str, Any]] = {}
                for path_value in old_paths:
                    later = [
                        row
                        for row in by_path.get(path_value, [])
                        if entry_positions.get(id(row), -1) > old_pos
                        and row["tool_status"] == "completed"
                        and _is_active(row)
                        and not _is_conflict(row)
                    ]
                    if later:
                        cover[path_value] = later[-1]
                if len(cover) != len(old_paths):
                    continue
                new = max(
                    cover.values(),
                    key=lambda row: entry_positions.get(id(row), -1),
                )
                status = (
                    STATUS_INVALIDATED
                    if old["tool_status"] == "failed"
                    else STATUS_SUPERSEDED
                )
                paths_text = "、".join(sorted(cover))
                try:
                    self.transition(
                        old["source_id"],
                        old["version"],
                        status,
                        f"同一路径 {paths_text} 的新版本已成功写入（{new['source_id']}）",
                        new["source_id"] if status == STATUS_SUPERSEDED else None,
                        evidence={"kind": EVIDENCE_EXPLICIT_SUPERSESSION},
                    )
                    self.update_meta(
                        old["source_id"], old["version"], fold_reason="same_path"
                    )
                except ContextTransitionError:
                    pass

        # 3) 失败后同工具同参数重试成功：旧失败结果 invalidated。
        by_call: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            by_call.setdefault(entry["call_key"], []).append(entry)
        for rows in by_call.values():
            for index, old in enumerate(rows):
                if old["tool_status"] != "failed" or not _is_active(old):
                    continue
                later_ok = [
                    row
                    for row in rows[index + 1 :]
                    if row["tool_status"] == "completed" and _is_active(row)
                ]
                if not later_ok:
                    continue
                new = later_ok[0]
                try:
                    self.transition(
                        old["source_id"],
                        old["version"],
                        STATUS_INVALIDATED,
                        f"同工具同参数重试成功：{new['source_id']}",
                        evidence={"kind": EVIDENCE_SUCCESSFUL_RETRY},
                    )
                    self.update_meta(
                        old["source_id"],
                        old["version"],
                        unresolved=False,
                        fold_reason="successful_retry",
                    )
                except ContextTransitionError:
                    pass

        # 4) 同工具同参数同输出字节的重复读取：旧副本被最新副本替代。
        by_duplicate: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for entry in entries:
            if entry["tool_status"] != "completed" or not _is_active(entry):
                continue
            if _is_conflict(entry):
                continue
            by_duplicate.setdefault(
                (entry["call_key"], entry["output_digest"]), []
            ).append(entry)
        for rows in by_duplicate.values():
            active = [row for row in rows if _is_active(row)]
            if len(active) < 2:
                continue
            latest = active[-1]
            for old in active[:-1]:
                try:
                    self.transition(
                        old["source_id"],
                        old["version"],
                        STATUS_SUPERSEDED,
                        "同范围同版本重复结果已归档，保留最新副本",
                        latest["source_id"],
                        evidence={"kind": EVIDENCE_EXPLICIT_SUPERSESSION},
                    )
                    self.update_meta(
                        old["source_id"],
                        old["version"],
                        fold_reason="duplicate_read",
                    )
                except ContextTransitionError:
                    pass

        # 5) 正式结果保存后的显式来源关系：resolves_source / derived_from。
        for index, entry in enumerate(entries):
            if entry["tool_status"] != "completed":
                continue
            meta_now = self.meta(entry["source_id"], entry["version"]) or ItemMeta()
            if not meta_now.formal_saved:
                continue
            targets: list[str] = []
            resolved_ref = str(entry["meta_raw"].get("resolves_source") or "").strip()
            if resolved_ref:
                for other in entries:
                    if other is entry or not _is_active(other):
                        continue
                    if resolved_ref in (
                        other["source_id"],
                        other["version"],
                        str(other["part"].id),
                        other["target_path"],
                    ):
                        targets.append(other["source_id"])
            derived: Any = entry["meta_raw"].get("derived_from")
            if isinstance(derived, str):
                derived = [derived]
            if not isinstance(derived, (list, tuple, set)) or not derived:
                derived = explicit_derived_sources(
                    entry["part"], [row["part"] for row in entries[:index]]
                )
            targets.extend(str(item) for item in derived)
            resolve_sources(
                self,
                targets,
                resolved_by=(
                    str(entry["meta_raw"].get("result_id") or "").strip()
                    or entry["source_id"]
                ),
            )

        # 6) 相关性分类不改变状态；最新/固定/未解决项为 current。
        last_active = None
        for entry in entries:
            if _is_active(entry):
                last_active = entry
        for entry in entries:
            current = self.item(entry["source_id"], entry["version"])
            if current is None:
                continue
            meta_now = self.meta(entry["source_id"], entry["version"]) or ItemMeta()
            if current.status == STATUS_INVALIDATED and meta_now.revoked:
                relevance = RELEVANCE_NONE
            elif current.status == STATUS_ACTIVE:
                relevance = (
                    RELEVANCE_CURRENT
                    if (
                        meta_now.pinned
                        or entry is last_active
                        or entry["tool_status"] == "failed"
                    )
                    else RELEVANCE_SUPPORTING
                )
            else:
                relevance = (
                    RELEVANCE_HISTORICAL if current.recoverable else RELEVANCE_NONE
                )
            if relevance != current.relevance:
                self._items[(entry["source_id"], entry["version"])] = replace(
                    current, relevance=relevance
                )

        counts: dict[str, int] = {status: 0 for status in STATUSES}
        for item in self._items.values():
            if item.kind in ("tool_result", "task_state", "input", "user_message"):
                counts[item.status] = counts.get(item.status, 0) + 1
        return {
            "items": len(self._items),
            "status_counts": counts,
            "conflicts": len(self._conflicts),
            "entries": len(entries),
        }

    def add_audit(self, **fields: Any) -> dict[str, Any]:
        return self._audit_event(**fields)

    def audit(
        self,
        *,
        authorization: Callable[[dict[str, Any]], bool] | None = None,
        request_session_id: str | None = None,
        request_task_id: str | None = None,
    ) -> dict[str, Any]:
        """历史审计元数据访问：跨任务拒绝；撤权后仍需通过授权回调。"""
        if (
            request_session_id is not None
            and self.session_id
            and str(request_session_id) != self.session_id
        ):
            return {"allowed": False, "reason": "cross_session", "entries": []}
        if (
            request_task_id is not None
            and self.task_id
            and str(request_task_id) != self.task_id
        ):
            return {"allowed": False, "reason": "cross_task", "entries": []}
        if authorization is not None:
            allowed: list[dict[str, Any]] = []
            for entry in self._audit:
                try:
                    visible = bool(authorization(dict(entry)))
                except Exception:  # noqa: BLE001 - 审计授权失败按拒绝处理
                    visible = False
                if visible:
                    allowed.append(dict(entry))
            if self._audit and not allowed:
                return {"allowed": False, "reason": "permission_denied", "entries": []}
            return {"allowed": True, "reason": "", "entries": allowed}
        return {"allowed": True, "reason": "", "entries": [dict(row) for row in self._audit]}

    def snapshot(self) -> dict[str, Any]:
        return {
            "contract_version": CONTEXT_ITEM_SCHEMA,
            "shared_contract": CONTRACT_VERSION,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "attempt": self.attempt,
            "items": self.items(),
            "conflicts": [row.to_dict() for row in self._conflicts],
            "audit_count": len(self._audit),
        }

    def pinned_context(
        self,
        session: Session,
        *,
        inputs: Sequence[Mapping[str, Any]] | None = None,
    ) -> PinnedContext:
        state = getattr(session, "task_state", None)
        constraints = list(getattr(state, "constraints", []) or ())
        goal = str(getattr(state, "goal", "") or "")
        todo = list(getattr(state, "todo", []) or ())
        blockers = list(getattr(state, "blockers", []) or ())
        input_rows: list[dict[str, Any]] = []
        for row in inputs or ():
            if not isinstance(row, Mapping):
                continue
            ref = str(row.get("ref") or "").strip()
            if not ref:
                continue
            input_rows.append(
                {
                    "ref": ref,
                    "kind": str(row.get("kind") or ""),
                    "purpose": str(row.get("purpose") or ""),
                    "access": str(row.get("access") or ""),
                    "version": str(row.get("version") or ""),
                    "state": str(row.get("state") or ""),
                    "reason": str(row.get("reason") or ""),
                    "impact": str(row.get("impact") or ""),
                }
            )

        key_refs: list[str] = []
        if state is not None:
            for row in getattr(state, "completed", ()) or ():
                if not isinstance(row, Mapping):
                    continue
                if str(row.get("stale_reason") or "").strip():
                    continue
                report = str(row.get("report_path") or "").strip()
                if report and report not in key_refs:
                    key_refs.append(report)
                for field_name in ("outputs", "artifact_refs", "handles"):
                    for value in row.get(field_name) or ():
                        text = str(value).strip()
                        if text and text not in key_refs:
                            key_refs.append(text)
                bindings = row.get("input_bindings") or {}
                if isinstance(bindings, Mapping):
                    for rows in bindings.values():
                        if not isinstance(rows, (list, tuple)):
                            continue
                        for item in rows:
                            if isinstance(item, Mapping):
                                handle = str(item.get("handle") or "").strip()
                                if handle and handle not in key_refs:
                                    key_refs.append(handle)
        for item in self.item_objects():
            if item.status != STATUS_ACTIVE:
                continue
            meta = self.meta(item.source_id, item.version) or ItemMeta()
            if meta.formal_saved and meta.result_id and meta.result_id not in key_refs:
                key_refs.append(meta.result_id)

        unresolved: list[str] = []
        step_no = 0
        latest_user_text = ""
        for message in getattr(session, "messages", []) or []:
            if getattr(message, "role", "") == "user":
                text = "\n".join(
                    part.text
                    for part in message.parts
                    if part.type is PartType.TEXT and part.text
                )
                if text.strip():
                    latest_user_text = text
            for part in getattr(message, "parts", []) or []:
                if part.type is PartType.STEP_START:
                    step_no += 1
                    continue
                if part.type is not PartType.TOOL:
                    continue
                if part.tool_status is not ToolStatus.FAILED:
                    continue
                if _is_transient_failure(part):
                    continue
                item = self.item(f"tool:{part.id}")
                meta_now = self.meta(f"tool:{part.id}") if item else None
                if item is None or item.status != STATUS_ACTIVE:
                    continue
                if meta_now is not None and meta_now.revoked:
                    continue
                detail = _extract_exception(part)
                label = f"step {step_no} {part.tool_name}".strip()
                unresolved.append(
                    _one_line(f"{label}：{detail}" if detail else label, 200)
                )

        protected = set()
        for item in self.item_objects():
            meta = self.meta(item.source_id, item.version) or ItemMeta()
            if meta.pinned or meta.formal_saved or meta.conflict:
                protected.add(item.source_id)
            if item.status == STATUS_ACTIVE and meta.unresolved:
                protected.add(item.source_id)
            if meta.result_id and meta.result_id in key_refs:
                protected.add(item.source_id)
            if meta.target_path and meta.target_path in key_refs:
                protected.add(item.source_id)
        for row in input_rows:
            protected.add(f"input:{row['ref']}")

        return PinnedContext(
            constraints=constraints,
            goal=goal,
            todo=todo,
            blockers=blockers,
            input_identity=input_rows,
            unresolved_exceptions=[text for text in unresolved if text],
            key_refs=key_refs,
            current_user_text=latest_user_text,
            protected_source_ids=sorted(protected),
        )

    def fold_plans(
        self,
        session: Session,
        *,
        protected_source_ids: Iterable[str] = (),
        now: float | None = None,
    ) -> tuple[list[FoldPlan], list[dict[str, str]]]:
        """只折叠可恢复、非固定、非冲突的旧版本/已解决流水。

        返回 (plans, skipped)。不可恢复或缺少恢复入口的项不折叠，保留原文。
        """
        protected = set(protected_source_ids or ())
        plans: list[FoldPlan] = []
        skipped: list[dict[str, str]] = []
        messages = getattr(session, "messages", []) or []

        def _find_part(meta: ItemMeta) -> Part | None:
            if 0 <= meta.message_index < len(messages):
                parts = getattr(messages[meta.message_index], "parts", []) or []
                if 0 <= meta.part_index < len(parts):
                    part = parts[meta.part_index]
                    if getattr(part, "id", "") == meta.part_id or not meta.part_id:
                        return part
            for message in messages:
                for part in getattr(message, "parts", []) or []:
                    if meta.part_id and getattr(part, "id", "") == meta.part_id:
                        return part
            return None

        def _hidden_body(part: Part) -> tuple[str, bool]:
            hidden_parts = [str(getattr(part, "tool_output", "") or "")]
            if isinstance(getattr(part, "tool_input", None), dict):
                for key in _LARGE_INPUT_KEYS:
                    value = part.tool_input.get(key)
                    if isinstance(value, str) and value:
                        hidden_parts.append(value)
            body = max(hidden_parts, key=len) if hidden_parts else ""
            fold_args = bool(
                isinstance(getattr(part, "tool_input", None), dict)
                and any(
                    isinstance(part.tool_input.get(key), str)
                    and len(part.tool_input.get(key) or "") > 120
                    for key in _LARGE_INPUT_KEYS
                )
            )
            return body, fold_args

        for item in self.item_objects():
            if item.status == STATUS_ACTIVE:
                continue
            meta = self.meta(item.source_id, item.version) or ItemMeta()
            reason_code = ""
            if not meta.part_id:
                skipped.append({"source_id": item.source_id, "reason": "not_tool_part"})
                continue
            if meta.revoked:
                part = _find_part(meta)
                hidden_body = _hidden_body(part)[0] if part is not None else ""
                plans.append(
                    FoldPlan(
                        source_id=item.source_id,
                        version=item.version,
                        kind=item.kind,
                        status=item.status,
                        relevance=item.relevance,
                        part_id=meta.part_id,
                        step_no=meta.step_no,
                        status_reason=item.reason,
                        superseded_by=item.superseded_by,
                        summary="",
                        conditions="",
                        recovery_entry="",
                        result_id=meta.result_id,
                        hidden_body=hidden_body,
                        remove=True,
                    )
                )
                continue
            if item.source_id in protected:
                reason_code = "protected"
            elif meta.conflict:
                reason_code = "conflict"
            elif not item.recoverable:
                reason_code = "unrecoverable"
            elif _expired(meta.expiry, now):
                reason_code = "expired"
            if reason_code:
                skipped.append({"source_id": item.source_id, "reason": reason_code})
                continue

            part = _find_part(meta)
            if part is None:
                skipped.append({"source_id": item.source_id, "reason": "missing_part"})
                continue
            recovery_entry = meta.recovery_ref or (
                f"read_turn step={meta.step_no}" if meta.step_no else ""
            )
            if meta.result_id:
                recovery_entry = (
                    f"{recovery_entry}；result_id={meta.result_id}"
                    if recovery_entry
                    else f"result_id={meta.result_id}"
                )
            if not recovery_entry:
                skipped.append({"source_id": item.source_id, "reason": "no_recovery_entry"})
                continue
            summary = str(meta.summary or "").strip()
            if not summary and part.tool_status is ToolStatus.FAILED:
                summary = _extract_exception(part)
            if not summary:
                if item.status == STATUS_SUPERSEDED and item.superseded_by:
                    summary = f"旧版本已退出，当前版本见 {item.superseded_by}"
                else:
                    summary = "已解决过程，原内容可按恢复入口取回"
            summary = _one_line(summary, 160)
            conditions = _one_line(meta.conditions or "同原调用范围", 120)
            if item.status == STATUS_SUPERSEDED:
                status_note = f"已被 {item.superseded_by} 替代"
            elif item.status == STATUS_INVALIDATED:
                status_note = f"已失效：{_one_line(item.reason, 80)}"
            else:
                status_note = f"已解决：{_one_line(item.reason, 80)}"
            content_line = (
                f"{FOLD_MARK}step {meta.step_no} 的 {meta.tool_name or item.kind}；"
                f"状态={item.status}；版本={item.version}；结论：{summary}；"
                f"适用条件：{conditions}；恢复：{recovery_entry}；{status_note}）"
            )
            hidden_body, fold_args = _hidden_body(part)
            plans.append(
                FoldPlan(
                    source_id=item.source_id,
                    version=item.version,
                    kind=item.kind,
                    status=item.status,
                    relevance=item.relevance,
                    part_id=meta.part_id,
                    step_no=meta.step_no,
                    status_reason=item.reason,
                    superseded_by=item.superseded_by,
                    summary=summary,
                    conditions=conditions,
                    recovery_entry=recovery_entry,
                    result_id=meta.result_id,
                    fold_call_args=fold_args,
                    content_line=content_line,
                    hidden_body=hidden_body,
                    remove=False,
                )
            )
        return plans, skipped


class RecoveryGate:
    """按 C3/C4 规则恢复折叠片段：权限、版本、过期、撤权、跨任务都先核对。"""

    def __init__(
        self,
        lifecycle: ContextLifecycle,
        *,
        session: Session | None = None,
        result_store: Any = None,
    ) -> None:
        self.lifecycle = lifecycle
        self.session = session
        self.result_store = result_store

    def _deny(
        self,
        reason: str,
        *,
        item: ContextItem | None,
        requested_source: str,
        requested_version: str,
        selector: Mapping[str, Any] | None,
        request_session_id: str | None,
        request_task_id: str | None,
    ) -> RecoveryResult:
        audit = self.lifecycle.add_audit(
            action="recovery",
            outcome="denied",
            source_id=requested_source,
            version=item.version if item else requested_version,
            status=item.status if item else "",
            reason=reason,
            selector=_selector_summary(selector),
            request_session_id=str(request_session_id or ""),
            request_task_id=str(request_task_id or ""),
        )
        return RecoveryResult(
            ok=False,
            denied_reason=reason,
            source_id=requested_source,
            version=item.version if item else requested_version,
            status=item.status if item else "",
            superseded_by=item.superseded_by if item else None,
            audit=dict(audit),
        )

    def recover(
        self,
        source_id: str,
        *,
        version: str | None = None,
        selector: Mapping[str, Any] | None = None,
        request_kind: str = "inspect",
        authorization: Callable[..., bool] | Any | None = None,
        request_session_id: str | None = None,
        request_task_id: str | None = None,
        request_attempt: int | None = None,
        now: float | None = None,
    ) -> RecoveryResult:
        item = self.lifecycle.item(source_id, version)
        if item is None:
            reason = (
                "version_mismatch"
                if version is not None and self.lifecycle.item(source_id) is not None
                else "unknown_item"
            )
            return self._deny(
                reason,
                item=None,
                requested_source=source_id,
                requested_version=str(version or ""),
                selector=selector,
                request_session_id=request_session_id,
                request_task_id=request_task_id,
            )
        meta = self.lifecycle.meta(item.source_id, item.version) or ItemMeta()
        current_session = (
            str(request_session_id)
            if request_session_id is not None
            else (
                str(getattr(self.session, "id", "") or "")
                if self.session is not None
                else self.lifecycle.session_id
            )
        )
        owner_session = meta.session_id or self.lifecycle.session_id
        if owner_session and current_session and owner_session != current_session:
            return self._deny(
                "cross_session", item=item, requested_source=source_id,
                requested_version=item.version, selector=selector,
                request_session_id=request_session_id, request_task_id=request_task_id,
            )
        owner_task = meta.task_id or self.lifecycle.task_id
        if request_task_id is not None and owner_task and str(request_task_id) != owner_task:
            return self._deny(
                "cross_task", item=item, requested_source=source_id,
                requested_version=item.version, selector=selector,
                request_session_id=request_session_id, request_task_id=request_task_id,
            )
        owner_attempt = meta.attempt or self.lifecycle.attempt
        if (
            request_attempt is not None
            and owner_attempt
            and int(request_attempt) != int(owner_attempt)
        ):
            return self._deny(
                "cross_attempt", item=item, requested_source=source_id,
                requested_version=item.version, selector=selector,
                request_session_id=request_session_id, request_task_id=request_task_id,
            )
        if meta.revoked:
            return self._deny(
                "revoked", item=item, requested_source=source_id,
                requested_version=item.version, selector=selector,
                request_session_id=request_session_id, request_task_id=request_task_id,
            )
        if not item.recoverable:
            return self._deny(
                "unrecoverable", item=item, requested_source=source_id,
                requested_version=item.version, selector=selector,
                request_session_id=request_session_id, request_task_id=request_task_id,
            )
        if _expired(meta.expiry, now):
            return self._deny(
                "expired", item=item, requested_source=source_id,
                requested_version=item.version, selector=selector,
                request_session_id=request_session_id, request_task_id=request_task_id,
            )

        if authorization is not None:
            try:
                if hasattr(authorization, "allows"):
                    allowed = bool(
                        authorization.allows(item.to_dict(), dict(selector or {}))
                    )
                else:
                    allowed = bool(authorization(item.to_dict(), dict(selector or {})))
            except Exception:  # noqa: BLE001 - 授权异常按拒绝处理
                allowed = False
            if not allowed:
                return self._deny(
                    "permission_denied", item=item, requested_source=source_id,
                    requested_version=item.version, selector=selector,
                    request_session_id=request_session_id,
                    request_task_id=request_task_id,
                )
        if request_kind == "re_execute":
            audit = self.lifecycle.add_audit(
                action="recovery",
                outcome="reexecute_required",
                source_id=item.source_id,
                version=item.version,
                status=item.status,
                reason="user_requested_reexecution",
                selector=_selector_summary(selector),
                request_session_id=str(request_session_id or ""),
                request_task_id=str(request_task_id or ""),
            )
            return RecoveryResult(
                ok=False,
                output="",
                denied_reason="reexecution_required",
                note=(
                    "用户明确要求重新执行：不能复用旧结果冒充本次结果，"
                    "请重新执行目标操作并生成新的结果引用。"
                ),
                reexecute_required=True,
                source_id=item.source_id,
                version=item.version,
                status=item.status,
                superseded_by=item.superseded_by,
                audit=dict(audit),
            )
        try:
            text, source = self._read_text(
                item,
                meta,
                selector,
                now=now,
                caller_session_id=current_session,
                caller_task_id=(
                    str(request_task_id)
                    if request_task_id is not None
                    else (meta.task_id or self.lifecycle.task_id)
                ),
                caller_attempt=(
                    int(request_attempt)
                    if request_attempt is not None
                    else (meta.attempt or self.lifecycle.attempt)
                ),
            )
        except RecoveryError as error:
            reason = str(error) or "unrecoverable"
            return self._deny(
                reason, item=item, requested_source=source_id,
                requested_version=item.version, selector=selector,
                request_session_id=request_session_id, request_task_id=request_task_id,
            )
        note = ""
        if item.status == STATUS_SUPERSEDED:
            note = (
                f"（版本 {item.version} 已被 {item.superseded_by} 替代，"
                "以下为指定范围原文，仅用于追溯，不代表最新结论）"
            )
        elif item.status != STATUS_ACTIVE:
            note = (
                f"（该内容状态为 {item.status}：{item.reason}；"
                "以下为指定范围原文，仅供追溯）"
            )
        output = f"{note}\n{text}" if note else text
        audit = self.lifecycle.add_audit(
            action="recovery",
            outcome="ok",
            source_id=item.source_id,
            version=item.version,
            status=item.status,
            reason=source,
            selector=_selector_summary(selector),
            request_session_id=str(request_session_id or ""),
            request_task_id=str(request_task_id or ""),
        )
        return RecoveryResult(
            ok=True,
            output=output,
            note=note,
            source_id=item.source_id,
            version=item.version,
            status=item.status,
            superseded_by=item.superseded_by,
            audit=dict(audit),
        )

    def _read_text(
        self,
        item: ContextItem,
        meta: ItemMeta,
        selector: Mapping[str, Any] | None,
        *,
        now: float | None = None,
        caller_session_id: str = "",
        caller_task_id: str = "",
        caller_attempt: int = 0,
    ) -> tuple[str, str]:
        if selector and "step" in selector:
            requested = selector.get("step")
            if not isinstance(requested, int) or isinstance(requested, bool):
                raise RecoveryError("invalid_selector")
            if meta.step_no and requested != meta.step_no:
                raise RecoveryError("range_mismatch")
        if self.result_store is not None and meta.result_id:
            store = self.result_store
            project = getattr(store, "project", None)
            if callable(project):
                try:
                    ref = project(meta.result_id)
                except KeyError as error:
                    raise RecoveryError("unknown_result") from error
                except Exception as error:  # noqa: BLE001
                    raise RecoveryError(f"store_error:{type(error).__name__}") from error
                if isinstance(ref, Mapping):
                    ref_session = str(ref.get("session_id") or "")
                    ref_task = str(ref.get("task_id") or "")
                    ref_attempt = ref.get("attempt")
                    owner_session = meta.session_id or self.lifecycle.session_id
                    owner_task = meta.task_id or self.lifecycle.task_id
                    if ref_session and owner_session and ref_session != owner_session:
                        raise RecoveryError("cross_session")
                    if ref_task and owner_task and ref_task != owner_task:
                        raise RecoveryError("cross_task")
                    if (
                        ref_attempt is not None
                        and meta.attempt
                        and int(ref_attempt) != int(meta.attempt)
                    ):
                        raise RecoveryError("cross_attempt")
                    if ref.get("recoverable") is False:
                        raise RecoveryError("unrecoverable")
                    if _expired(str(ref.get("expiry") or meta.expiry), now):
                        raise RecoveryError("expired")
            read_kwargs: dict[str, Any] = {}
            try:
                import inspect

                parameters = inspect.signature(store.read).parameters
                if "caller_session_id" in parameters and caller_session_id:
                    read_kwargs["caller_session_id"] = caller_session_id
                if "caller_task_id" in parameters and caller_task_id:
                    read_kwargs["caller_task_id"] = caller_task_id
                if "attempt" in parameters and caller_attempt:
                    read_kwargs["attempt"] = caller_attempt
                if "now" in parameters and now is not None:
                    read_kwargs["now"] = datetime.fromtimestamp(now, tz=timezone.utc)
            except (TypeError, ValueError):
                read_kwargs = {}
            try:
                raw = store.read(meta.result_id, dict(selector or {}), **read_kwargs)
            except PermissionError as error:
                raise RecoveryError("permission_denied") from error
            except KeyError as error:
                raise RecoveryError("unknown_result") from error
            except Exception as error:  # noqa: BLE001
                raise RecoveryError(f"store_error:{type(error).__name__}") from error
            if isinstance(raw, Mapping):
                status_value = str(raw.get("status") or "")
                if raw.get("denied") or status_value == "denied":
                    reason = str(raw.get("reason") or "permission_denied")
                    raise RecoveryError(reason)
                if status_value == "error":
                    raise RecoveryError(str(raw.get("reason") or "invalid_selector"))
                if raw.get("recoverable") is False or raw.get("source_complete") is False:
                    raise RecoveryError("unrecoverable")
                if raw.get("status") == "ok" and "content" in raw:
                    return str(raw.get("content") or ""), "result_store"
                if "content" in raw:
                    return str(raw.get("content") or ""), "result_store"
                if "text" in raw:
                    return str(raw.get("text") or ""), "result_store"
                if "output" in raw:
                    return str(raw.get("output") or ""), "result_store"
                return json.dumps(raw, ensure_ascii=False), "result_store"
            if isinstance(raw, list):
                return json.dumps(raw, ensure_ascii=False), "result_store"
            return str(raw), "result_store"

        if self.session is None:
            raise RecoveryError("unrecoverable")
        part = None
        for message in getattr(self.session, "messages", []) or []:
            for candidate in getattr(message, "parts", []) or []:
                if meta.part_id and getattr(candidate, "id", "") == meta.part_id:
                    part = candidate
                    break
            if part is not None:
                break
        if part is None:
            raise RecoveryError("missing_source")
        if _part_tool_version(part) != item.version:
            raise RecoveryError("version_mismatch")
        text = _part_recovery_text(part)
        return _select_text(text, selector), "session"


def _selector_summary(selector: Mapping[str, Any] | None) -> str:
    if not selector:
        return ""
    parts: list[str] = []
    for key in ("chars", "lines", "fields", "step", "offset", "limit"):
        if key in selector:
            value = selector[key]
            if isinstance(value, (list, tuple)):
                value = list(value)
            parts.append(f"{key}={str(value)[:60]}")
    return ",".join(parts)[:160]


def _part_recovery_text(part: Part) -> str:
    if part.type is PartType.TOOL:
        chunks: list[str] = []
        if isinstance(part.tool_input, dict):
            for key in _LARGE_INPUT_KEYS:
                value = part.tool_input.get(key)
                if isinstance(value, str) and value.strip():
                    chunks.append(value)
        if part.tool_output:
            chunks.append(part.tool_output)
        return "\n".join(chunks)
    return str(part.text or part.tool_output or "")


def _select_text(text: str, selector: Mapping[str, Any] | None) -> str:
    if not selector:
        return text
    if not isinstance(selector, Mapping):
        raise RecoveryError("invalid_selector")
    if "kind" in selector:
        kind = str(selector.get("kind") or "").strip()
        allowed_s03 = {
            "kind", "start", "end", "fields", "field", "record", "index",
            "path", "column", "offset", "limit", "step",
        }
        if any(key not in allowed_s03 for key in selector):
            raise RecoveryError("invalid_selector")
        if kind == "full":
            return text
        if kind == "chars":
            return _select_text(
                text,
                {
                    "chars": [
                        selector.get("start", 0),
                        selector.get("end", len(text)),
                    ]
                },
            )
        if kind == "lines":
            lines = text.splitlines()
            start = selector.get("start", 1)
            end = selector.get("end", len(lines))
            if (
                not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or isinstance(end, bool)
                or start < 1
                or end < start - 1
                or end > len(lines)
            ):
                raise RecoveryError("invalid_selector")
            return "\n".join(lines[start - 1 : end])
        if kind == "field":
            key = selector.get("path") or selector.get("field") or selector.get("fields")
            if key is None:
                raise RecoveryError("invalid_selector")
            return _select_text(text, {"fields": [key] if isinstance(key, str) else key})
        raise RecoveryError("invalid_selector")
    allowed = {"chars", "lines", "fields", "step", "offset", "limit"}
    if any(key not in allowed for key in selector):
        raise RecoveryError("invalid_selector")
    if "step" in selector:
        selector = {key: value for key, value in selector.items() if key != "step"}
        if not selector:
            return text
    range_keys = [key for key in ("chars", "lines", "fields") if key in selector]
    if len(range_keys) > 1:
        raise RecoveryError("invalid_selector")
    if "chars" in selector:
        span = selector["chars"]
        if not isinstance(span, (list, tuple)) or len(span) != 2:
            raise RecoveryError("invalid_selector")
        start, end = span
        if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool):
            raise RecoveryError("invalid_selector")
        if start < 0 or end < start or end > len(text):
            raise RecoveryError("invalid_selector")
        return text[start:end]
    if "lines" in selector:
        span = selector["lines"]
        if not isinstance(span, (list, tuple)) or len(span) != 2:
            raise RecoveryError("invalid_selector")
        start, end = span
        if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool):
            raise RecoveryError("invalid_selector")
        lines = text.splitlines()
        if start < 0 or end < start or end > len(lines):
            raise RecoveryError("invalid_selector")
        return "\n".join(lines[start:end])
    if "fields" in selector:
        fields = selector["fields"]
        if not isinstance(fields, (list, tuple)) or not all(
            isinstance(key, str) for key in fields
        ):
            raise RecoveryError("invalid_selector")
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError) as error:
            raise RecoveryError("invalid_selector") from error
        if not isinstance(parsed, Mapping):
            raise RecoveryError("invalid_selector")
        picked = {}
        for key in fields:
            if key not in parsed:
                raise RecoveryError("field_missing")
            picked[key] = parsed[key]
        return json.dumps(picked, ensure_ascii=False, sort_keys=True)
    if "offset" in selector or "limit" in selector:
        offset = selector.get("offset", 0)
        limit = selector.get("limit")
        if (
            not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
            or (limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 0))
        ):
            raise RecoveryError("invalid_selector")
        end = len(text) if limit is None else min(len(text), offset + limit)
        if offset > len(text):
            raise RecoveryError("invalid_selector")
        return text[offset:end]
    return text


def fold_tool_arguments(part: Part, plan: FoldPlan) -> str | None:
    """旧版本工具调用参数缩减：保留路径/条件，正文换成版本与恢复入口。"""
    if not isinstance(getattr(part, "tool_input", None), dict):
        return None
    args = dict(part.tool_input)
    changed = False
    for key in _LARGE_INPUT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and len(value) > 120:
            args[key] = (
                f"（旧版本已归档：版本={plan.version}；恢复：{plan.recovery_entry}；"
                f"状态={plan.status}）"
            )
            changed = True
    if not changed:
        return None
    return json.dumps(args, ensure_ascii=False, sort_keys=True)


def validate_pairing(messages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """检查最终序列化消息里的工具调用/返回配对与相邻顺序。"""
    call_ids: list[str] = []
    result_ids: list[str] = []
    for item in messages:
        if item.get("role") == "assistant":
            for call in item.get("tool_calls") or []:
                call_ids.append(str(call.get("id") or ""))
        elif item.get("role") == "tool":
            result_ids.append(str(item.get("tool_call_id") or ""))
    missing = [call_id for call_id in call_ids if call_id not in result_ids]
    orphan = [result_id for result_id in result_ids if result_id not in call_ids]
    order_ok = True
    failures: list[str] = []
    for index, item in enumerate(messages):
        if item.get("role") != "assistant" or not item.get("tool_calls"):
            continue
        ids = [str(call.get("id") or "") for call in item["tool_calls"]]
        following = list(messages[index + 1 : index + 1 + len(ids)])
        got = [str(row.get("tool_call_id") or "") for row in following if row.get("role") == "tool"]
        if got != ids:
            order_ok = False
            failures.append(f"assistant@{index}: calls={ids} following_tools={got}")
    return {
        "ok": not missing and not orphan and order_ok,
        "call_count": len(call_ids),
        "result_count": len(result_ids),
        "missing_results": missing,
        "orphan_results": orphan,
        "adjacent_order_ok": order_ok,
        "failures": failures,
    }


def lifecycle_for_session(session: Session) -> ContextLifecycle:
    """取会话内生命周期；首次创建并挂在会话运行态上（不写会话文件）。"""
    sid = str(getattr(session, "id", "") or "")
    task_id = str(getattr(session, "task_id", "") or "")
    attempt = int(getattr(session, "task_attempt", 0) or 0)
    existing = getattr(session, "_rt5_context_lifecycle", None)
    if (
        isinstance(existing, ContextLifecycle)
        and existing.session_id == sid
        and existing.task_id == task_id
        and existing.attempt == attempt
    ):
        return existing
    lifecycle = ContextLifecycle(session_id=sid, task_id=task_id, attempt=attempt)
    try:
        setattr(session, "_rt5_context_lifecycle", lifecycle)
    except Exception:  # noqa: BLE001 - 只读/受限对象不阻塞装配
        pass
    return lifecycle


def prepare_context_lifecycle(
    session: Session,
    *,
    lifecycle: ContextLifecycle | None = None,
    result_store: Any = None,
    inputs: Sequence[Mapping[str, Any]] | None = None,
    now: float | None = None,
) -> LifecycleContext:
    """组装前固定状态：派生项、计算固定块与折叠计划。"""
    active = lifecycle or lifecycle_for_session(session)
    active.observe_session(
        session, inputs=inputs, result_store=result_store, now=now
    )
    pinned = active.pinned_context(session, inputs=inputs)
    plans, skipped = active.fold_plans(
        session,
        protected_source_ids=pinned.protected_source_ids,
        now=now,
    )
    fold_by_part = {
        plan.part_id: plan
        for plan in plans
        if not plan.remove and plan.part_id
    }
    remove_ids = {plan.part_id for plan in plans if plan.remove and plan.part_id}
    remove_plans = [plan for plan in plans if plan.remove]
    folded = [plan for plan in plans if not plan.remove]
    counts: dict[str, int] = {status: 0 for status in STATUSES}
    for item in active.items():
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return LifecycleContext(
        lifecycle=active,
        pinned=pinned,
        fold_by_part_id=fold_by_part,
        remove_part_ids=remove_ids,
        folded_plans=folded,
        conflicts=active.conflicts(),
        status_counts=counts,
        skipped=skipped,
        remove_plans=remove_plans,
    )


def pinned_block(pinned: PinnedContext, *, include_unresolved: bool = True) -> str:
    """固定块文本：输入身份与（发生折叠时）未解决异常。无值不输出。"""
    lines: list[str] = []
    if pinned.input_identity:
        parts = []
        for row in pinned.input_identity:
            detail = f"{row['ref']}[{row['kind'] or 'input'}]"
            if row["version"]:
                detail += f"@{_one_line(row['version'], 24)}"
            if row["state"]:
                detail += f" state={row['state']}"
            if row["access"]:
                detail += f" access={row['access']}"
            parts.append(detail)
        lines.append("当前输入身份：" + "；".join(parts))
    if pinned.key_refs:
        lines.append("关键引用：" + "；".join(pinned.key_refs[:8]))
    if include_unresolved and pinned.unresolved_exceptions:
        lines.append(
            "未解决异常：" + "；".join(pinned.unresolved_exceptions)
        )
    return "（" + " | ".join(lines) + "）" if lines else ""


def verify_visibility(
    messages: Sequence[Mapping[str, Any]],
    *,
    lifecycle_context: LifecycleContext,
    extra_required: Sequence[str] = (),
    extra_forbidden: Sequence[str] = (),
) -> dict[str, Any]:
    """按最终序列化消息核验：固定信息可见、折叠正文退出、配对完整。"""
    parts: list[str] = []
    for item in messages:
        for key in ("content", "reasoning_content"):
            value = item.get(key)
            if isinstance(value, str):
                parts.append(value)
        for call in item.get("tool_calls") or []:
            function = call.get("function") or {}
            parts.append(str(function.get("name") or ""))
            parts.append(str(function.get("arguments") or ""))
    serialized = "\n".join(parts)
    pinned = lifecycle_context.pinned
    required: list[str] = []
    for text in (
        *pinned.constraints,
        pinned.goal,
        *pinned.todo,
        *pinned.blockers,
        *pinned.key_refs[:8],
        pinned.current_user_text,
        *extra_required,
    ):
        value = str(text or "").strip()
        if value and value not in required:
            required.append(value)
    for row in pinned.unresolved_exceptions:
        detail = row.split("：", 1)[-1].strip()
        if detail and detail not in required:
            required.append(detail)
    forbidden: list[str] = [str(item) for item in extra_forbidden if str(item)]
    checks: dict[str, Any] = {}
    failures: list[str] = []
    for index, value in enumerate(required):
        present = value in serialized
        checks[f"required_{index}"] = present
        if not present:
            failures.append(f"missing_required:{value[:60]}")
    visible_tool_ids = {
        str(item.get("tool_call_id") or "")
        for item in messages
        if item.get("role") == "tool" and item.get("tool_call_id")
    }
    visible_call_ids = {
        str(call.get("id") or "")
        for item in messages
        for call in (item.get("tool_calls") or [])
        if str(call.get("id") or "")
    }
    for plan in lifecycle_context.folded_plans:
        if (
            plan.part_id
            and plan.part_id not in visible_tool_ids
            and plan.part_id not in visible_call_ids
        ):
            # 折叠项已随整组移出当前可见窗口：它不在这次请求里，不能拿
            # “当前消息里找不到占位行”来判可见性失败。
            checks[f"folded:{plan.part_id or plan.source_id}"] = {"outside_window": True}
            continue
        tool_message = next(
            (
                item
                for item in messages
                if item.get("role") == "tool"
                and item.get("tool_call_id") == plan.part_id
            ),
            None,
        )
        # 短工具输出会被 _extract_summary 原样抄进摘要；这种“隐藏正文”本来
        # 就作为结论留在折叠行里，不能再按“原文必须消失”判失败。
        body_is_hidden = (
            len(plan.hidden_body) >= 60
            and plan.hidden_body not in plan.content_line
        )
        if tool_message is not None:
            content = str(tool_message.get("content") or "")
            content_ok = content == plan.content_line
            hidden_ok = not (body_is_hidden and plan.hidden_body in content)
        else:
            content_ok = plan.content_line in serialized
            hidden_ok = not (body_is_hidden and plan.hidden_body in serialized)
        if plan.fold_call_args:
            for item in messages:
                for call in item.get("tool_calls") or []:
                    if str(call.get("id") or "") != plan.part_id:
                        continue
                    arguments = str((call.get("function") or {}).get("arguments") or "")
                    if body_is_hidden and plan.hidden_body in arguments:
                        hidden_ok = False
        recovery_ok = plan.recovery_entry in serialized
        replaced_ok = True
        if plan.status == STATUS_SUPERSEDED and plan.superseded_by:
            replaced_ok = (
                plan.superseded_by in plan.content_line
                or plan.superseded_by in serialized
            )
        key = f"folded:{plan.part_id or plan.source_id}"
        checks[key] = {
            "content_line": content_ok,
            "recovery_entry": recovery_ok,
            "hidden_body_absent": hidden_ok,
            "superseded_noted": replaced_ok,
        }
        if not (content_ok and recovery_ok and hidden_ok and replaced_ok):
            failures.append(f"folded_visibility:{plan.source_id}")
    removed_plans = [
        plan
        for plan in lifecycle_context.remove_plans
        if plan.hidden_body and len(plan.hidden_body) >= 40
    ]
    for plan in removed_plans:
        hidden_ok = plan.hidden_body not in serialized
        checks[f"removed:{plan.part_id or plan.source_id}"] = hidden_ok
        if not hidden_ok:
            failures.append(f"revoked_content_visible:{plan.source_id}")
    folded_ids = {
        plan.source_id for plan in lifecycle_context.folded_plans
    } | {plan.source_id for plan in lifecycle_context.remove_plans}
    for conflict in lifecycle_context.conflicts:
        kept = (
            conflict.source_a not in folded_ids
            and conflict.source_b not in folded_ids
        )
        values_ok = True
        for value in (conflict.value_a, conflict.value_b):
            text = str(value)
            if len(text) >= 1 and text not in serialized:
                values_ok = False
        checks[f"conflict:{conflict.key}"] = {
            "both_kept": kept,
            "values_visible": values_ok,
        }
        if not kept:
            failures.append(f"conflict_folded:{conflict.key}")
        if not values_ok:
            failures.append(f"conflict_value_missing:{conflict.key}")
    pairing = validate_pairing(messages)
    checks["pairing"] = pairing["ok"]
    if not pairing["ok"]:
        failures.append("pairing_broken")
    return {
        "ok": not failures,
        "checks": checks,
        "failures": failures,
        "serialized_chars": len(serialized),
    }


__all__ = [
    "CONTRACT_VERSION",
    "CONTEXT_ITEM_SCHEMA",
    "CONTEXT_LIFECYCLE_NOTICE",
    "FOLD_MARK",
    "STATUSES",
    "RELEVANCES",
    "EVIDENCE_KINDS",
    "ContextItem",
    "ContextLifecycle",
    "ContextLifecycleError",
    "ContextTransitionError",
    "ConflictRecord",
    "FoldPlan",
    "ItemMeta",
    "LifecycleContext",
    "PinnedContext",
    "RecoveryError",
    "RecoveryGate",
    "RecoveryResult",
    "explicit_derived_sources",
    "prepare_context_lifecycle",
    "resolve_sources",
    "lifecycle_for_session",
    "pinned_block",
    "validate_item",
    "validate_pairing",
    "verify_visibility",
    "fold_tool_arguments",
]
