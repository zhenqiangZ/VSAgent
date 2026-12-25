"""RT5-S05 事实绑定与结果一致性（C5 v1.0.0）。

这个模块是结构化结果、数据表/报告、正式回答与主控摘要共用的**事实来源**：
需要精确引用的每个值都记录来源、版本、稳定对象键、字段、原值、单位、条件、
缺失分类与原因、展示精度和结果引用；展示文本与表格从同一份事实生成，发布前
再按稳定对象键核对，禁止按数组位置、行号、显示名或「数字在原文出现过」通过。

契约版本：``rt5-parallel-contracts/1.0.0``（字段与语义见
``docs/autonomy/RT5-PARALLEL-CONTRACTS.md`` 的 C5 节）。任务可自定内部数据结构：
``FactStore.from_payload`` 既能读 C5 事实数组，也能读常见的 ``objects`` 结果列表；
纯解释任务不强制构造事实、文件或表格。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import (
    Decimal,
    InvalidOperation,
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
)
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

CONTRACT_VERSION = "rt5-parallel-contracts/1.0.0"

FACT_FIELDS: tuple[str, ...] = (
    "fact_id",
    "source",
    "version",
    "object_key",
    "field",
    "value",
    "unit",
    "condition",
    "missing_kind",
    "missing_reason",
    "display_precision",
    "result_id",
)

# C5.1：字符串 "zero" 表示真实数值零；值为 JSON null 时必须用下面四种之一。
MISSING_KINDS: tuple[str, ...] = (
    "zero",
    "not_applicable",
    "untested",
    "read_error",
    "unknown",
)
NULL_MISSING_KINDS: tuple[str, ...] = (
    "not_applicable",
    "untested",
    "read_error",
    "unknown",
)
MISSING_KIND_LABELS: dict[str, str] = {
    "zero": "真实零",
    "not_applicable": "不适用",
    "untested": "未测",
    "read_error": "读取失败",
    "unknown": "原因未知",
}

RESULT_STATUSES: tuple[str, ...] = ("available", "partial", "blocked", "error")
VALIDATION_STATES: tuple[str, ...] = ("passed", "failed", "not_run")

ROUNDING_MODES = {
    "half_up": ROUND_HALF_UP,
    "half_even": ROUND_HALF_EVEN,
    "down": ROUND_DOWN,
    "floor": ROUND_FLOOR,
    "ceil": ROUND_CEILING,
}
# 舍入规则必须声明；渲染文本会写出“舍入：<mode>”。默认使用四舍五入（half_up），
# 与 Python 内置 round 的银行家舍入区分开，原值始终保留在 FactRecord.value。
DEFAULT_ROUNDING = "half_up"

# 程序可验证的检查（由本模块执行）与只能由模型/人判断的检查（本模块只标记待复核）。
PROGRAM_CHECKS: tuple[str, ...] = (
    "fact_schema",
    "value_matches_source",
    "object_key_binding",
    "unit_consistency",
    "version_consistency",
    "condition_consistency",
    "missing_explanation",
    "table_shape",
    "file_exists_readable",
    "source_attribution",
    "text_binding",
)
MODEL_REVIEW_CHECKS: tuple[str, ...] = (
    "explanation_reasonable",
    "conclusions_supported",
    "within_evidence_scope",
    "limitations_present",
    "user_question_answered",
)


class FactError(ValueError):
    """事实记录或一致性校验无法继续时抛出。"""


class FactVersionError(FactError):
    """来源版本与期望版本不一致（旧事实不得冒充新版本）。"""


class FactConsistencyError(FactError):
    """交付文本未通过事实一致性校验，受影响版本不得发布。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _decimal_text(value: Any) -> Decimal:
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as error:
        raise FactError(f"无法解析数值：{value!r}") from error


def _decimal_of(value: Any) -> Decimal:
    if not _is_number(value):
        raise FactError(f"不是数值：{value!r}")
    if isinstance(value, float) and not math.isfinite(value):
        raise FactError(f"数值不是有限数：{value!r}")
    try:
        return Decimal(str(value))
    except InvalidOperation as error:
        raise FactError(f"无法解析数值：{value!r}") from error


def normalize_unit(unit: str) -> str:
    """单位归一：只收敛同义写法，不凭空换算或补单位。"""
    text = str(unit or "").strip().lower()
    if text in ("", "unitless", "无量纲", "无单位", "none", "dimensionless"):
        return ""
    aliases = {
        "å": "angstrom",
        "a": "angstrom",
        "angstroms": "angstrom",
        "angstrom": "angstrom",
        "埃": "angstrom",
        "µm": "um",
        "μm": "um",
        "micrometer": "um",
        "microns": "um",
        "°c": "celsius",
        "°": "degree",
        "degrees": "degree",
        "percent": "%",
    }
    return aliases.get(text, text)


@dataclass(frozen=True)
class Issue:
    """一条程序校验发现。``severity="error"`` 阻止发布受影响版本。"""

    code: str
    message: str
    severity: str = "error"
    object_key: str = ""
    field: str = ""
    location: str = ""
    expected: Any = None
    actual: Any = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
        }
        for key in ("object_key", "field", "location", "expected", "actual"):
            value = getattr(self, key)
            if value not in ("", None):
                out[key] = value
        return out


def make_fact_id(
    source: str, version: str, object_key: str, field: str, condition: str = ""
) -> str:
    """按稳定身份生成事实编号：对象重排或换展示位置时编号不变。"""
    material = "\x1f".join([source, version, object_key, field, condition])
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]
    return f"fact_{digest}"


@dataclass(frozen=True)
class FactRecord:
    """C5.1 精确事实记录。构造即校验，旧字段别名不收。"""

    fact_id: str
    source: str
    version: str
    object_key: str
    field: str
    value: Any
    unit: str = ""
    condition: str = ""
    missing_kind: str | None = None
    missing_reason: str = ""
    display_precision: int = 2
    result_id: str = ""

    def __post_init__(self) -> None:
        for name in ("fact_id", "source", "version", "object_key", "field"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise FactError(f"事实字段 {name} 必须是非空字符串")
        for name in ("unit", "condition", "missing_reason", "result_id"):
            if not isinstance(getattr(self, name), str):
                raise FactError(f"事实字段 {name} 必须是字符串")
        precision = self.display_precision
        if isinstance(precision, bool) or not isinstance(precision, int) or precision < 0:
            raise FactError("display_precision 必须是非负整数")

        kind = self.missing_kind
        if kind is not None and kind not in MISSING_KINDS:
            raise FactError(
                "missing_kind 只能是 None、zero、not_applicable、untested、read_error、unknown；"
                f"收到 {kind!r}"
            )
        if self.value is None:
            if kind not in NULL_MISSING_KINDS:
                raise FactError(
                    "value 为 null 时必须用 not_applicable/untested/read_error/unknown 说明缺失类型"
                )
            if not self.missing_reason.strip():
                raise FactError("value 为 null 时 missing_reason 不能为空；未知就写 unknown 并说明影响")
        elif kind in NULL_MISSING_KINDS:
            raise FactError(f"missing_kind={kind} 只能用于 value=null")
        elif kind == "zero":
            if not _is_number(self.value) or _decimal_of(self.value) != 0:
                raise FactError("missing_kind=zero 表示真实零，value 必须为数值 0")
        if _is_number(self.value):
            _decimal_of(self.value)  # 拒绝 NaN / Inf

    @property
    def is_null(self) -> bool:
        return self.value is None

    @property
    def is_zero(self) -> bool:
        return self.missing_kind == "zero"

    @property
    def is_missing(self) -> bool:
        return self.value is None

    @property
    def stable_key(self) -> tuple[str, str, str, str]:
        """绑定键：对象键 + 字段 + 条件 + 版本。绝不含数组位置或显示名。"""
        return (self.object_key, self.field, self.condition, self.version)

    @property
    def key_without_version(self) -> tuple[str, str, str]:
        return (self.object_key, self.field, self.condition)

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in FACT_FIELDS}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FactRecord":
        if not isinstance(data, Mapping):
            raise FactError("事实记录必须是对象")
        extra = sorted(set(data) - set(FACT_FIELDS))
        if extra:
            raise FactError(
                "事实记录包含契约外字段（不接受旧字段别名）：" + "、".join(extra)
            )
        for required in ("fact_id", "source", "version", "object_key", "field", "value"):
            if required not in data:
                raise FactError(f"事实记录缺少必填字段：{required}")
        return cls(
            fact_id=data["fact_id"],
            source=data["source"],
            version=data["version"],
            object_key=data["object_key"],
            field=data["field"],
            value=data["value"],
            unit=str(data.get("unit") or ""),
            condition=str(data.get("condition") or ""),
            missing_kind=data.get("missing_kind"),
            missing_reason=str(data.get("missing_reason") or ""),
            display_precision=data.get("display_precision", 2),
            result_id=str(data.get("result_id") or ""),
        )


def validate_fact_mappings(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[FactRecord], list[Issue]]:
    """把原始记录转成事实；逐条收集 schema 失败而不是中途崩溃。"""
    facts: list[FactRecord] = []
    issues: list[Issue] = []
    for index, row in enumerate(rows):
        location = f"fact[{index}]"
        try:
            facts.append(FactRecord.from_dict(row))
        except FactError as error:
            issues.append(
                Issue(
                    code="schema_error",
                    message=str(error),
                    severity="error",
                    location=location,
                )
            )
    return facts, issues


def _extract_objects(
    payload: Mapping[str, Any],
    *,
    source: str,
    version_override: str = "",
    display_names: dict[str, str] | None = None,
    default_result_id: str = "",
) -> list[FactRecord]:
    """从任务自定的 ``objects`` 列表构造事实；只认稳定对象键，不依赖顺序。"""
    raw_version = (
        version_override
        or str(payload.get("version") or "")
        or str(payload.get("input_version") or "")
    )
    if not raw_version:
        raise FactError("结果缺少 version / input_version，无法绑定来源版本")
    default_unit = str(payload.get("unit") or "")
    default_condition = str(payload.get("condition") or "")
    default_precision = payload.get("display_precision", 2)
    default_result = str(payload.get("result_id") or default_result_id or "")
    objects = payload.get("objects")
    if not isinstance(objects, list):
        raise FactError("结果 payload 的 objects 必须是数组")
    facts: list[FactRecord] = []
    for index, row in enumerate(objects):
        if not isinstance(row, Mapping):
            raise FactError(f"objects[{index}] 必须是对象")
        object_key = str(row.get("object_key") or "").strip()
        field = str(row.get("field") or "").strip()
        if not object_key or not field:
            raise FactError(f"objects[{index}] 缺少 object_key 或 field")
        value = row.get("value")
        missing_kind = row.get("missing_kind")
        missing_reason = str(row.get("missing_reason") or "")
        if value is None and missing_kind in (None, ""):
            # 无法判断缺失类型时保留为未知，不能猜成 0 或 N/A。
            missing_kind = "unknown"
            missing_reason = missing_reason or "unknown: source did not record a missing reason"
        if row.get("missing_kind") == "null":
            # 契约里的 "null" 是 missing_kind 的 JSON null，不是字符串枚举。
            missing_kind = "unknown" if value is None else None
        version = str(row.get("version") or raw_version)
        condition = str(
            row.get("condition") if row.get("condition") is not None else default_condition
        )
        unit = str(row.get("unit") if row.get("unit") is not None else default_unit)
        precision = row.get("display_precision", default_precision)
        result_id = str(row.get("result_id") or default_result)
        display_name = str(row.get("display_name") or "").strip()
        if display_names is not None and display_name:
            # 显示名只用于展示；不参与绑定，重复显示名照常保留。
            display_names[object_key] = display_name
        fact_id = str(row.get("fact_id") or "").strip() or make_fact_id(
            source, version, object_key, field, condition
        )
        facts.append(
            FactRecord(
                fact_id=fact_id,
                source=source,
                version=version,
                object_key=object_key,
                field=field,
                value=value,
                unit=unit,
                condition=condition,
                missing_kind=missing_kind,
                missing_reason=missing_reason,
                display_precision=precision,
                result_id=result_id,
            )
        )
    return facts


