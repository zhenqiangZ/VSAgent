from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from vsagent.core.agent.roles.contracts.base import mapping, reject_unknown, text, texts

SCOPE_FIELDS: tuple[str, ...] = (
    "user_request",
    "confirmed_context",
    "explicit_requirements",
    "necessary_preconditions",
    "inferred_requirements",
    "optional_extensions",
    "required_outputs",
    "constraints",
)
OPTIONAL_LABEL = "仅在影响主问题时考虑"


def _covers(requirement: str, output: str) -> bool:
    """必交输出是否出现在来源条款里。匹配忽略大小写与首尾空白。"""
    source = str(requirement or "").strip().casefold()
    target = str(output or "").strip().casefold()
    if not source or not target:
        return False
    return target in source or source in target


@dataclass(frozen=True)
class DelegationScope:
    user_request: str = ""
    confirmed_context: dict[str, Any] = field(default_factory=dict)
    explicit_requirements: tuple[str, ...] = ()
    necessary_preconditions: tuple[str, ...] = ()
    inferred_requirements: tuple[str, ...] = ()
    optional_extensions: tuple[str, ...] = ()
    required_outputs: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "user_request",
            text(self.user_request or "", "DelegationScope.user_request", allow_empty=True),
        )
        object.__setattr__(
            self,
            "confirmed_context",
            mapping(self.confirmed_context, "DelegationScope.confirmed_context"),
        )
        for name in (
            "explicit_requirements",
            "necessary_preconditions",
            "inferred_requirements",
            "optional_extensions",
            "required_outputs",
            "constraints",
        ):
            object.__setattr__(self, name, texts(getattr(self, name), f"DelegationScope.{name}"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_request": self.user_request,
            "confirmed_context": dict(self.confirmed_context),
            "explicit_requirements": list(self.explicit_requirements),
            "necessary_preconditions": list(self.necessary_preconditions),
            "inferred_requirements": list(self.inferred_requirements),
            "optional_extensions": list(self.optional_extensions),
            "required_outputs": list(self.required_outputs),
            "constraints": list(self.constraints),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "DelegationScope":
        raw = mapping(data, "DelegationScope")
        reject_unknown(raw, SCOPE_FIELDS, name="DelegationScope")
        return cls(
            user_request=raw.get("user_request") or "",
            confirmed_context=raw.get("confirmed_context") or {},
            explicit_requirements=raw.get("explicit_requirements") or (),
            necessary_preconditions=raw.get("necessary_preconditions") or (),
            inferred_requirements=raw.get("inferred_requirements") or (),
            optional_extensions=raw.get("optional_extensions") or (),
            required_outputs=raw.get("required_outputs") or (),
            constraints=raw.get("constraints") or (),
        )

    @property
    def has_requirements(self) -> bool:
        return bool(
            self.user_request
            or self.explicit_requirements
            or self.necessary_preconditions
            or self.inferred_requirements
            or self.optional_extensions
        )

    def validate(self) -> tuple[str, ...]:
        return validate_scope(self)

    def trace(self) -> tuple["TraceRow", ...]:
        return requirement_trace(self)


@dataclass(frozen=True)
class TraceRow:
    field: str
    requirement: str
    origin: str
    mandatory: bool
    outputs: tuple[str, ...] = ()
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "requirement": self.requirement,
            "origin": self.origin,
            "mandatory": self.mandatory,
            "outputs": list(self.outputs),
            "note": self.note,
        }


def traceable_sources(scope: DelegationScope) -> tuple[str, ...]:
    return tuple(scope.explicit_requirements) + tuple(scope.necessary_preconditions)


def untraceable_outputs(scope: DelegationScope) -> tuple[str, ...]:
    sources = traceable_sources(scope)
    return tuple(
        output
        for output in scope.required_outputs
        if not any(_covers(source, output) for source in sources)
    )


def validate_scope(scope: DelegationScope) -> tuple[str, ...]:
    problems: list[str] = []
    for output in scope.required_outputs:
        if not any(_covers(source, output) for source in traceable_sources(scope)):
            problems.append(f"必交输出无法追溯到用户要求或必要前提：{output}")
    for output in scope.required_outputs:
        for extension in scope.optional_extensions:
            if output == extension:
                problems.append(f"可选扩展不得写成必交输出：{output}")
    for item in scope.inferred_requirements:
        if item in scope.required_outputs:
            problems.append(f"推断要求不得成为必交门槛：{item}")
    return tuple(dict.fromkeys(problems))


def requirement_trace(scope: DelegationScope) -> tuple[TraceRow, ...]:
    rows: list[TraceRow] = []
    for item in scope.explicit_requirements:
        rows.append(
            TraceRow(
                field="explicit_requirements",
                requirement=item,
                origin="user_request",
                mandatory=True,
                outputs=tuple(o for o in scope.required_outputs if _covers(item, o)),
            )
        )
    for item in scope.necessary_preconditions:
        rows.append(
            TraceRow(
                field="necessary_preconditions",
                requirement=item,
                origin="correctness_precondition",
                mandatory=True,
                outputs=tuple(o for o in scope.required_outputs if _covers(item, o)),
            )
        )
    for item in scope.inferred_requirements:
        rows.append(
            TraceRow(
                field="inferred_requirements",
                requirement=item,
                origin="inferred",
                mandatory=False,
                note="可指导方法，默认不作为完成门槛",
            )
        )
    for item in scope.optional_extensions:
        rows.append(
            TraceRow(
                field="optional_extensions",
                requirement=item,
                origin="optional",
                mandatory=False,
                note=OPTIONAL_LABEL,
            )
        )
    for output in untraceable_outputs(scope):
        rows.append(
            TraceRow(
                field="untraceable",
                requirement=output,
                origin="none",
                mandatory=True,
                note="没有可追溯来源，不得写成必交项",
            )
        )
    return tuple(rows)


def trace_table(scope: DelegationScope) -> list[dict[str, Any]]:
    return [row.to_dict() for row in requirement_trace(scope)]


def confirmed_context_for(task: Any) -> dict[str, Any]:
    context = dict(getattr(task, "confirmed_context", {}) or {})
    refs = getattr(task, "input_refs", {}) or {}
    specs = getattr(task, "input_specs", {}) or {}
    for slot, ref in refs.items():
        key = str(slot)
        if key in context:
            continue
        row: dict[str, Any] = {"ref": str(ref)}
        spec = specs.get(key) if isinstance(specs, Mapping) else None
        if isinstance(spec, Mapping):
            for name in ("description", "assets", "required", "source"):
                if name in spec:
                    row[name] = spec[name]
        context[key] = row
    return context


def scope_of(task: Any) -> DelegationScope:
    return DelegationScope(
        user_request=str(getattr(task, "user_request", "") or ""),
        confirmed_context=confirmed_context_for(task),
        explicit_requirements=getattr(task, "explicit_requirements", ()) or (),
        necessary_preconditions=getattr(task, "necessary_preconditions", ()) or (),
        inferred_requirements=getattr(task, "inferred_requirements", ()) or (),
        optional_extensions=getattr(task, "optional_extensions", ()) or (),
        required_outputs=getattr(task, "required_outputs", ()) or (),
        constraints=getattr(task, "constraints", ()) or (),
    )


def has_declared_scope(task: Any) -> bool:
    return bool(
        str(getattr(task, "user_request", "") or "").strip()
        or (getattr(task, "confirmed_context", None) or {})
        or (getattr(task, "explicit_requirements", ()) or ())
        or (getattr(task, "necessary_preconditions", ()) or ())
        or (getattr(task, "inferred_requirements", ()) or ())
        or (getattr(task, "optional_extensions", ()) or ())
    )


def scope_fingerprint(scope: DelegationScope) -> str:
    raw = json.dumps(scope.to_dict(), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def combine_fingerprint(base: str, scope: DelegationScope) -> str:
    raw = f"{str(base).strip()}\n{scope_fingerprint(scope)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Ambiguity:
    question: str
    significant: bool = False
    affects: tuple[str, ...] = ()


@dataclass(frozen=True)
class DispatchPlan:
    action: str
    scope: DelegationScope
    questions: tuple[str, ...] = ()
    reason: str = ""


def narrow_scope(
    scope: DelegationScope,
    *,
    questions: Iterable[str] = (),
    approved_refs: Mapping[str, Any] | None = None,
    constraints: Iterable[str] | None = None,
) -> DelegationScope:
    return DelegationScope(
        user_request=scope.user_request,
        confirmed_context=(
            dict(scope.confirmed_context) if approved_refs is None else dict(approved_refs)
        ),
        explicit_requirements=tuple(questions),
        constraints=scope.constraints if constraints is None else tuple(constraints),
    )


def plan_dispatch(
    scope: DelegationScope,
    *,
    evidence_sufficient: bool = False,
    missing: Iterable[str] = (),
    ambiguities: Iterable[Ambiguity | Mapping[str, Any] | str] = (),
    independent_work: Iterable[str] = (),
) -> DispatchPlan:
    gaps = texts(missing, "missing")
    work = texts(independent_work, "independent_work")
    significant: list[str] = []
    for item in ambiguities:
        if isinstance(item, Ambiguity):
            if item.significant and item.question.strip():
                significant.append(item.question.strip())
        elif isinstance(item, Mapping):
            if bool(item.get("significant")):
                question = str(item.get("question") or "").strip()
                if question:
                    significant.append(question)
        elif str(item).strip():
            significant.append(str(item).strip())
    if significant:
        action = "clarify_and_delegate" if work else "clarify"
        narrowed = (
            narrow_scope(
                scope,
                questions=work,
                approved_refs=scope.confirmed_context,
                constraints=scope.constraints,
            )
            if work
            else scope
        )
        return DispatchPlan(
            action=action,
            scope=narrowed,
            questions=tuple(dict.fromkeys(significant)),
            reason="显著歧义只追问必要项，独立可做部分继续保留",
        )
    if evidence_sufficient and not gaps:
        return DispatchPlan(action="answer", scope=scope, reason="已有证据足够，直接回答")
    if gaps:
        narrowed = narrow_scope(
            scope,
            questions=gaps,
            approved_refs=scope.confirmed_context,
            constraints=scope.constraints,
        )
        return DispatchPlan(
            action="delegate",
            scope=narrowed,
            questions=gaps,
            reason="只传递对应问题、已知条件与获准引用",
        )
    return DispatchPlan(action="delegate", scope=scope, reason="需要专业处理")


@dataclass(frozen=True)
class DeliveryCheck:
    status: str
    required_missing: tuple[str, ...] = ()
    required_failed: tuple[str, ...] = ()
    precondition_missing: tuple[str, ...] = ()
    optional_missing: tuple[str, ...] = ()
    optional_failed: tuple[str, ...] = ()
    optional_notes: tuple[str, ...] = ()
    validation: dict[str, Any] = field(default_factory=dict)
    problems: tuple[str, ...] = ()
    preserved_requirements: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "required_missing": list(self.required_missing),
            "required_failed": list(self.required_failed),
            "precondition_missing": list(self.precondition_missing),
            "optional_missing": list(self.optional_missing),
            "optional_failed": list(self.optional_failed),
            "optional_notes": list(self.optional_notes),
            "validation": dict(self.validation),
            "problems": list(self.problems),
            "preserved_requirements": list(self.preserved_requirements),
        }


def check_delivery(
    scope: DelegationScope,
    *,
    delivered_outputs: Iterable[str] = (),
    failed_required: Iterable[str] = (),
    satisfied_preconditions: Iterable[str] | None = None,
    failed_preconditions: Iterable[str] = (),
    attempted_optional: Iterable[str] = (),
    failed_optional: Iterable[str] = (),
    facts: Iterable[Mapping[str, Any]] = (),
    delivery_text: str = "",
    validator: Any = None,
    execution_error: bool = False,
) -> DeliveryCheck:
    delivered = {str(item).strip() for item in delivered_outputs if str(item).strip()}
    failed = tuple(
        dict.fromkeys(str(item).strip() for item in failed_required if str(item).strip())
    )
    required_missing = tuple(
        output for output in scope.required_outputs if output not in delivered
    )
    prerequisites = tuple(scope.necessary_preconditions)
    if satisfied_preconditions is None:
        precondition_missing: tuple[str, ...] = ()
    else:
        satisfied = {
            str(item).strip() for item in satisfied_preconditions if str(item).strip()
        }
        precondition_missing = tuple(
            item for item in prerequisites if item not in satisfied and item not in delivered
        )
    explicit_failed_pre = tuple(
        dict.fromkeys(
            str(item).strip() for item in failed_preconditions if str(item).strip()
        )
    )
    precondition_missing = tuple(
        dict.fromkeys((*precondition_missing, *explicit_failed_pre))
    )
    optional_failed = tuple(
        dict.fromkeys(str(item).strip() for item in failed_optional if str(item).strip())
    )
    attempted_optional_set = {
        str(item).strip() for item in attempted_optional if str(item).strip()
    } | set(optional_failed)
    optional_missing = tuple(
        item for item in scope.optional_extensions if item not in attempted_optional_set
    )
    if validator is None:
        validation = {"schema": "not_run", "consistency": "not_run", "missing_values": 0}
    else:
        result = validator.validate(list(facts), delivery_text)
        validation = dict(result) if isinstance(result, Mapping) else {"result": result}
        validation.setdefault("schema", "not_run")
        validation.setdefault("consistency", "not_run")
        validation.setdefault("missing_values", 0)
    problems: list[str] = []
    for output in required_missing:
        problems.append(f"缺少必交输出：{output}")
    for item in failed:
        problems.append(f"必交输出不足：{item}")
    for item in precondition_missing:
        problems.append(f"必要前提未满足：{item}")
    if validation.get("schema") == "failed":
        problems.append("数据格式检查失败")
    if validation.get("consistency") == "failed":
        problems.append("数据一致性检查失败")
    if execution_error:
        status = "error"
    elif problems:
        has_result = bool(delivered or attempted_optional_set or str(delivery_text).strip())
        status = "partial" if has_result else "blocked"
    else:
        status = "available"
    optional_notes = tuple(
        f"可选扩展未完成（{OPTIONAL_LABEL}）：{item}"
        for item in dict.fromkeys((*optional_missing, *optional_failed))
    )
    preserved = tuple(
        dict.fromkeys((*scope.explicit_requirements, *scope.constraints))
    )
    return DeliveryCheck(
        status=status,
        required_missing=required_missing,
        required_failed=failed,
        precondition_missing=precondition_missing,
        optional_missing=optional_missing,
        optional_failed=optional_failed,
        optional_notes=optional_notes,
        validation=validation,
        problems=tuple(problems),
        preserved_requirements=preserved,
    )


def delivery_summary(
    scope: DelegationScope,
    check: DeliveryCheck,
    *,
    extra_lines: Iterable[str] = (),
) -> str:
    lines = [f"状态：{check.status}"]
    if scope.explicit_requirements:
        lines.append("用户明确要求：")
        lines.extend(f"- {item}" for item in scope.explicit_requirements)
    if scope.constraints:
        lines.append("限制与排除项：")
        lines.extend(f"- {item}" for item in scope.constraints)
    for item in check.problems:
        lines.append(f"- {item}")
    for item in check.optional_notes:
        lines.append(f"- {item}（不阻塞核心结果）")
    lines.extend(str(item) for item in extra_lines if str(item).strip())
    return "\n".join(lines)


__all__ = [
    "Ambiguity",
    "DeliveryCheck",
    "DispatchPlan",
    "OPTIONAL_LABEL",
    "SCOPE_FIELDS",
    "TraceRow",
    "check_delivery",
    "combine_fingerprint",
    "confirmed_context_for",
    "delivery_summary",
    "has_declared_scope",
    "narrow_scope",
    "plan_dispatch",
    "requirement_trace",
    "scope_fingerprint",
    "scope_of",
    "trace_table",
    "traceable_sources",
    "untraceable_outputs",
    "validate_scope",
]