@dataclass
class FactStore:
    """一次确认后的结构化事实集合。按稳定键查找；事实按身份排序，重排不影响。"""

    facts: tuple[FactRecord, ...] = ()
    source: str = ""
    version: str = ""
    fingerprint: str = ""
    display_names: dict[str, str] = field(default_factory=dict)
    supersedes: str = ""

    def __post_init__(self) -> None:
        ordered = tuple(
            sorted(
                self.facts,
                key=lambda item: (
                    item.object_key,
                    item.field,
                    item.condition,
                    item.version,
                    item.fact_id,
                ),
            )
        )
        self.facts = ordered
        seen_ids: set[str] = set()
        seen_keys: set[tuple[str, str, str, str]] = set()
        for fact in ordered:
            if fact.fact_id in seen_ids:
                raise FactError(f"fact_id 重复：{fact.fact_id}")
            seen_ids.add(fact.fact_id)
            key = fact.stable_key
            if key in seen_keys:
                raise FactError(
                    "同一对象/字段/条件/版本出现重复事实：" + "|".join(key)
                )
            seen_keys.add(key)
        if not self.source and ordered:
            sources = {fact.source for fact in ordered}
            if len(sources) == 1:
                self.source = next(iter(sources))
        if not self.version and ordered:
            versions = {fact.version for fact in ordered}
            if len(versions) == 1:
                self.version = next(iter(versions))

    @property
    def missing_values(self) -> int:
        """JSON null 的个数；真实零（missing_kind=zero）不算缺失。"""
        return sum(1 for fact in self.facts if fact.value is None)

    def valid_facts(self) -> list[FactRecord]:
        return [fact for fact in self.facts if fact.value is not None]

    def missing_facts(self) -> list[FactRecord]:
        return [fact for fact in self.facts if fact.value is None]

    def by_id(self, fact_id: str) -> FactRecord | None:
        for fact in self.facts:
            if fact.fact_id == fact_id:
                return fact
        return None

    def find(
        self,
        object_key: str,
        field_name: str | None = None,
        *,
        condition: str | None = None,
        version: str | None = None,
    ) -> list[FactRecord]:
        return [
            fact
            for fact in self.facts
            if fact.object_key == object_key
            and (field_name is None or fact.field == field_name)
            and (condition is None or fact.condition == condition)
            and (version is None or fact.version == version)
        ]

    def lookup(
        self,
        object_key: str,
        field_name: str,
        *,
        condition: str | None = None,
        version: str | None = None,
    ) -> FactRecord:
        found = self.find(
            object_key, field_name, condition=condition, version=version
        )
        if not found:
            raise FactError(f"事实不存在：{object_key}.{field_name}")
        if len(found) > 1:
            raise FactError(
                f"事实不唯一：{object_key}.{field_name} 有 {len(found)} 条（版本/条件需明确）"
            )
        return found[0]

    def fields(self) -> list[str]:
        return sorted({fact.field for fact in self.facts})

    def object_keys(self) -> list[str]:
        return sorted({fact.object_key for fact in self.facts})

    def conditions(self) -> list[str]:
        return sorted({fact.condition for fact in self.facts if fact.condition})

    def versions(self) -> list[str]:
        return sorted({fact.version for fact in self.facts})

    def version_conflicts(self) -> list[Issue]:
        groups: dict[tuple[str, str, str], set[str]] = {}
        for fact in self.facts:
            groups.setdefault(fact.key_without_version, set()).add(fact.version)
        issues: list[Issue] = []
        for (object_key, field_name, condition), versions in sorted(groups.items()):
            if len(versions) > 1:
                issues.append(
                    Issue(
                        code="ambiguous_version",
                        message=(
                            f"{object_key}.{field_name} 存在多个版本：{'、'.join(sorted(versions))}；"
                            "交付必须声明版本，不能混用"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=f"condition={condition}",
                    )
                )
        return issues


    def to_payload(self) -> dict[str, Any]:
        return {
            "contract_version": CONTRACT_VERSION,
            "source": self.source,
            "version": self.version,
            "fingerprint": self.fingerprint,
            "supersedes": self.supersedes,
            "display_names": dict(self.display_names),
            "facts": [fact.to_dict() for fact in self.facts],
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_payload(), ensure_ascii=False, indent=indent) + "\n"

    @classmethod
    def from_payload(
        cls,
        data: Any,
        *,
        source: str = "",
        version: str = "",
        fingerprint: str = "",
        expected_version: str = "",
    ) -> "FactStore":
        """解析 C5 事实数组或 ``objects`` 结果列表；版本不符即拒绝。"""
        if isinstance(data, list):
            rows = [row for row in data if isinstance(row, Mapping)]
            if rows and all("fact_id" in row for row in rows):
                facts, issues = validate_fact_mappings(rows)
                if issues:
                    raise FactError("；".join(issue.message for issue in issues))
                store = cls(
                    facts=tuple(facts),
                    source=source,
                    version=version,
                    fingerprint=fingerprint,
                )
            else:
                store = cls.from_payload(
                    {"objects": data, "version": version},
                    source=source,
                    version=version,
                    fingerprint=fingerprint,
                    expected_version=expected_version,
                )
            return store
        if not isinstance(data, Mapping):
            raise FactError("事实 payload 必须是对象或数组")
        display_names: dict[str, str] = {
            str(key): str(value)
            for key, value in (data.get("display_names") or {}).items()
        }
        if "facts" in data and isinstance(data.get("facts"), list):
            facts, issues = validate_fact_mappings(data["facts"])
            if issues:
                raise FactError("；".join(issue.message for issue in issues))
            store = cls(
                facts=tuple(facts),
                source=source or str(data.get("source") or ""),
                version=version or str(data.get("version") or ""),
                fingerprint=fingerprint or str(data.get("fingerprint") or ""),
                display_names=display_names,
                supersedes=str(data.get("supersedes") or ""),
            )
        elif "objects" in data:
            resolved_source = source or str(data.get("source") or "") or "result"
            resolved_version = version or str(
                data.get("version") or data.get("input_version") or ""
            )
            facts = _extract_objects(
                data,
                source=resolved_source,
                version_override=resolved_version,
                display_names=display_names,
                default_result_id=str(data.get("result_id") or ""),
            )
            store = cls(
                facts=tuple(facts),
                source=resolved_source,
                version=version or resolved_version,
                fingerprint=fingerprint or str(data.get("fingerprint") or ""),
                display_names=display_names,
                supersedes=str(data.get("supersedes") or ""),
            )
        else:
            raise FactError("事实 payload 需要 facts 或 objects 数组")
        if expected_version and store.version and store.version != expected_version:
            raise FactVersionError(
                f"来源版本不符：期望 {expected_version}，实际 {store.version}"
            )
        return store

    @classmethod
    def from_json_text(
        cls,
        text: str,
        *,
        source: str = "",
        expected_version: str = "",
        version: str = "",
    ) -> "FactStore":
        raw = text.encode("utf-8")
        fingerprint = hashlib.sha256(raw).hexdigest()
        data = json.loads(text)
        return cls.from_payload(
            data,
            source=source,
            version=version,
            fingerprint=fingerprint,
            expected_version=expected_version,
        )


def facts_from_result_file(
    path: Path | str,
    *,
    source: str = "",
    expected_version: str = "",
    version: str = "",
) -> FactStore:
    """读取结果 JSON 文件并构造事实集合；来源默认取文件名，摘要取字节哈希。"""
    file_path = Path(path)
    raw = file_path.read_bytes()
    fingerprint = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise FactError(f"结果文件无法解析：{file_path.name}：{error}") from error
    return FactStore.from_payload(
        data,
        source=source or file_path.name,
        version=version,
        fingerprint=fingerprint,
        expected_version=expected_version,
    )


def coerce_store(
    facts: "FactStore | Sequence[FactRecord] | None",
    *,
    source: str = "",
    version: str = "",
) -> FactStore | None:
    """把调用方传入的事实集合统一成 FactStore；None 表示没有精确事实。"""
    if facts is None:
        return None
    if isinstance(facts, FactStore):
        return facts
    records = list(facts)
    if not all(isinstance(item, FactRecord) for item in records):
        raise FactError("facts 必须是 FactStore 或 FactRecord 序列")
    return FactStore(facts=tuple(records), source=source, version=version)


@dataclass
class SourceComparison:
    """两个来源版本之间的差异；同版本内容变化是错误（旧事实不得冒充新版本）。"""

    changed: list[dict[str, Any]] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)


def compare_sources(old: FactStore, new: FactStore) -> SourceComparison:
    result = SourceComparison()
    old_map = {fact.key_without_version: fact for fact in old.facts}
    new_map = {fact.key_without_version: fact for fact in new.facts}
    for key in sorted(set(old_map) | set(new_map)):
        label = f"{key[0]}.{key[1]}"
        left = old_map.get(key)
        right = new_map.get(key)
        if left is None and right is not None:
            result.added.append(label)
            continue
        if right is None and left is not None:
            result.removed.append(label)
            continue
        assert left is not None and right is not None
        same = (
            left.value == right.value
            and normalize_unit(left.unit) == normalize_unit(right.unit)
            and left.missing_kind == right.missing_kind
            and left.condition == right.condition
        )
        if same:
            result.unchanged.append(label)
        else:
            result.changed.append(
                {
                    "object_key": key[0],
                    "field": key[1],
                    "condition": key[2],
                    "old_value": left.value,
                    "new_value": right.value,
                    "old_version": left.version,
                    "new_version": right.version,
                    "old_missing_kind": left.missing_kind,
                    "new_missing_kind": right.missing_kind,
                }
            )
    same_version = bool(old.version and new.version and old.version == new.version)
    content_changed = bool(result.changed or result.added or result.removed)
    fingerprint_changed = bool(
        old.fingerprint and new.fingerprint and old.fingerprint != new.fingerprint
    )
    if same_version and (content_changed or fingerprint_changed):
        result.issues.append(
            Issue(
                code="version_reused",
                message=(
                    f"来源内容已变化但版本仍为 {old.version}；旧事实不得冒充新版本，"
                    "必须替换版本号"
                ),
                severity="error",
            )
        )
    return result


def round_number(
    value: Any, precision: int, rounding: str = DEFAULT_ROUNDING
) -> Decimal:
    """按声明精度与舍入规则量化；不改写原值。"""
    if isinstance(precision, bool) or not isinstance(precision, int) or precision < 0:
        raise FactError("display_precision 必须是非负整数")
    if rounding not in ROUNDING_MODES:
        raise FactError(
            f"未声明的舍入规则：{rounding!r}；可用：{'、'.join(ROUNDING_MODES)}"
        )
    decimal = _decimal_of(value)
    quantum = Decimal(1).scaleb(-precision)
    return decimal.quantize(quantum, rounding=ROUNDING_MODES[rounding])


def format_number(
    value: Any, precision: int, rounding: str = DEFAULT_ROUNDING
) -> str:
    rounded = round_number(value, precision, rounding)
    return f"{rounded:.{precision}f}"


def format_fact_value(
    fact: FactRecord,
    *,
    rounding: str = DEFAULT_ROUNDING,
    with_reason: bool = True,
) -> str:
    """展示用值：数值按 display_precision 舍入；缺失保留 null 与原因。"""
    if fact.value is None:
        kind = fact.missing_kind or "unknown"
        if with_reason and fact.missing_reason:
            return f"null（missing_kind={kind}；{fact.missing_reason}）"
        return f"null（missing_kind={kind}）"
    if _is_number(fact.value):
        return format_number(fact.value, fact.display_precision, rounding)
    return str(fact.value)


def missing_impact(fact: FactRecord, valid_count: int = 0) -> str:
    """缺失对结论的影响；原因未知时保留未知，不改为确定原因。"""
    if fact.value is not None:
        if fact.is_zero:
            return "真实零是有效数值，不按缺失处理。"
        return ""
    kind = fact.missing_kind or "unknown"
    label = MISSING_KIND_LABELS.get(kind, kind)
    if kind == "unknown":
        text = "原因未知，不能据此推断该对象的结果"
    else:
        text = f"{label}，该对象没有可用数值"
    if valid_count > 0:
        text += f"；其余 {valid_count} 项有效结果按来源保留，不补造也不删除"
    return text + "。"


def missing_explanation(fact: FactRecord, valid_count: int = 0) -> str:
    if fact.value is not None:
        if fact.is_zero:
            return "真实零（missing_kind=zero）：是有效数值，不按缺失处理"
        return ""
    kind = fact.missing_kind or "unknown"
    label = MISSING_KIND_LABELS.get(kind, kind)
    impact = missing_impact(fact, valid_count)
    reason = fact.missing_reason or "未记录原因"
    return f"{label}（missing_kind={kind}）：{reason}；影响：{impact}"


def fact_snippets(
    store: FactStore, *, rounding: str = DEFAULT_ROUNDING
) -> list[str]:
    """正式回答/主控摘要可复用的精确事实片段（同一来源、同一版本、同一对象键）。"""
    lines: list[str] = []
    valid_count = len(store.valid_facts())
    for fact in store.facts:
        meta = [f"来源 {fact.source}", f"版本 {fact.version}"]
        if fact.condition:
            meta.append(f"条件 {fact.condition}")
        if fact.value is None:
            kind = fact.missing_kind or "unknown"
            impact = missing_impact(fact, valid_count)
            lines.append(
                f"{fact.object_key} {fact.field} = null（missing_kind={kind}："
                f"{fact.missing_reason}；影响：{impact}；{'；'.join(meta)}）"
            )
            continue
        unit = f" {fact.unit}" if fact.unit else ""
        text = f"{fact.object_key} {fact.field} = {format_fact_value(fact, rounding=rounding)}{unit}"
        extras = list(meta)
        if fact.is_zero:
            extras.insert(0, "missing_kind=zero，真实零")
        lines.append(f"{text}（{'；'.join(extras)}）")
    return lines


def annotate_inference(claim: str, basis: str = "") -> str:
    """证据范围外的解释必须标成推断，不能与已核实事实混写。"""
    detail = f"（{basis}）" if basis else ""
    return f"推断{detail}：{claim}"


def _selected_facts(
    store: FactStore,
    *,
    fields: Sequence[str] | None = None,
    condition: str | None = None,
    version: str | None = None,
) -> tuple[list[FactRecord], str, str]:
    selected = list(store.facts)
    if fields is not None:
        keep = set(fields)
        selected = [fact for fact in selected if fact.field in keep]
    if version is None:
        versions = sorted({fact.version for fact in selected})
        if len(versions) > 1:
            raise FactError(
                "事实集合含多个版本（" + "、".join(versions) + "），渲染前必须指定 version"
            )
        version = versions[0] if versions else ""
    selected = [fact for fact in selected if fact.version == version]
    conditions = sorted({fact.condition for fact in selected})
    if condition is None:
        if len(conditions) > 1:
            raise FactError(
                "事实集合含多个条件（" + "、".join(conditions) + "），渲染前必须指定 condition"
            )
        condition = conditions[0] if conditions else ""
    selected = [fact for fact in selected if fact.condition == condition]
    return selected, condition, version


def render_markdown_table(
    store: FactStore,
    *,
    fields: Sequence[str] | None = None,
    order: Sequence[str] | None = None,
    condition: str | None = None,
    version: str | None = None,
    rounding: str = DEFAULT_ROUNDING,
    display_names: Mapping[str, str] | None = None,
) -> str:
    """从同一份事实生成数据表；行按稳定对象键或显式声明的顺序排列。"""
    selected, _, _ = _selected_facts(
        store, fields=fields, condition=condition, version=version
    )
    if not selected:
        raise FactError("没有可渲染的事实")
    field_names = (
        list(fields)
        if fields is not None
        else sorted({fact.field for fact in selected})
    )
    names = dict(store.display_names)
    if display_names:
        names.update({str(key): str(value) for key, value in display_names.items()})
    include_name = any(name for name in names.values())
    objects = sorted({fact.object_key for fact in selected})
    if order is not None:
        ordered = [key for key in order if key in objects]
        ordered.extend(key for key in objects if key not in ordered)
        objects = ordered
    units: dict[str, str] = {}
    for fact in selected:
        previous = units.get(fact.field)
        if previous is not None and normalize_unit(previous) != normalize_unit(fact.unit):
            raise FactError(f"同一字段 {fact.field} 的单位不一致，不能合并成一列")
        units[fact.field] = fact.unit
    header = ["Object"]
    if include_name:
        header.append("Display name")
    for field_name in field_names:
        unit = units.get(field_name, "")
        header.append(f"{field_name} ({unit})" if unit else field_name)
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for object_key in objects:
        row = [object_key]
        if include_name:
            row.append(names.get(object_key, ""))
        for field_name in field_names:
            matches = [
                fact
                for fact in selected
                if fact.object_key == object_key and fact.field == field_name
            ]
            row.append(
                format_fact_value(matches[0], rounding=rounding) if matches else "—"
            )
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def render_delivery_markdown(
    store: FactStore,
    *,
    title: str = "结果报告",
    fields: Sequence[str] | None = None,
    order: Sequence[str] | None = None,
    condition: str | None = None,
    version: str | None = None,
    rounding: str = DEFAULT_ROUNDING,
    display_names: Mapping[str, str] | None = None,
) -> str:
    """从已确认事实重渲染一份可校验的交付报告（优先于修补模型转写稿）。"""
    selected, chosen_condition, chosen_version = _selected_facts(
        store, fields=fields, condition=condition, version=version
    )
    if not selected:
        raise FactError("没有可渲染的事实")
    valid_count = len([fact for fact in selected if fact.value is not None])
    table = render_markdown_table(
        store,
        fields=fields,
        order=order,
        condition=condition,
        version=version,
        rounding=rounding,
        display_names=display_names,
    )
    lines = [
        f"# {title}",
        "",
        f"来源：{store.source or '未记录'}",
        f"版本：{chosen_version or store.version or '未记录'}",
        f"条件：{chosen_condition or '未声明'}",
        f"展示精度：按各事实 display_precision；舍入：{rounding}（原值保留在事实记录与数据文件中）",
        "",
        table,
        "",
        "## 缺失与边界",
    ]
    boundary_rows = [
        fact for fact in selected if fact.value is None or fact.is_zero
    ]
    if not boundary_rows:
        lines.append("- 本范围内没有 null 或真实零项。")
    for fact in boundary_rows:
        if fact.value is None:
            lines.append(
                f"- {fact.object_key}（{fact.field}）：{missing_explanation(fact, valid_count)}"
            )
        else:
            lines.append(
                f"- {fact.object_key}（{fact.field}）：{missing_explanation(fact)}"
            )
    lines.extend(
        [
            "",
            "## 说明",
            "本表与数值直接由已确认事实生成；解释性结论需按证据范围另行复核。",
        ]
    )
    return "\n".join(lines) + "\n"


def pending_model_review() -> list[dict[str, Any]]:
    """模型/人工负责的判断项：程序只登记待复核，不冒充已通过。"""
    notes = {
        "explanation_reasonable": "解释与总结是否合理",
        "conclusions_supported": "结论是否有证据支持",
        "within_evidence_scope": "是否超出证据范围（超出须标为推断）",
        "limitations_present": "重要限制是否遗漏",
        "user_question_answered": "用户问题是否真正回答",
    }
    return [
        {
            "check": name,
            "reviewer": "model_or_human",
            "status": "pending_review",
            "note": notes[name],
        }
        for name in MODEL_REVIEW_CHECKS
    ]


@dataclass
class ConsistencyResult:
    """一次程序校验的结果。errors 阻止发布；review_required 标待复核。"""

    issues: list[Issue] = field(default_factory=list)
    review_required: list[dict[str, Any]] = field(default_factory=list)
    checked: dict[str, int] = field(default_factory=dict)
    program_checks: list[str] = field(default_factory=list)
    model_review: list[dict[str, Any]] = field(default_factory=list)
    missing_values: int = 0
    schema_state: str = "not_run"
    consistency_state: str = "not_run"
    scope: str = ""

    def __post_init__(self) -> None:
        if not self.model_review:
            self.model_review = pending_model_review()

    def add_issue(self, issue: Issue) -> None:
        self.issues.append(issue)

    def add_review(self, kind: str, detail: str, **extra: Any) -> None:
        item = {"kind": kind, "detail": detail, "reviewer": "model_or_human"}
        item.update(extra)
        self.review_required.append(item)

    def bump(self, key: str, amount: int = 1) -> None:
        self.checked[key] = self.checked.get(key, 0) + amount

    def mark_program_check(self, name: str) -> None:
        if name in PROGRAM_CHECKS and name not in self.program_checks:
            self.program_checks.append(name)

    @property
    def errors(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def complete(self) -> bool:
        return (
            self.ok
            and self.consistency_state == "passed"
            and not self.review_required
        )

    @property
    def status(self) -> str:
        if self.errors:
            return "blocked"
        if self.review_required:
            return "partial"
        return "available"

    def merge(self, other: "ConsistencyResult") -> None:
        self.issues.extend(other.issues)
        self.review_required.extend(other.review_required)
        for key, value in other.checked.items():
            self.bump(key, value)
        for name in other.program_checks:
            self.mark_program_check(name)
        if other.schema_state == "failed":
            self.schema_state = "failed"
        elif other.schema_state == "passed" and self.schema_state == "not_run":
            self.schema_state = "passed"
        if other.consistency_state == "failed":
            self.consistency_state = "failed"
        elif (
            other.consistency_state == "passed"
            and self.consistency_state != "failed"
        ):
            self.consistency_state = "passed"

    def validation_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema_state,
            "consistency": self.consistency_state,
            "missing_values": int(self.missing_values),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "complete": self.complete,
            "status": self.status,
            "scope": self.scope,
            "validation": self.validation_dict(),
            "checked": dict(self.checked),
            "program_checks": list(self.program_checks),
            "issues": [issue.to_dict() for issue in self.issues],
            "review_required": list(self.review_required),
            "model_review": list(self.model_review),
        }


@dataclass
class _MarkdownTable:
    header: list[str]
    rows: list[tuple[int, list[str]]]
    start_line: int


def _clean_md(text: str) -> str:
    value = str(text or "").replace("\u00a0", " ")
    value = value.replace("**", "").replace("__", "").replace("`", "")
    return value.strip()


def _split_md_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def _iter_markdown_tables(text: str) -> list[_MarkdownTable]:
    lines = text.splitlines()
    tables: list[_MarkdownTable] = []
    index = 0
    in_fence = False
    while index < len(lines):
        line = lines[index]
        if line.strip().startswith("```"):
            in_fence = not in_fence
            index += 1
            continue
        if in_fence or "|" not in line:
            index += 1
            continue
        if index + 1 < len(lines) and _TABLE_SEPARATOR.match(lines[index + 1]):
            header = _split_md_row(line)
            start_line = index + 1
            rows: list[tuple[int, list[str]]] = []
            cursor = index + 2
            while cursor < len(lines) and "|" in lines[cursor] and lines[cursor].strip():
                rows.append((cursor + 1, _split_md_row(lines[cursor])))
                cursor += 1
            tables.append(_MarkdownTable(header=header, rows=rows, start_line=start_line))
            index = cursor
            continue
        index += 1
    return tables


def _normalized_header(cell: str) -> str:
    return re.sub(r"\s+", " ", _clean_md(cell).lower()).strip()


def _is_object_header(cell: str) -> bool:
    name = _normalized_header(cell)
    if name in (
        "object", "object_key", "object key", "object id", "objectid",
        "对象", "对象键", "对象标识", "对象编号",
    ):
        return True
    return name.startswith("object_key") or name.startswith("object key")


def _is_display_header(cell: str) -> bool:
    name = _normalized_header(cell)
    return "display" in name or "显示名" in name or "名称" in name or name == "name"


_FIELD_HEADER = re.compile(
    r"^(?P<field>[A-Za-z_][A-Za-z0-9_.-]*)\s*"
    r"(?:[（(\[]\s*(?P<unit>[^)）\]]+?)\s*[)）\]])?$"
)


def _parse_field_header(cell: str) -> tuple[str, str] | None:
    if _is_object_header(cell) or _is_display_header(cell):
        return None
    cleaned = _clean_md(cell)
    match = _FIELD_HEADER.match(cleaned)
    if not match:
        return None
    field_name = match.group("field")
    if field_name.lower() in (
        "no", "no.", "#", "index", "row", "row_id", "id", "status",
        "version", "condition", "unit", "source", "note", "missing_kind",
        "missing_reason",
    ):
        return None
    return field_name, (match.group("unit") or "").strip()


def _extract_metadata(text: str) -> dict[str, str]:
    keys = {
        "source": ("来源", "source"),
        "version": ("版本", "version"),
        "condition": ("条件", "condition"),
        "rounding": ("舍入", "rounding"),
        "precision": ("展示精度", "precision"),
    }
    found: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip().lstrip("-* ").strip()
        for name, labels in keys.items():
            for label in labels:
                match = re.match(
                    rf"^{re.escape(label)}\s*[：:]\s*(.+?)\s*$", stripped, re.I
                )
                if match and name not in found:
                    found[name] = match.group(1).strip()
    return found


_MISSING_CLAIM = re.compile(r"missing_kind\s*[=:：]\s*([A-Za-z_]+)", re.I)
_CELL_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
_NULL_WORD = re.compile(
    r"^(null|none|n/?a|nan|缺失|未测|不适用|读取失败|未知|无数据|未计算)",
    re.I,
)
_UNIT_TAIL = re.compile(
    r"^\s*(?:[（(]\s*([^)）]+?)\s*[)）]|([A-Za-zÅå°µμ%][A-Za-zÅå°µμ%/]*))?\s*$"
)


def _missing_claim_in(text: str) -> str:
    match = _MISSING_CLAIM.search(text)
    if match:
        kind = match.group(1).lower()
        return kind if kind in MISSING_KINDS else match.group(1)
    lowered = text.lower()
    for kind in NULL_MISSING_KINDS:
        if kind in lowered:
            return kind
    for kind, label in MISSING_KIND_LABELS.items():
        if kind in NULL_MISSING_KINDS and label in text:
            return kind
    return ""


def _has_explanation(rest: str) -> bool:
    stripped = rest.strip().strip("()（）[]【】:：;；,，.。 -—")
    return bool(re.search(r"[0-9A-Za-z\u4e00-\u9fff]", stripped))


def _parse_cell(cell: str) -> dict[str, Any]:
    cleaned = _clean_md(cell)
    if not cleaned:
        return {"kind": "empty", "text": cleaned}
    if cleaned in ("-", "—", "–", "--"):
        return {"kind": "null", "text": cleaned, "explanation": "", "claim": ""}
    if _NULL_WORD.match(cleaned):
        match = _NULL_WORD.match(cleaned)
        assert match is not None
        rest = cleaned[match.end():]
        return {
            "kind": "null",
            "text": cleaned,
            "explanation": rest.strip(),
            "has_explanation": _has_explanation(rest),
            "claim": _missing_claim_in(cleaned),
        }
    match = _CELL_NUMBER.search(cleaned)
    if match:
        number_text = match.group(0)
        tail = cleaned[match.end():]
        unit = ""
        unit_match = _UNIT_TAIL.match(tail)
        if unit_match:
            unit = (unit_match.group(1) or unit_match.group(2) or "").strip()
        return {
            "kind": "number",
            "text": cleaned,
            "number": number_text,
            "unit": unit,
            "tail": tail.strip(),
        }
    return {"kind": "text", "text": cleaned}


def _other_object_hint(
    store: FactStore,
    object_key: str,
    field_name: str,
    number_text: str,
    rounding: str = DEFAULT_ROUNDING,
    version: str | None = None,
) -> str:
    try:
        decimal = Decimal(number_text)
    except InvalidOperation:
        return ""
    for fact in store.facts:
        if fact.object_key == object_key or fact.field != field_name:
            continue
        if version and fact.version != version:
            continue
        if not _is_number(fact.value):
            continue
        raw = Decimal(str(fact.value))
        rounded = round_number(fact.value, fact.display_precision, rounding)
        if decimal in (raw, rounded):
            return fact.object_key
    return ""


def _reason_preserved(cell_text: str, reason: str) -> bool:
    if not reason.strip():
        return True
    lowered = cell_text.lower()
    if reason.lower() in lowered:
        return True
    words = [
        token
        for token in re.findall(r"[0-9A-Za-z\u4e00-\u9fff]{2,}", reason.lower())
        if len(token) >= 3
    ]
    return any(token in lowered for token in words)


def _add_issue_if_absent(result: ConsistencyResult, issue: Issue) -> None:
    for existing in result.issues:
        if (
            existing.code == issue.code
            and existing.object_key == issue.object_key
            and existing.field == issue.field
            and existing.message == issue.message
        ):
            return
    result.add_issue(issue)


def _check_cell(
    fact: FactRecord,
    cell: str,
    *,
    header_unit: str,
    rounding: str,
    store: FactStore,
    version: str | None,
    location: str,
    result: ConsistencyResult,
) -> None:
    parsed = _parse_cell(cell)
    kind = parsed["kind"]
    result.bump("cells")
    if kind == "empty":
        result.add_issue(
            Issue(
                code="missing_cell",
                message=f"{fact.object_key}.{fact.field} 单元格为空，无法核对",
                object_key=fact.object_key,
                field=fact.field,
                location=location,
            )
        )
        return
    if kind == "null":
        if fact.value is None:
            claim = str(parsed.get("claim") or "")
            if claim and claim in MISSING_KINDS and claim != fact.missing_kind:
                result.add_issue(
                    Issue(
                        code="missing_kind_mismatch",
                        message=(
                            f"{fact.object_key}.{fact.field} 缺失类型是 {fact.missing_kind}，"
                            f"表格写成 {claim}"
                        ),
                        object_key=fact.object_key,
                        field=fact.field,
                        location=location,
                        expected=fact.missing_kind,
                        actual=claim,
                    )
                )
            if not parsed.get("has_explanation"):
                result.add_issue(
                    Issue(
                        code="missing_explanation_missing",
                        message=(
                            f"{fact.object_key}.{fact.field} 为 null，必须写明缺失类型/原因与影响，"
                            "不能只写 null 或占位符"
                        ),
                        object_key=fact.object_key,
                        field=fact.field,
                        location=location,
                    )
                )
            elif fact.missing_reason and not _reason_preserved(
                str(parsed.get("text") or ""), fact.missing_reason
            ):
                result.add_review(
                    "missing_reason_review",
                    f"{fact.object_key}.{fact.field} 缺失原因未按来源保留（来源：{fact.missing_reason}）",
                    location=location,
                    object_key=fact.object_key,
                )
            result.bump("missing_cells")
            return
        if fact.is_zero:
            result.add_issue(
                Issue(
                    code="zero_written_as_missing",
                    message=(
                        f"{fact.object_key}.{fact.field} 是真实零（missing_kind=zero），"
                        "不能写成缺失/空值"
                    ),
                    object_key=fact.object_key,
                    field=fact.field,
                    location=location,
                    expected=fact.value,
                    actual=parsed.get("text"),
                )
            )
            return
        result.add_issue(
            Issue(
                code="value_mismatch",
                message=(
                    f"{fact.object_key}.{fact.field} 来源有值 "
                    f"{format_fact_value(fact, rounding=rounding)}，"
                    f"表格却写成缺失（{parsed.get('text')}）"
                ),
                object_key=fact.object_key,
                field=fact.field,
                location=location,
                expected=fact.value,
                actual="null",
            )
        )
        return
    candidate_unit = header_unit or str(parsed.get("unit") or "")
    if candidate_unit:
        if normalize_unit(candidate_unit) != normalize_unit(fact.unit):
            result.add_issue(
                Issue(
                    code="unit_mismatch",
                    message=(
                        f"{fact.object_key}.{fact.field} 单位为 {fact.unit or '无量纲'}，"
                        f"表格写成 {candidate_unit}"
                    ),
                    object_key=fact.object_key,
                    field=fact.field,
                    location=location,
                    expected=fact.unit,
                    actual=candidate_unit,
                )
            )
    elif fact.unit:
        result.add_issue(
            Issue(
                code="unit_missing",
                message=f"{fact.object_key}.{fact.field} 缺少单位 {fact.unit}",
                object_key=fact.object_key,
                field=fact.field,
                location=location,
                expected=fact.unit,
                actual="",
            )
        )
    if kind == "number":
        number_text = str(parsed["number"])
        if fact.value is None:
            result.add_issue(
                Issue(
                    code="value_for_missing_fact",
                    message=(
                        f"{fact.object_key}.{fact.field} 来源为 null"
                        f"（missing_kind={fact.missing_kind}），表格不得写成数值 {number_text}"
                    ),
                    object_key=fact.object_key,
                    field=fact.field,
                    location=location,
                    expected=None,
                    actual=number_text,
                )
            )
            return
        if not _is_number(fact.value):
            if _clean_md(str(fact.value)) != _clean_md(str(parsed.get("text") or "")):
                result.add_issue(
                    Issue(
                        code="value_mismatch",
                        message=(
                            f"{fact.object_key}.{fact.field} 期望 {fact.value!r}，"
                            f"表格写的是 {parsed.get('text')!r}"
                        ),
                        object_key=fact.object_key,
                        field=fact.field,
                        location=location,
                        expected=fact.value,
                        actual=parsed.get("text"),
                    )
                )
            else:
                result.bump("values_checked")
            return
        decimal = _decimal_text(parsed["number"])
        raw = _decimal_of(fact.value)
        rounded = round_number(fact.value, fact.display_precision, rounding)
        if decimal not in (raw, rounded):
            hint = _other_object_hint(
                store, fact.object_key, fact.field, number_text, rounding, version
            )
            message = (
                f"对象 {fact.object_key} 字段 {fact.field} 期望 "
                f"{format_fact_value(fact, rounding=rounding)}（原值 {fact.value}），"
                f"表格写的是 {number_text}"
            )
            if hint:
                message += f"；该数值与 {hint} 相同，疑似对象错配"
            result.add_issue(
                Issue(
                    code="value_mismatch",
                    message=message,
                    object_key=fact.object_key,
                    field=fact.field,
                    location=location,
                    expected=fact.value,
                    actual=parsed["number"],
                )
            )
        else:
            result.bump("values_checked")
        return
    if fact.value is None:
        result.add_issue(
            Issue(
                code="unparsed_value",
                message=(
                    f"{fact.object_key}.{fact.field} 来源为 null，表格内容无法识别为缺失说明："
                    f"{parsed.get('text')!r}"
                ),
                object_key=fact.object_key,
                field=fact.field,
                location=location,
            )
        )
    elif not _is_number(fact.value):
        if _clean_md(str(fact.value)) != _clean_md(str(parsed.get("text") or "")):
            result.add_issue(
                Issue(
                    code="value_mismatch",
                    message=(
                        f"{fact.object_key}.{fact.field} 期望 {fact.value!r}，"
                        f"表格写的是 {parsed.get('text')!r}"
                    ),
                    object_key=fact.object_key,
                    field=fact.field,
                    location=location,
                    expected=fact.value,
                    actual=parsed.get("text"),
                )
            )
    else:
        result.add_issue(
            Issue(
                code="unparsed_value",
                message=(
                    f"{fact.object_key}.{fact.field} 应为数值，表格内容无法解析："
                    f"{parsed.get('text')!r}"
                ),
                object_key=fact.object_key,
                field=fact.field,
                location=location,
            )
        )



def _check_markdown_tables(
    text: str,
    store: FactStore,
    result: ConsistencyResult,
    *,
    meta: Mapping[str, str],
    version: str,
    rounding: str,
    require_all_facts: bool = True,
) -> int:
    tables = _iter_markdown_tables(text)
    known_fields = set(store.fields())
    data_tables = 0
    warned_condition = False
    for table in tables:
        object_index = next(
            (i for i, cell in enumerate(table.header) if _is_object_header(cell)),
            None,
        )
        if object_index is None:
            continue
        field_columns: list[tuple[int, str, str]] = []
        for index, cell in enumerate(table.header):
            if index == object_index:
                continue
            parsed_header = _parse_field_header(cell)
            if parsed_header is not None:
                field_columns.append((index, parsed_header[0], parsed_header[1]))
        matching = [item for item in field_columns if item[1] in known_fields]
        if not matching:
            continue
        data_tables += 1
        result.bump("tables")
        result.mark_program_check("table_shape")
        result.mark_program_check("object_key_binding")
        table_fields = {field_name for _, field_name, _ in matching}
        expected_pairs: set[tuple[str, str]] = set()
        for fact in store.facts:
            if fact.field in table_fields and (not version or fact.version == version):
                expected_pairs.add((fact.object_key, fact.field))
        seen_objects: set[str] = set()
        seen_pairs: set[tuple[str, str]] = set()
        object_keys = {fact.object_key for fact in store.facts}
        display_values = {value for value in store.display_names.values() if value}
        for line_no, raw_cells in table.rows:
            result.bump("table_rows")
            cells = list(raw_cells)
            if len(cells) != len(table.header):
                result.add_issue(
                    Issue(
                        code="row_width",
                        message=(
                            f"表格行有 {len(cells)} 列，表头有 {len(table.header)} 列；"
                            "行列表格不完整"
                        ),
                        location=f"line {line_no}",
                    )
                )
                cells = (cells + [""] * len(table.header))[: len(table.header)]
            location = f"line {line_no}"
            object_text = _clean_md(cells[object_index]).strip()
            if object_text not in object_keys:
                if object_text in display_values:
                    result.add_issue(
                        Issue(
                            code="display_name_binding",
                            message=(
                                f"表格按显示名“{object_text}”绑定对象；必须使用稳定对象键"
                                "（同一显示名可对应多个对象）"
                            ),
                            location=location,
                            actual=object_text,
                        )
                    )
                else:
                    result.add_issue(
                        Issue(
                            code="unknown_object",
                            message=f"表格对象“{object_text}”不在已确认事实中",
                            location=location,
                            actual=object_text,
                        )
                    )
                continue
            object_key = object_text
            if object_key in seen_objects:
                result.add_issue(
                    Issue(
                        code="duplicate_object_row",
                        message=f"对象 {object_key} 在表格中重复出现，无法确认哪一行有效",
                        object_key=object_key,
                        location=location,
                    )
                )
            seen_objects.add(object_key)
            for column_index, field_name, header_unit in matching:
                cell = cells[column_index] if column_index < len(cells) else ""
                matches = store.find(object_key, field_name)
                if version:
                    filtered = [item for item in matches if item.version == version]
                    if not filtered and matches:
                        result.add_issue(
                            Issue(
                                code="stale_version",
                                message=(
                                    f"{object_key}.{field_name} 来源版本是 "
                                    f"{matches[0].version}，交付声明版本为 {version}"
                                ),
                                object_key=object_key,
                                field=field_name,
                                location=location,
                            )
                        )
                    matches = filtered
                if len(matches) > 1 and meta.get("condition"):
                    matches = [
                        item for item in matches if item.condition == meta["condition"]
                    ] or matches
                if not matches:
                    parsed_cell = _parse_cell(cell)
                    if parsed_cell["kind"] in ("empty", "null") or parsed_cell.get(
                        "text"
                    ) in ("—", "-", "–"):
                        continue
                    result.add_issue(
                        Issue(
                            code="unknown_object_field",
                            message=f"来源中没有 {object_key}.{field_name}，表格不能写入数值",
                            object_key=object_key,
                            field=field_name,
                            location=location,
                        )
                    )
                    continue
                if len(matches) > 1:
                    result.add_issue(
                        Issue(
                            code="ambiguous_fact",
                            message=(
                                f"{object_key}.{field_name} 有多条条件/版本事实，"
                                "交付需明确条件与版本"
                            ),
                            object_key=object_key,
                            field=field_name,
                            location=location,
                        )
                    )
                    continue
                fact = matches[0]
                seen_pairs.add((object_key, field_name))
                stated_condition = meta.get("condition", "")
                if (
                    stated_condition
                    and stated_condition not in ("未声明",)
                    and fact.condition
                    and stated_condition != fact.condition
                ):
                    result.add_issue(
                        Issue(
                            code="condition_mismatch",
                            message=(
                                f"{object_key}.{field_name} 条件为 {fact.condition}，"
                                f"交付声明 {stated_condition}"
                            ),
                            object_key=object_key,
                            field=field_name,
                            location=location,
                            expected=fact.condition,
                            actual=stated_condition,
                        )
                    )
                _check_cell(
                    fact,
                    cell,
                    header_unit=header_unit,
                    rounding=rounding,
                    store=store,
                    version=version or None,
                    location=location,
                    result=result,
                )
        if require_all_facts:
            for object_key, field_name in sorted(expected_pairs):
                if (object_key, field_name) in seen_pairs:
                    continue
                result.add_issue(
                    Issue(
                        code="missing_row",
                        message=(
                            f"表格缺少 {object_key}.{field_name} 行；缺失项必须保留并"
                            "说明原因，不能省略或补造数值"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=f"line {table.start_line}",
                    )
                )
        if (
            data_tables
            and store.conditions()
            and not meta.get("condition")
            and not warned_condition
        ):
            warned_condition = True
            result.add_issue(
                Issue(
                    code="condition_unstated",
                    message=(
                        "表格未声明条件（来源条件："
                        + "、".join(store.conditions())
                        + "）；条件一致性未能核验"
                    ),
                    severity="warning",
                )
            )
    return data_tables


_SENTENCE_SPLIT = re.compile(r"[。；;！!？?\n]|(?<!\d)[，,]")
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_./])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![0-9_/])"
)
_UNIT_AFTER = re.compile(
    r"^\s*[（(]?\s*(angstroms?|nm|µm|μm|um|mm|cm|m|kcal/mol|kj/mol|%|°c|"
    r"degrees?|°|å|埃)(?![A-Za-z])",
    re.I,
)
_COUNT_CLASSIFIERS = set("项个条次种行列份步轮组位名页章节年月日天小时分钟秒")
_DATE_MASK = re.compile(
    r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b|\b\d{1,2}:\d{2}(?::\d{2})?\b"
)
_IDENTIFIER_MASK = re.compile(
    r"\b(?:v\d+|row_\d+|meta_\d+|[A-Za-z_]+#\d+|[A-Za-z]+_\d+)\b"
)


def _object_occurrences(
    segment: str, store: FactStore
) -> tuple[list[tuple[int, int, str]], list[str]]:
    keys = sorted({fact.object_key for fact in store.facts}, key=len, reverse=True)
    spans: list[tuple[int, int, str]] = []
    ordered: list[tuple[int, str]] = []
    for key in keys:
        pattern = re.compile(
            r"(?<![A-Za-z0-9_])" + re.escape(key) + r"(?![A-Za-z0-9_])"
        )
        for match in pattern.finditer(segment):
            if any(
                not (match.end() <= start or match.start() >= end)
                for start, end, _ in spans
            ):
                continue
            spans.append((match.start(), match.end(), key))
            ordered.append((match.start(), key))
    ordered.sort()
    unique: list[str] = []
    for _, key in ordered:
        if key not in unique:
            unique.append(key)
    return spans, unique


def _mask_segment(segment: str, spans: list[tuple[int, int, str]]) -> str:
    chars = list(segment)
    for start, end, _ in spans:
        for index in range(start, min(end, len(chars))):
            chars[index] = " "
    masked = "".join(chars)
    masked = _DATE_MASK.sub(lambda match: " " * len(match.group(0)), masked)
    masked = _IDENTIFIER_MASK.sub(lambda match: " " * len(match.group(0)), masked)
    return masked


def _segment_numbers(masked: str) -> list[tuple[str, str]]:
    numbers: list[tuple[str, str]] = []
    for match in _NUMBER_RE.finditer(masked):
        after = masked[match.end():]
        remainder = after.lstrip()
        if remainder and remainder[0] in _COUNT_CLASSIFIERS:
            continue
        unit = ""
        unit_match = _UNIT_AFTER.match(after)
        if unit_match:
            unit = normalize_unit(unit_match.group(1))
        numbers.append((match.group(0), unit))
    return numbers


def _match_value(
    number_text: str, facts: Sequence[FactRecord], rounding: str
) -> FactRecord | None:
    try:
        decimal = Decimal(number_text)
    except InvalidOperation:
        return None
    for fact in facts:
        if fact.value is None or not _is_number(fact.value):
            continue
        raw = Decimal(str(fact.value))
        rounded = round_number(fact.value, fact.display_precision, rounding)
        if decimal in (raw, rounded):
            return fact
    return None


def _check_number_for_object(
    object_key: str,
    number_text: str,
    unit: str,
    store: FactStore,
    result: ConsistencyResult,
    *,
    segment: str,
    field_hint: str | None,
    version: str,
    rounding: str,
) -> None:
    result.bump("numbers")
    base = store.find(object_key, field_hint, version=version or None)
    if not base:
        result.add_issue(
            Issue(
                code="unknown_object_field",
                message=f"正文引用了已确认事实中不存在的 {object_key}.{field_hint or '*'}",
                object_key=object_key,
                field=field_hint or "",
                location=segment[:120],
            )
        )
        return
    matched = _match_value(number_text, base, rounding)
    if matched is not None:
        result.bump("bindings")
        result.mark_program_check("value_matches_source")
        result.mark_program_check("object_key_binding")
        if unit and normalize_unit(matched.unit) != unit:
            result.add_issue(
                Issue(
                    code="unit_mismatch",
                    message=(
                        f"{object_key}.{matched.field} 单位为 {matched.unit or '无量纲'}，"
                        f"正文写成 {unit}"
                    ),
                    object_key=object_key,
                    field=matched.field,
                    location=segment[:120],
                    expected=matched.unit,
                    actual=unit,
                )
            )
        return
    numeric = [fact for fact in base if fact.value is not None and _is_number(fact.value)]
    if not numeric:
        result.add_issue(
            Issue(
                code="value_for_missing_fact",
                message=(
                    f"{object_key} 来源为 null（missing_kind={base[0].missing_kind}），"
                    f"正文不得写成数值 {number_text}"
                ),
                object_key=object_key,
                field=base[0].field,
                location=segment[:120],
                expected=None,
                actual=number_text,
            )
        )
        return
    matches_other = ""
    try:
        decimal = Decimal(number_text)
        for fact in store.facts:
            if fact.object_key == object_key or fact.value is None:
                continue
            if not _is_number(fact.value):
                continue
            if decimal in (
                Decimal(str(fact.value)),
                round_number(fact.value, fact.display_precision, rounding),
            ):
                matches_other = fact.object_key
                break
    except InvalidOperation:
        pass
    expected_values = [fact.value for fact in numeric]
    message = (
        f"正文把 {object_key}.{numeric[0].field} 写成 {number_text}；"
        f"来源（版本 {numeric[0].version}）的值为 {expected_values}"
    )
    if matches_other:
        message += f"；该数值与 {matches_other} 相同，疑似对象错配"
    result.add_issue(
        Issue(
            code="text_value_mismatch",
            message=message,
            object_key=object_key,
            field=numeric[0].field,
            location=segment[:120],
            expected=expected_values[0] if len(expected_values) == 1 else expected_values,
            actual=number_text,
        )
    )


def _check_prose(
    text: str,
    store: FactStore,
    result: ConsistencyResult,
    *,
    version: str,
    rounding: str,
) -> None:
    tables = _iter_markdown_tables(text)
    skip_lines: set[int] = set()
    for table in tables:
        skip_lines.add(table.start_line)
        skip_lines.add(table.start_line + 1)
        for line_no, _ in table.rows:
            skip_lines.add(line_no)
    display_map: dict[str, set[str]] = {}
    for object_key, name in store.display_names.items():
        if name:
            display_map.setdefault(name, set()).add(object_key)
    fields = store.fields()
    lines = text.splitlines()
    in_fence = False
    for line_no, line in enumerate(lines, 1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or line_no in skip_lines:
            continue
        for raw_segment in _SENTENCE_SPLIT.split(line):
            segment = raw_segment.strip()
            if not segment:
                continue
            result.bump("segments")
            spans, keys = _object_occurrences(segment, store)
            masked = _mask_segment(segment, spans)
            numbers = _segment_numbers(masked)
            if not keys:
                if not numbers:
                    continue
                display_only = False
                for name, objects in display_map.items():
                    if name and name in segment:
                        kind = (
                            "ambiguous_display_name"
                            if len(objects) > 1
                            else "display_name_only_binding"
                        )
                        result.add_review(
                            kind,
                            f"自由文本只出现显示名“{name}”而没有稳定对象键：{segment[:120]}",
                            objects=sorted(objects),
                        )
                        display_only = True
                if not display_only:
                    result.add_review(
                        "unbound_number",
                        f"自由文本中的数值没有对象键绑定：{segment[:120]}",
                        numbers=[number for number, _ in numbers],
                    )
                continue
            if not numbers:
                continue
            field_hint = None
            mentioned_fields = [
                field_name
                for field_name in fields
                if re.search(
                    r"(?<![A-Za-z0-9_])"
                    + re.escape(field_name)
                    + r"(?![A-Za-z0-9_])",
                    segment,
                    re.I,
                )
            ]
            if len(mentioned_fields) == 1:
                field_hint = mentioned_fields[0]
            if len(keys) == 1:
                for number_text, unit in numbers:
                    _check_number_for_object(
                        keys[0],
                        number_text,
                        unit,
                        store,
                        result,
                        segment=segment,
                        field_hint=field_hint,
                        version=version,
                        rounding=rounding,
                    )
            elif "分别" in segment and len(numbers) == len(keys):
                for object_key, (number_text, unit) in zip(keys, numbers):
                    _check_number_for_object(
                        object_key,
                        number_text,
                        unit,
                        store,
                        result,
                        segment=segment,
                        field_hint=field_hint,
                        version=version,
                        rounding=rounding,
                    )
            else:
                result.add_review(
                    "multi_object_segment",
                    f"多个对象与数值无法自动配对：{segment[:120]}",
                    objects=list(keys),
                    numbers=[number for number, _ in numbers],
                )


def validate_text_bindings(
    text: str,
    facts: "FactStore | Sequence[FactRecord] | None",
    *,
    scope: str = "text",
    expected_version: str | None = None,
    require_all_facts: bool = True,
    rounding: str | None = None,
) -> ConsistencyResult:
    """核对报告/正式回答/主控摘要中的可定位绑定；未覆盖部分交模型复核。"""
    result = ConsistencyResult(scope=scope)
    store = coerce_store(facts)
    if store is None:
        result.add_review(
            "no_confirmed_facts",
            "没有确认后的事实，无法执行数值/对象绑定校验",
        )
        return result
    result.missing_values = store.missing_values
    result.schema_state = "passed"
    result.mark_program_check("fact_schema")
    for issue in store.version_conflicts():
        result.add_issue(issue)
    if expected_version and store.version and store.version != expected_version:
        result.add_issue(
            Issue(
                code="stale_version",
                message=(
                    f"来源版本为 {store.version}，期望 {expected_version}；"
                    "旧版本事实不得冒充新版本"
                ),
                location=scope,
            )
        )
    meta = _extract_metadata(text)
    if meta.get("source") and store.source:
        stated = meta["source"].strip()
        if stated != store.source and Path(stated).name != Path(store.source).name:
            result.add_issue(
                Issue(
                    code="source_mismatch",
                    message=(
                        f"交付声称来源 {stated}，当前确认来源是 {store.source}；"
                        "不能把别处结果算作本次来源"
                    ),
                    location=scope,
                    expected=store.source,
                    actual=stated,
                )
            )
    meta_version = meta.get("version", "")
    if meta_version and store.version and meta_version != store.version:
        result.add_issue(
            Issue(
                code="stale_version",
                message=(
                    f"交付声明版本 {meta_version}，当前来源版本是 {store.version}"
                ),
                location=scope,
                expected=store.version,
                actual=meta_version,
            )
        )
    versions = store.versions()
    version = (
        expected_version
        or meta_version
        or (store.version or (versions[0] if len(versions) == 1 else ""))
    )
    stated_condition = meta.get("condition", "")
    if (
        stated_condition
        and stated_condition not in ("未声明",)
        and store.conditions()
        and stated_condition not in store.conditions()
    ):
        result.add_issue(
            Issue(
                code="condition_mismatch",
                message=(
                    f"交付声明条件 {stated_condition}，来源条件为 "
                    + "、".join(store.conditions())
                ),
                location=scope,
                actual=stated_condition,
            )
        )
    effective_rounding = rounding or meta.get("rounding") or DEFAULT_ROUNDING
    if effective_rounding not in ROUNDING_MODES:
        result.add_issue(
            Issue(
                code="rounding_undeclared",
                message=(
                    f"未声明的舍入规则 {effective_rounding!r}；必须写明舍入依据"
                ),
                location=scope,
                actual=effective_rounding,
            )
        )
        effective_rounding = DEFAULT_ROUNDING
    result.bump("facts", len(store.facts))
    table_count = _check_markdown_tables(
        text,
        store,
        result,
        meta=meta,
        version=version,
        rounding=effective_rounding,
        require_all_facts=require_all_facts,
    )
    _check_prose(
        text,
        store,
        result,
        version=version,
        rounding=effective_rounding,
    )
    result.mark_program_check("missing_explanation")
    result.mark_program_check("version_consistency")
    result.mark_program_check("condition_consistency")
    if result.errors:
        result.consistency_state = "failed"
    elif table_count > 0 or result.checked.get("bindings", 0) > 0:
        result.consistency_state = "passed"
    else:
        result.consistency_state = "not_run"
        if text.strip():
            result.add_review(
                "unverified_text",
                "自由文本没有可定位的对象/数值绑定，程序未校验语义；需模型/人工复核",
            )
    return result


def validate_formal_answer(
    text: str,
    facts: "FactStore | Sequence[FactRecord] | None",
    **kwargs: Any,
) -> ConsistencyResult:
    """正式回答/主控摘要的复核入口（发布前必须重新调用一次）。"""
    return validate_text_bindings(text, facts, scope="formal_answer", **kwargs)


def recheck_principal_summary(
    text: str,
    facts: "FactStore | Sequence[FactRecord] | None",
    **kwargs: Any,
) -> ConsistencyResult:
    """主控重新组织摘要后的关键事实复核；一次通过不等于全链路通过。"""
    return validate_text_bindings(text, facts, scope="principal_summary", **kwargs)


def _norm_column(name: str) -> str:
    return re.sub(r"\s+", " ", _clean_md(name).lower()).strip()


def _csv_column_index(header: list[str], names: tuple[str, ...]) -> int | None:
    normalized = [_norm_column(cell) for cell in header]
    for index, cell in enumerate(normalized):
        if cell in names:
            return index
    return None


def validate_csv_text(
    csv_text: str,
    facts: "FactStore | Sequence[FactRecord]",
    *,
    result: ConsistencyResult | None = None,
    expected_version: str | None = None,
    require_all_facts: bool = True,
    rounding: str = DEFAULT_ROUNDING,
    scope: str = "csv",
) -> ConsistencyResult:
    """按稳定对象键校验 CSV 全部记录（不只抽样或只看首尾）。"""
    store = coerce_store(facts)
    if store is None:
        raise FactError("CSV 校验需要确认后的结构化事实")
    result = result or ConsistencyResult(scope=scope)
    result.missing_values = max(result.missing_values, store.missing_values)
    if result.schema_state == "not_run":
        result.schema_state = "passed"
    result.mark_program_check("fact_schema")
    result.mark_program_check("object_key_binding")
    result.mark_program_check("table_shape")
    for issue in store.version_conflicts():
        result.add_issue(issue)
    try:
        rows = list(csv.reader(io.StringIO(csv_text)))
    except csv.Error as error:
        result.add_issue(
            Issue(
                code="csv_parse_error",
                message=f"CSV 无法解析：{error}",
                location=scope,
            )
        )
        result.schema_state = "failed"
        result.consistency_state = "failed"
        return result
    if not rows:
        result.add_issue(
            Issue(code="empty_csv", message="CSV 没有表头或记录", location=scope)
        )
        result.schema_state = "failed"
        result.consistency_state = "failed"
        return result
    header = rows[0]
    obj_index = _csv_column_index(
        header, ("object_key", "object", "object key", "对象键", "对象")
    )
    field_index = _csv_column_index(header, ("field", "字段"))
    value_index = _csv_column_index(header, ("value", "值"))
    unit_index = _csv_column_index(header, ("unit", "单位"))
    condition_index = _csv_column_index(header, ("condition", "条件"))
    version_index = _csv_column_index(header, ("version", "版本"))
    missing_kind_index = _csv_column_index(header, ("missing_kind", "缺失类型"))
    missing_reason_index = _csv_column_index(
        header, ("missing_reason", "缺失原因")
    )
    row_id_index = _csv_column_index(header, ("row_id", "id", "row", "行号"))
    marker_index = _csv_column_index(header, ("conflict_marker", "冲突标记"))
    if obj_index is None or value_index is None:
        result.add_issue(
            Issue(
                code="csv_schema_error",
                message="CSV 必须包含 object_key 与 value 列，才能按稳定对象键绑定",
                location=scope,
            )
        )
        result.schema_state = "failed"
        result.consistency_state = "failed"
        return result
    default_field = ""
    if store.fields() and len(store.fields()) == 1:
        default_field = store.fields()[0]
    if field_index is None and not default_field:
        result.add_issue(
            Issue(
                code="csv_schema_error",
                message="CSV 缺少 field 列，且来源含多个字段，无法判断绑定字段",
                location=scope,
            )
        )
        result.schema_state = "failed"
        result.consistency_state = "failed"
        return result
    version_filter = (
        expected_version
        or (store.version if len(store.versions()) == 1 else "")
    )
    known_objects = set(store.object_keys())
    known_fields = set(store.fields())
    seen_pairs: set[tuple[str, str]] = set()
    checked_rows = 0
    for row_number, row in enumerate(rows[1:], 2):
        if not any(str(cell).strip() for cell in row):
            continue
        def cell_at(index: int | None) -> str:
            if index is None or index >= len(row):
                return ""
            return str(row[index]).strip()

        object_key = cell_at(obj_index)
        field_name = cell_at(field_index) if field_index is not None else default_field
        if field_name not in known_fields:
            result.bump("unrelated_rows")
            continue
        if object_key not in known_objects:
            result.add_issue(
                Issue(
                    code="unknown_object",
                    message=f"CSV 第 {row_number} 行的对象 {object_key or '（空）'} 不在已确认事实中",
                    location=f"csv row {row_number}",
                    actual=object_key,
                )
            )
            continue
        result.bump("table_rows")
        checked_rows += 1
        row_version = cell_at(version_index)
        matches = store.find(object_key, field_name)
        select_version = row_version or version_filter
        if row_version and store.versions() and row_version not in store.versions():
            _add_issue_if_absent(
                result,
                Issue(
                    code="version_mismatch",
                    message=(
                        f"CSV 第 {row_number} 行 {object_key}.{field_name} 版本为 "
                        f"{row_version}，来源版本是 {'、'.join(store.versions())}"
                    ),
                    object_key=object_key,
                    field=field_name,
                    location=f"csv row {row_number}",
                    expected=store.versions(),
                    actual=row_version,
                ),
            )
        filtered = [item for item in matches if item.version == select_version]
        if not filtered and matches and select_version:
            _add_issue_if_absent(
                result,
                Issue(
                    code="version_mismatch",
                    message=(
                        f"CSV 第 {row_number} 行 {object_key}.{field_name} 版本为 "
                        f"{select_version}，来源版本是 {'、'.join(store.versions())}"
                    ),
                    object_key=object_key,
                    field=field_name,
                    location=f"csv row {row_number}",
                    expected=matches[0].version,
                    actual=select_version,
                ),
            )
        if filtered:
            matches = filtered
        if not matches:
            result.add_issue(
                Issue(
                    code="unknown_object_field",
                    message=f"CSV 第 {row_number} 行的 {object_key}.{field_name} 不在已确认事实中",
                    object_key=object_key,
                    field=field_name,
                    location=f"csv row {row_number}",
                )
            )
            continue
        if len(matches) > 1:
            result.add_issue(
                Issue(
                    code="ambiguous_fact",
                    message=f"CSV 第 {row_number} 行 {object_key}.{field_name} 对应多条事实",
                    object_key=object_key,
                    field=field_name,
                    location=f"csv row {row_number}",
                )
            )
            continue
        fact = matches[0]
        pair = (object_key, field_name)
        row_id = cell_at(row_id_index)
        marker = cell_at(marker_index)
        location = f"csv row {row_number}"
        if row_id:
            location += f" (row_id={row_id})"
        if marker:
            location += f" marker={marker}"
        if pair in seen_pairs:
            result.add_issue(
                Issue(
                    code="duplicate_object_row",
                    message=(
                        f"CSV 中 {object_key}.{field_name} 重复出现（{location}）；"
                        "同一对象键只能有一行有效值"
                    ),
                    object_key=object_key,
                    field=field_name,
                    location=location,
                )
            )
        seen_pairs.add(pair)
        value_text = cell_at(value_index)
        kind_claim = cell_at(missing_kind_index)
        reason_text = cell_at(missing_reason_index)
        unit_text = cell_at(unit_index)
        condition_text = cell_at(condition_index)
        parsed = _parse_cell(value_text)
        if parsed["kind"] == "empty" or (
            kind_claim and parsed["kind"] != "null" and not _is_number_text(value_text)
        ):
            parsed = {"kind": "null", "text": value_text or "null", "claim": kind_claim, "has_explanation": bool(kind_claim or reason_text)}
        if parsed["kind"] == "null":
            parsed["claim"] = kind_claim or parsed.get("claim", "")
            if fact.value is None:
                claim = str(parsed.get("claim") or "")
                if not claim and not reason_text:
                    result.add_issue(
                        Issue(
                            code="missing_explanation_missing",
                            message=f"{object_key}.{field_name} 为 null，必须给出 missing_kind 或缺失原因",
                            object_key=object_key,
                            field=field_name,
                            location=location,
                        )
                    )
                if claim and claim in MISSING_KINDS and claim != fact.missing_kind:
                    result.add_issue(
                        Issue(
                            code="missing_kind_mismatch",
                            message=(
                                f"{object_key}.{field_name} 缺失类型为 {fact.missing_kind}，"
                                f"CSV 写成 {claim}"
                            ),
                            object_key=object_key,
                            field=field_name,
                            location=location,
                            expected=fact.missing_kind,
                            actual=claim,
                        )
                    )
                if reason_text and fact.missing_reason and not _reason_preserved(
                    reason_text, fact.missing_reason
                ):
                    result.add_review(
                        "missing_reason_review",
                        f"{object_key}.{field_name} 缺失原因未按来源保留（来源：{fact.missing_reason}）",
                        location=location,
                        object_key=object_key,
                    )
                result.bump("missing_cells")
            elif fact.is_zero:
                result.add_issue(
                    Issue(
                        code="zero_written_as_missing",
                        message=f"{object_key}.{field_name} 是真实零，不能写成空值",
                        object_key=object_key,
                        field=field_name,
                        location=location,
                    )
                )
            else:
                result.add_issue(
                    Issue(
                        code="value_mismatch",
                        message=(
                            f"{object_key}.{field_name} 来源有值 {fact.value}，"
                            "CSV 却写成空值"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        expected=fact.value,
                        actual=None,
                    )
                )
        elif parsed["kind"] == "number":
            number_text = str(parsed.get("number") or value_text)
            if fact.value is None:
                result.add_issue(
                    Issue(
                        code="value_for_missing_fact",
                        message=(
                            f"{object_key}.{field_name} 来源为 null，CSV 不得写成 "
                            f"{number_text}"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        expected=None,
                        actual=number_text,
                    )
                )
            else:
                try:
                    decimal = Decimal(number_text)
                except InvalidOperation:
                    decimal = None
                raw = (
                    Decimal(str(fact.value))
                    if fact.value is not None and _is_number(fact.value)
                    else None
                )
                rounded = (
                    round_number(fact.value, fact.display_precision, rounding)
                    if fact.value is not None and _is_number(fact.value)
                    else None
                )
                if decimal is None or decimal not in (raw, rounded):
                    hint = _other_object_hint(
                        store,
                        object_key,
                        field_name,
                        number_text,
                        rounding,
                        fact.version,
                    )
                    message = (
                        f"CSV {location} 把 {object_key}.{field_name} 写成 "
                        f"{number_text}，来源版本 {fact.version} 为 {fact.value}"
                    )
                    if hint:
                        message += f"；该数值与 {hint} 相同，疑似对象错配"
                    if marker:
                        message += f"；冲突标记 {marker}"
                    result.add_issue(
                        Issue(
                            code="value_mismatch",
                            message=message,
                            object_key=object_key,
                            field=field_name,
                            location=location,
                            expected=fact.value,
                            actual=number_text,
                        )
                    )
                else:
                    result.bump("values_checked")
        else:
            if fact.value is None:
                result.add_issue(
                    Issue(
                        code="unparsed_value",
                        message=(
                            f"{object_key}.{field_name} 来源为 null，CSV 值无法识别："
                            f"{value_text!r}"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=location,
                    )
                )
            elif not _is_number(fact.value):
                if _clean_md(str(fact.value)) != _clean_md(value_text):
                    result.add_issue(
                        Issue(
                            code="value_mismatch",
                            message=(
                                f"CSV {location} 把 {object_key}.{field_name} 写成 "
                                f"{value_text!r}，来源为 {fact.value!r}"
                            ),
                            object_key=object_key,
                            field=field_name,
                            location=location,
                            expected=fact.value,
                            actual=value_text,
                        )
                    )
            else:
                result.add_issue(
                    Issue(
                        code="unparsed_value",
                        message=f"CSV {location} 的 {object_key}.{field_name} 无法解析为数值",
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        actual=value_text,
                    )
                )
        if unit_text:
            if normalize_unit(unit_text) != normalize_unit(fact.unit):
                result.add_issue(
                    Issue(
                        code="unit_mismatch",
                        message=(
                            f"{object_key}.{field_name} 单位为 {fact.unit or '无量纲'}，"
                            f"CSV 写成 {unit_text}"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        expected=fact.unit,
                        actual=unit_text,
                    )
                )
        elif fact.unit and unit_index is None:
            result.add_issue(
                Issue(
                    code="unit_missing",
                    message=f"CSV 缺少 unit 列，无法核对 {object_key}.{field_name} 的单位 {fact.unit}",
                    object_key=object_key,
                    field=field_name,
                    location=location,
                    expected=fact.unit,
                )
            )
        if condition_text and fact.condition and condition_text != fact.condition:
            result.add_issue(
                Issue(
                    code="condition_mismatch",
                    message=(
                        f"{object_key}.{field_name} 条件为 {fact.condition}，"
                        f"CSV 写成 {condition_text}"
                    ),
                    object_key=object_key,
                    field=field_name,
                    location=location,
                    expected=fact.condition,
                    actual=condition_text,
                )
            )
    if require_all_facts:
        for fact in store.facts:
            if version_filter and fact.version != version_filter:
                continue
            if fact.field not in known_fields:
                continue
            if (fact.object_key, fact.field) not in seen_pairs:
                result.add_issue(
                    Issue(
                        code="missing_row",
                        message=(
                            f"CSV 缺少 {fact.object_key}.{fact.field} 行；缺失项必须保留并说明原因"
                        ),
                        object_key=fact.object_key,
                        field=fact.field,
                        location=scope,
                    )
                )
    result.bump("csv_rows_checked", checked_rows)
    if result.errors:
        result.consistency_state = "failed"
    elif result.checked.get("values_checked", 0) or result.checked.get("missing_cells", 0):
        result.consistency_state = "passed"
    else:
        result.consistency_state = "not_run"
    result.mark_program_check("value_matches_source")
    result.mark_program_check("unit_consistency")
    result.mark_program_check("missing_explanation")
    return result


def _is_number_text(text: str) -> bool:
    try:
        Decimal(_clean_md(text))
        return True
    except (InvalidOperation, ValueError):
        return False


def validate_json_data(
    data: Any,
    facts: "FactStore | Sequence[FactRecord]",
    *,
    result: ConsistencyResult | None = None,
    expected_version: str | None = None,
    require_all_facts: bool = True,
    rounding: str = DEFAULT_ROUNDING,
    scope: str = "json",
) -> ConsistencyResult:
    """校验交付 JSON（C5 facts 数组或 objects 列表）与已确认事实一致。"""
    store = coerce_store(facts)
    if store is None:
        raise FactError("JSON 校验需要确认后的结构化事实")
    result = result or ConsistencyResult(scope=scope)
    result.missing_values = max(result.missing_values, store.missing_values)
    if result.schema_state == "not_run":
        result.schema_state = "passed"
    result.mark_program_check("fact_schema")
    result.mark_program_check("object_key_binding")
    for issue in store.version_conflicts():
        result.add_issue(issue)
    top_version = ""
    top_source = ""
    rows: list[Any] = []
    if isinstance(data, Mapping):
        top_version = str(data.get("version") or data.get("input_version") or "")
        top_source = str(data.get("source") or "")
        if isinstance(data.get("objects"), list):
            rows = list(data["objects"])
        elif isinstance(data.get("facts"), list):
            rows = list(data["facts"])
        else:
            result.add_issue(
                Issue(
                    code="json_schema_error",
                    message="交付 JSON 需要 objects 或 facts 数组",
                    location=scope,
                )
            )
            result.schema_state = "failed"
            result.consistency_state = "failed"
            return result
    elif isinstance(data, list):
        rows = list(data)
    else:
        result.add_issue(
            Issue(
                code="json_schema_error",
                message="交付 JSON 必须是对象或数组",
                location=scope,
            )
        )
        result.schema_state = "failed"
        result.consistency_state = "failed"
        return result
    if top_version and store.version and top_version != store.version:
        result.add_issue(
            Issue(
                code="stale_version",
                message=(
                    f"交付 JSON 版本为 {top_version}，来源版本是 {store.version}"
                ),
                location=scope,
                expected=store.version,
                actual=top_version,
            )
        )
    if top_source and store.source and Path(top_source).name != Path(store.source).name:
        result.add_issue(
            Issue(
                code="source_mismatch",
                message=(
                    f"交付 JSON 来源为 {top_source}，当前确认来源是 {store.source}"
                ),
                location=scope,
                expected=store.source,
                actual=top_source,
            )
        )
    version_filter = (
        expected_version
        or top_version
        or (store.version if len(store.versions()) == 1 else "")
    )
    known_objects = set(store.object_keys())
    seen_pairs: set[tuple[str, str]] = set()
    checked = 0
    for index, row in enumerate(rows):
        location = f"json item[{index}]"
        if not isinstance(row, Mapping):
            result.add_issue(
                Issue(
                    code="json_schema_error",
                    message="交付 JSON 记录必须是对象",
                    location=location,
                )
            )
            result.schema_state = "failed"
            continue
        object_key = str(row.get("object_key") or "").strip()
        field_name = str(row.get("field") or "").strip()
        if not object_key or not field_name:
            result.add_issue(
                Issue(
                    code="json_schema_error",
                    message="交付 JSON 记录缺少 object_key 或 field",
                    location=location,
                )
            )
            result.schema_state = "failed"
            continue
        if object_key not in known_objects:
            result.add_issue(
                Issue(
                    code="unknown_object",
                    message=f"交付 JSON 对象 {object_key} 不在已确认事实中",
                    location=location,
                    actual=object_key,
                )
            )
            continue
        row_version = str(row.get("version") or "")
        if row_version and store.versions() and row_version not in store.versions():
            result.add_issue(
                Issue(
                    code="version_mismatch",
                    message=(
                        f"{location} {object_key}.{field_name} 版本为 {row_version}，"
                        f"来源版本是 {'、'.join(store.versions())}"
                    ),
                    object_key=object_key,
                    field=field_name,
                    location=location,
                    expected=store.versions(),
                    actual=row_version,
                )
            )
        matches = store.find(object_key, field_name)
        select_version = row_version or version_filter
        filtered = [fact for fact in matches if fact.version == select_version]
        if filtered:
            matches = filtered
        elif select_version and matches:
            result.add_issue(
                Issue(
                    code="version_mismatch",
                    message=(
                        f"{location} {object_key}.{field_name} 版本 {select_version} "
                        f"与来源版本 {'、'.join(store.versions())} 不符"
                    ),
                    object_key=object_key,
                    field=field_name,
                    location=location,
                    expected=matches[0].version,
                    actual=select_version,
                )
            )
        if not matches:
            result.add_issue(
                Issue(
                    code="unknown_object_field",
                    message=f"{location} 的 {object_key}.{field_name} 不在已确认事实中",
                    object_key=object_key,
                    field=field_name,
                    location=location,
                )
            )
            continue
        if len(matches) > 1:
            result.add_issue(
                Issue(
                    code="ambiguous_fact",
                    message=f"{location} 的 {object_key}.{field_name} 对应多条事实",
                    object_key=object_key,
                    field=field_name,
                    location=location,
                )
            )
            continue
        fact = matches[0]
        pair = (object_key, field_name)
        if pair in seen_pairs:
            result.add_issue(
                Issue(
                    code="duplicate_object_row",
                    message=f"{location} 重复出现 {object_key}.{field_name}",
                    object_key=object_key,
                    field=field_name,
                    location=location,
                )
            )
        seen_pairs.add(pair)
        checked += 1
        candidate_value = row.get("value")
        candidate_kind = row.get("missing_kind")
        if fact.value is None:
            if candidate_value is not None:
                result.add_issue(
                    Issue(
                        code="value_mismatch",
                        message=(
                            f"{location} {object_key}.{field_name} 来源为 null，"
                            f"交付 JSON 写成 {candidate_value!r}"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        expected=None,
                        actual=candidate_value,
                    )
                )
            else:
                if candidate_kind not in NULL_MISSING_KINDS:
                    result.add_issue(
                        Issue(
                            code="missing_kind_mismatch",
                            message=(
                                f"{location} {object_key}.{field_name} 为 null，"
                                "missing_kind 必须是 not_applicable/untested/read_error/unknown；"
                                f"收到 {candidate_kind!r}"
                            ),
                            object_key=object_key,
                            field=field_name,
                            location=location,
                            expected=fact.missing_kind,
                            actual=candidate_kind,
                        )
                    )
                elif candidate_kind != fact.missing_kind:
                    result.add_issue(
                        Issue(
                            code="missing_kind_mismatch",
                            message=(
                                f"{location} {object_key}.{field_name} 缺失类型为 "
                                f"{fact.missing_kind}，交付 JSON 写成 {candidate_kind}"
                            ),
                            object_key=object_key,
                            field=field_name,
                            location=location,
                            expected=fact.missing_kind,
                            actual=candidate_kind,
                        )
                    )
                if fact.missing_reason and str(row.get("missing_reason") or "") != fact.missing_reason:
                    result.add_review(
                        "missing_reason_review",
                        f"{object_key}.{field_name} 缺失原因未按来源保留",
                        location=location,
                    )
                result.bump("missing_cells")
        else:
            if fact.missing_kind is not None and candidate_kind != fact.missing_kind:
                result.add_issue(
                    Issue(
                        code="missing_kind_mismatch",
                        message=(
                            f"{location} {object_key}.{field_name} 的 missing_kind 应为 "
                            f"{fact.missing_kind}，交付 JSON 写成 {candidate_kind!r}"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        expected=fact.missing_kind,
                        actual=candidate_kind,
                    )
                )
            if candidate_value is None:
                result.add_issue(
                    Issue(
                        code="value_mismatch",
                        message=f"{location} {object_key}.{field_name} 来源有值 {fact.value}，交付 JSON 写成 null",
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        expected=fact.value,
                        actual=None,
                    )
                )
            elif _is_number(fact.value):
                try:
                    decimal = Decimal(str(candidate_value))
                except InvalidOperation:
                    decimal = None
                raw = Decimal(str(fact.value))
                rounded = round_number(
                    fact.value, fact.display_precision, rounding
                )
                if decimal not in (raw, rounded):
                    hint = _other_object_hint(
                        store,
                        object_key,
                        field_name,
                        str(candidate_value),
                        rounding,
                        fact.version,
                    )
                    message = (
                        f"{location} {object_key}.{field_name} 期望 {fact.value}，"
                        f"交付 JSON 写成 {candidate_value!r}"
                    )
                    if hint:
                        message += f"；该数值与 {hint} 相同，疑似对象错配"
                    result.add_issue(
                        Issue(
                            code="value_mismatch",
                            message=message,
                            object_key=object_key,
                            field=field_name,
                            location=location,
                            expected=fact.value,
                            actual=candidate_value,
                        )
                    )
                else:
                    result.bump("values_checked")
            elif str(fact.value) != str(candidate_value):
                result.add_issue(
                    Issue(
                        code="value_mismatch",
                        message=(
                            f"{location} {object_key}.{field_name} 期望 {fact.value!r}，"
                            f"交付 JSON 写成 {candidate_value!r}"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        expected=fact.value,
                        actual=candidate_value,
                    )
                )
            if fact.is_zero:
                result.bump("zero_values_checked")
        candidate_unit = row.get("unit")
        if candidate_unit is not None:
            if normalize_unit(str(candidate_unit)) != normalize_unit(fact.unit):
                result.add_issue(
                    Issue(
                        code="unit_mismatch",
                        message=(
                            f"{location} {object_key}.{field_name} 单位为 "
                            f"{fact.unit or '无量纲'}，交付 JSON 写成 {candidate_unit}"
                        ),
                        object_key=object_key,
                        field=field_name,
                        location=location,
                        expected=fact.unit,
                        actual=candidate_unit,
                    )
                )
        elif fact.unit:
            result.add_issue(
                Issue(
                    code="unit_missing",
                    message=f"{location} {object_key}.{field_name} 缺少单位 {fact.unit}",
                    object_key=object_key,
                    field=field_name,
                    location=location,
                    expected=fact.unit,
                )
            )
        candidate_condition = row.get("condition")
        if candidate_condition is not None and str(candidate_condition) != fact.condition:
            result.add_issue(
                Issue(
                    code="condition_mismatch",
                    message=(
                        f"{location} {object_key}.{field_name} 条件为 {fact.condition}，"
                        f"交付 JSON 写成 {candidate_condition}"
                    ),
                    object_key=object_key,
                    field=field_name,
                    location=location,
                    expected=fact.condition,
                    actual=candidate_condition,
                )
            )
    if require_all_facts:
        for fact in store.facts:
            if version_filter and fact.version != version_filter:
                continue
            if (fact.object_key, fact.field) not in seen_pairs:
                result.add_issue(
                    Issue(
                        code="missing_row",
                        message=f"交付 JSON 缺少 {fact.object_key}.{fact.field}",
                        object_key=fact.object_key,
                        field=fact.field,
                        location=scope,
                    )
                )
    result.bump("json_rows_checked", checked)
    if result.errors:
        result.consistency_state = "failed"
    elif result.checked.get("values_checked", 0) or result.checked.get("missing_cells", 0):
        result.consistency_state = "passed"
    else:
        result.consistency_state = "not_run"
    result.mark_program_check("value_matches_source")
    result.mark_program_check("unit_consistency")
    result.mark_program_check("missing_explanation")
    return result


@dataclass
class DeliveryCheck:
    """发布前交付检查：程序结论 + 缺失项 + C5 结果描述输入。"""

    result: ConsistencyResult
    status: str = "available"
    missing_values: int = 0
    missing_required: tuple[str, ...] = ()
    missing_optional: tuple[str, ...] = ()
    files: list[dict[str, Any]] = field(default_factory=list)
    has_result: bool = False

    @property
    def ok(self) -> bool:
        return self.result.ok

    @property
    def complete(self) -> bool:
        return (
            self.status == "available"
            and self.result.ok
            and not self.result.review_required
            and not self.missing_required
        )

    def to_result_description(
        self, result_id: str, source: str, *, status: str | None = None
    ) -> dict[str, Any]:
        value = status or self.status
        if value not in RESULT_STATUSES:
            raise FactError(f"结果状态不在契约枚举内：{value!r}")
        return {
            "result_id": str(result_id),
            "source": str(source),
            "status": value,
            "validation": self.result.validation_dict(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "complete": self.complete,
            "has_result": self.has_result,
            "missing_values": int(self.missing_values),
            "missing_required": list(self.missing_required),
            "missing_optional": list(self.missing_optional),
            "files": list(self.files),
            "result": self.result.to_dict(),
        }


def _readable_file(path: str) -> tuple[bool, str]:
    if not path:
        return False, "missing_path"
    candidate = Path(path)
    try:
        if candidate.is_dir():
            if not os.access(candidate, os.R_OK | os.X_OK):
                return False, "not_readable"
            os.listdir(candidate)
            return True, "directory"
        if not candidate.is_file():
            return False, "not_found"
        if not os.access(candidate, os.R_OK):
            return False, "not_readable"
        if candidate.stat().st_size == 0:
            return False, "empty"
        with candidate.open("rb") as handle:
            handle.read(1)
        return True, "file"
    except OSError as error:
        return False, f"unreadable:{error.errno or 'oserror'}"


def _normalize_file_entry(item: Any) -> dict[str, Any]:
    if isinstance(item, (str, Path)):
        return {"ref": "", "path": str(item), "kind": ""}
    if isinstance(item, Mapping):
        entry = dict(item)
        entry["path"] = str(entry.get("path") or "")
        entry["ref"] = str(entry.get("ref") or "")
        entry["kind"] = str(entry.get("kind") or "")
        return entry
    raise FactError("交付文件项必须是路径或对象")


def _entry_tokens(entry: Mapping[str, Any]) -> set[str]:
    tokens = {str(entry.get("ref") or ""), str(entry.get("path") or "")}
    path = str(entry.get("path") or "")
    if path:
        tokens.add(Path(path).name)
    tokens.discard("")
    return tokens


def make_result_description(
    result_id: str,
    source: str,
    *,
    status: str,
    schema: str = "not_run",
    consistency: str = "not_run",
    missing_values: int = 0,
) -> dict[str, Any]:
    """C5.2 通用结果描述；未执行必须标 not_run，未执行不等于 passed。"""
    if status not in RESULT_STATUSES:
        raise FactError(f"结果状态不在契约枚举内：{status!r}")
    if schema not in VALIDATION_STATES or consistency not in VALIDATION_STATES:
        raise FactError("validation 状态只能是 passed/failed/not_run")
    if (
        isinstance(missing_values, bool)
        or not isinstance(missing_values, int)
        or missing_values < 0
    ):
        raise FactError("missing_values 必须是非负整数")
    return {
        "result_id": str(result_id),
        "source": str(source),
        "status": status,
        "validation": {
            "schema": schema,
            "consistency": consistency,
            "missing_values": missing_values,
        },
    }


def _validate_files_into(
    result: ConsistencyResult,
    files: Sequence[Any],
    *,
    required_outputs: Sequence[str] = (),
    optional_outputs: Sequence[str] = (),
    current_task_id: str = "",
    current_attempt: int | None = None,
    allowed_root: Path | str | None = None,
    expected_version: str | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    required = [str(item) for item in required_outputs if str(item).strip()]
    optional = [str(item) for item in optional_outputs if str(item).strip()]
    files_info: list[dict[str, Any]] = []
    missing_required: list[str] = []
    missing_optional: list[str] = []
    matched_required: set[str] = set()
    matched_optional: set[str] = set()
    root = Path(allowed_root).resolve() if allowed_root else None
    result.mark_program_check("file_exists_readable")
    if current_task_id or root:
        result.mark_program_check("source_attribution")
    for raw_item in files:
        entry = _normalize_file_entry(raw_item)
        path = str(entry.get("path") or "")
        ref = str(entry.get("ref") or "")
        tokens = _entry_tokens(entry)
        is_required = any(token in tokens for token in required) or entry.get(
            "required"
        ) is True
        is_optional = (
            entry.get("optional") is True
            or entry.get("required") is False
            or any(token in tokens for token in optional)
        )
        for token in required:
            if token in tokens:
                matched_required.add(token)
        for token in optional:
            if token in tokens:
                matched_optional.add(token)
        label = ref or path or "(未命名交付物)"
        readable, why = _readable_file(path)
        info: dict[str, Any] = {
            "ref": ref,
            "path": path,
            "kind": str(entry.get("kind") or ""),
            "readable": readable,
            "required": is_required,
            "optional": is_optional,
            "reason": why,
        }
        if "attempt" in entry and entry.get("attempt") is not None:
            info["attempt"] = entry.get("attempt")
        if "task_id" in entry:
            info["task_id"] = str(entry.get("task_id") or "")
        owner = str(entry.get("task_id") or entry.get("published_by") or "")
        if current_task_id and owner and owner != current_task_id:
            result.add_issue(
                Issue(
                    code="source_attribution",
                    message=(
                        f"交付物 {label} 属于任务 {owner}，不是当前任务 "
                        f"{current_task_id}；来源归属不符"
                    ),
                    location=path,
                    expected=current_task_id,
                    actual=owner,
                )
            )
        if root is not None and path:
            try:
                resolved = Path(path).resolve()
                resolved.relative_to(root)
            except ValueError:
                result.add_issue(
                    Issue(
                        code="outside_allowed_root",
                        message=(
                            f"交付物 {path} 不在当前任务允许目录 {root} 内；"
                            "来源归属不符"
                        ),
                        location=path,
                    )
                )
        if entry.get("attempt") is not None and current_attempt is not None:
            try:
                attempt_value = int(entry.get("attempt"))
            except (TypeError, ValueError):
                attempt_value = -1
            if attempt_value != int(current_attempt):
                result.add_issue(
                    Issue(
                        code="stale_attempt",
                        message=(
                            f"交付物 {label} 来自第 {attempt_value} 次尝试，"
                            f"不能充当第 {current_attempt} 次尝试的新增交付"
                        ),
                        location=path,
                        expected=int(current_attempt),
                        actual=attempt_value,
                    )
                )
        if expected_version and entry.get("version"):
            if str(entry.get("version")) != expected_version:
                result.add_issue(
                    Issue(
                        code="stale_version",
                        message=(
                            f"交付物 {label} 版本为 {entry.get('version')}，"
                            f"期望 {expected_version}"
                        ),
                        location=path,
                        expected=expected_version,
                        actual=str(entry.get("version")),
                    )
                )
        if not readable:
            if is_optional and not is_required:
                info["status"] = "optional_missing"
                missing_optional.append(label)
                result.add_issue(
                    Issue(
                        code="optional_deliverable_missing",
                        message=(
                            f"可选交付物 {label} 未提供或不可读（{why}）；"
                            "不自动判为失败"
                        ),
                        severity="warning",
                        location=path,
                    )
                )
            elif is_required:
                info["status"] = "missing_required"
                missing_required.append(label)
                result.add_issue(
                    Issue(
                        code="missing_required_deliverable",
                        message=(
                            f"必交交付物 {label} 不可用（{why}）；"
                            "不能标为完整交付"
                        ),
                        location=path,
                        actual=why,
                    )
                )
            else:
                info["status"] = "unreadable"
                result.add_issue(
                    Issue(
                        code="deliverable_unreadable",
                        message=(
                            f"声称的交付物 {label} 不可读（{why}）；"
                            "不能标为完整交付"
                        ),
                        location=path,
                        actual=why,
                    )
                )
        else:
            info["status"] = "readable"
            result.bump("files_checked")
        files_info.append(info)
    for token in required:
        if token not in matched_required:
            missing_required.append(token)
            result.add_issue(
                Issue(
                    code="missing_required_deliverable",
                    message=f"缺少必交项 {token}；不能标为完整交付",
                    location=token,
                )
            )
    for token in optional:
        if token not in matched_optional:
            missing_optional.append(token)
            result.add_issue(
                Issue(
                    code="optional_deliverable_missing",
                    message=f"可选交付项 {token} 未提供；不自动判为失败",
                    severity="warning",
                    location=token,
                )
            )
    return files_info, missing_required, missing_optional


def _store_for_validation(
    facts: Any,
) -> tuple[FactStore | None, list[Issue]]:
    if facts is None:
        return None, []
    if isinstance(facts, FactStore):
        return facts, []
    if isinstance(facts, Mapping):
        try:
            return FactStore.from_payload(facts), []
        except FactError as error:
            return None, [
                Issue(code="schema_error", message=str(error), location="facts")
            ]
    if isinstance(facts, (str, bytes)) or not isinstance(facts, Sequence):
        return None, [
            Issue(
                code="schema_error",
                message="facts 必须是 FactStore、FactRecord 序列或事实映射",
                location="facts",
            )
        ]
    rows = list(facts)
    if all(isinstance(item, FactRecord) for item in rows):
        try:
            return FactStore(facts=tuple(rows)), []
        except FactError as error:
            return None, [
                Issue(code="schema_error", message=str(error), location="facts")
            ]
    if all(isinstance(item, Mapping) for item in rows):
        records, issues = validate_fact_mappings(rows)
        if issues:
            return None, issues
        try:
            return FactStore(facts=tuple(records)), []
        except FactError as error:
            return None, [
                Issue(code="schema_error", message=str(error), location="facts")
            ]
    return None, [
        Issue(
            code="schema_error",
            message="facts 序列里有无法识别的记录类型",
            location="facts",
        )
    ]


def validate_delivery(
    facts: Any = None,
    *,
    text: str = "",
    csv_text: str = "",
    json_data: Any = None,
    files: Sequence[Any] = (),
    required_outputs: Sequence[str] = (),
    optional_outputs: Sequence[str] = (),
    current_task_id: str = "",
    current_attempt: int | None = None,
    allowed_root: Path | str | None = None,
    expected_version: str | None = None,
    delivery_version: str | None = None,
    result_id: str = "",
    source: str = "",
    pure_text: bool = False,
    require_all_facts: bool = True,
    rounding: str | None = None,
) -> DeliveryCheck:
    """发布前程序校验：事实一致性 + 文件存在/归属 + 必交/可选缺失协议。"""
    result = ConsistencyResult(scope="delivery")
    store, schema_issues = _store_for_validation(facts)
    if schema_issues:
        for issue in schema_issues:
            result.add_issue(issue)
        result.schema_state = "failed"
        result.consistency_state = "failed"
    elif store is not None:
        result.schema_state = "passed"
        result.mark_program_check("fact_schema")
        result.missing_values = store.missing_values
        for issue in store.version_conflicts():
            result.add_issue(issue)
        if expected_version and store.version and store.version != expected_version:
            result.add_issue(
                Issue(
                    code="stale_version",
                    message=(
                        f"来源版本为 {store.version}，期望 {expected_version}"
                    ),
                    location="delivery",
                    expected=expected_version,
                    actual=store.version,
                )
            )
        if delivery_version and store.version and delivery_version != store.version:
            result.add_issue(
                Issue(
                    code="stale_version",
                    message=(
                        f"交付声明版本 {delivery_version}，来源版本是 {store.version}"
                    ),
                    location="delivery",
                    expected=store.version,
                    actual=delivery_version,
                )
            )
    if text.strip():
        if store is not None:
            sub = validate_text_bindings(
                text,
                store,
                scope="text",
                expected_version=expected_version or delivery_version,
                require_all_facts=require_all_facts,
                rounding=rounding,
            )
            result.merge(sub)
    if csv_text.strip():
        if store is None:
            result.add_issue(
                Issue(
                    code="no_confirmed_facts",
                    message="提供了 CSV 数据却没有确认后的结构化事实，无法核对绑定",
                    location="csv",
                )
            )
            result.consistency_state = "failed"
        else:
            sub = validate_csv_text(
                csv_text,
                store,
                expected_version=expected_version or delivery_version,
                require_all_facts=require_all_facts,
                rounding=rounding or DEFAULT_ROUNDING,
            )
            result.merge(sub)
    if json_data is not None:
        if store is None:
            result.add_issue(
                Issue(
                    code="no_confirmed_facts",
                    message="提供了 JSON 数据却没有确认后的结构化事实，无法核对绑定",
                    location="json",
                )
            )
            result.consistency_state = "failed"
        else:
            sub = validate_json_data(
                json_data,
                store,
                expected_version=expected_version or delivery_version,
                require_all_facts=require_all_facts,
                rounding=rounding or DEFAULT_ROUNDING,
            )
            result.merge(sub)
    files_info, missing_required, missing_optional = _validate_files_into(
        result,
        files,
        required_outputs=required_outputs,
        optional_outputs=optional_outputs,
        current_task_id=current_task_id,
        current_attempt=current_attempt,
        allowed_root=allowed_root,
        expected_version=expected_version or delivery_version,
    )
    has_result = bool(
        text.strip()
        or csv_text.strip()
        or json_data is not None
        or any(info.get("readable") for info in files_info)
    )
    if not (
        text.strip()
        or csv_text.strip()
        or json_data is not None
        or files
    ):
        result.add_issue(
            Issue(
                code="empty_delivery",
                message="没有可交付的正文、数据或文件",
                location="delivery",
            )
        )
    hard_errors = [
        issue for issue in result.errors if issue.code != "missing_required_deliverable"
    ]
    if hard_errors:
        status = "blocked"
    elif result.errors:
        status = "partial" if has_result else "blocked"
    elif result.review_required:
        status = "partial" if has_result else "blocked"
    else:
        status = "available"
    if store is not None:
        result.missing_values = store.missing_values
    return DeliveryCheck(
        result=result,
        status=status,
        missing_values=int(result.missing_values),
        missing_required=tuple(dict.fromkeys(missing_required)),
        missing_optional=tuple(dict.fromkeys(missing_optional)),
        files=files_info,
        has_result=has_result,
    )


@dataclass
class PublishOutcome:
    """发布结果：blocked 时不写目标文件，只保留失败记录。"""

    published: bool
    status: str
    target: str
    failure_record: str = ""
    failed_content: str = ""
    reason: str = ""
    check: DeliveryCheck | None = None

    @property
    def complete(self) -> bool:
        return (
            self.published
            and self.status == "available"
            and self.check is not None
            and self.check.complete
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "published": self.published,
            "status": self.status,
            "complete": self.complete,
            "target": self.target,
            "failure_record": self.failure_record,
            "failed_content": self.failed_content,
            "reason": self.reason,
            "check": self.check.to_dict() if self.check is not None else None,
        }


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(value or "")).strip("._")
    return cleaned[:48] or "unversioned"


def _write_failure_record(
    target: Path,
    content: str,
    check: DeliveryCheck,
    *,
    failure_dir: Path | str | None,
    version: str,
    attempt: int,
    result_id: str,
    source: str,
) -> tuple[str, str]:
    folder = (
        Path(failure_dir)
        if failure_dir is not None
        else target.parent / ".failures"
    )
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{_safe_name(target.name)}.{_safe_name(version)}.attempt{int(attempt)}"
    failed_content = folder / f"{stem}.failed.txt"
    failed_content.write_text(content, encoding="utf-8")
    record_path = folder / f"{stem}.failed.json"
    errors = check.result.errors
    reason = errors[0].message if errors else "；".join(
        str(item.get("detail") or item.get("kind") or "") for item in check.result.review_required[:2]
    )
    record = {
        "contract_version": CONTRACT_VERSION,
        "timestamp": _utc_now(),
        "target": str(target),
        "version": version,
        "attempt": int(attempt),
        "status": check.status,
        "complete": check.complete,
        "reason": reason,
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "content_chars": len(content),
        "result_id": result_id,
        "source": source,
        "failed_content": str(failed_content),
        "check": check.to_dict(),
    }
    record_path.write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return str(record_path), str(failed_content)


def publish_checked(
    target: Path | str,
    content: str,
    *,
    facts: Any = None,
    failure_dir: Path | str | None = None,
    version: str = "",
    attempt: int = 1,
    result_id: str = "",
    source: str = "",
    allow_partial: bool = True,
    **check_kwargs: Any,
) -> PublishOutcome:
    """校验后发布；出错时阻止受影响版本并保留失败记录，目标文件保持原样。"""
    options = dict(check_kwargs)
    options.pop("text", None)
    check = validate_delivery(
        facts,
        text=content,
        delivery_version=version or None,
        result_id=result_id,
        source=source,
        **options,
    )
    target_path = Path(target)
    blocked = check.status == "blocked" or (
        check.status == "partial" and not allow_partial
    )
    if blocked:
        failure_record, failed_content = _write_failure_record(
            target_path,
            content,
            check,
            failure_dir=failure_dir,
            version=version,
            attempt=attempt,
            result_id=result_id,
            source=source,
        )
        errors = check.result.errors
        reason = errors[0].message if errors else "待复核项未通过"
        return PublishOutcome(
            published=False,
            status=check.status,
            target=str(target_path),
            failure_record=failure_record,
            failed_content=failed_content,
            reason=reason,
            check=check,
        )
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = target_path.with_name(
        f"{target_path.name}.tmp.{os.getpid()}.{datetime.now(timezone.utc).timestamp():.6f}"
    )
    try:
        temporary.write_text(content, encoding="utf-8")
        os.replace(temporary, target_path)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass
    return PublishOutcome(
        published=True,
        status=check.status,
        target=str(target_path),
        reason="",
        check=check,
    )


def publish_from_facts(
    target: Path | str,
    facts: "FactStore | Sequence[FactRecord]",
    *,
    title: str = "结果报告",
    fields: Sequence[str] | None = None,
    order: Sequence[str] | None = None,
    condition: str | None = None,
    version: str | None = None,
    rounding: str = DEFAULT_ROUNDING,
    display_names: Mapping[str, str] | None = None,
    failure_dir: Path | str | None = None,
    attempt: int = 1,
    result_id: str = "",
    source: str = "",
    allow_partial: bool = True,
) -> PublishOutcome:
    """优先从已确认事实重渲染并发布；失配版本不落地，失败记录保留。"""
    store = coerce_store(facts)
    if store is None:
        raise FactError("从事实发布需要确认后的 FactStore")
    content = render_delivery_markdown(
        store,
        title=title,
        fields=fields,
        order=order,
        condition=condition,
        version=version,
        rounding=rounding,
        display_names=display_names,
    )
    return publish_checked(
        target,
        content,
        facts=store,
        failure_dir=failure_dir,
        version=version or store.version or "",
        attempt=attempt,
        result_id=result_id,
        source=source or store.source,
        allow_partial=allow_partial,
        rounding=rounding,
    )


__all__ = [
    "CONTRACT_VERSION",
    "DEFAULT_ROUNDING",
    "FACT_FIELDS",
    "MISSING_KINDS",
    "MISSING_KIND_LABELS",
    "MODEL_REVIEW_CHECKS",
    "NULL_MISSING_KINDS",
    "PROGRAM_CHECKS",
    "RESULT_STATUSES",
    "ROUNDING_MODES",
    "VALIDATION_STATES",
    "ConsistencyResult",
    "DeliveryCheck",
    "FactConsistencyError",
    "FactError",
    "FactRecord",
    "FactStore",
    "FactVersionError",
    "Issue",
    "PublishOutcome",
    "SourceComparison",
    "annotate_inference",
    "coerce_store",
    "compare_sources",
    "fact_snippets",
    "facts_from_result_file",
    "format_fact_value",
    "format_number",
    "make_fact_id",
    "make_result_description",
    "missing_explanation",
    "missing_impact",
    "normalize_unit",
    "pending_model_review",
    "publish_checked",
    "publish_from_facts",
    "recheck_principal_summary",
    "render_delivery_markdown",
    "render_markdown_table",
    "round_number",
    "validate_csv_text",
    "validate_delivery",
    "validate_fact_mappings",
    "validate_formal_answer",
    "validate_json_data",
    "validate_text_bindings",
]
