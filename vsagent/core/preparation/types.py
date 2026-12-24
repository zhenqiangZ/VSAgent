"""分子数据接口的记录类型、字段字典与异常分类（PR-01A 冻结）。

本模块只描述「数据长什么样」，不读文件、不算化学。三层口径刻意分开：

1. **原始记录**（LigandRecord）：从文件/值对象里读出来的每一条，一条不丢；
   坏记录也在这里，状态是 invalid，原因是 reason。
2. **标记**（LigandRecord.flags）：结构警示、性质窗口、去重键命中，只标不删。
3. **筛除**（LigandPolicy.exclude）：是否排除、按哪条规则排除，由调用方显式给。

只读任务（read_ligand_records）永远返回全部原始记录：不清洗、不去重、不筛除。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping

__all__ = [
    "PreparationError",
    "SourceNotFound",
    "SourceUnreadable",
    "FormatError",
    "DependencyError",
    "ValueContractError",
    "InvalidRecord",
    "RECORD_FIELDS",
    "BATCH_FIELDS",
    "COUNT_KEYS",
    "STATUS_ACCEPTED",
    "STATUS_INVALID",
    "REASON_EMPTY_SMILES",
    "REASON_INVALID_SMILES",
    "REASON_SDF_PARSE_FAILED",
    "REASON_NON_FINITE_NUMBER",
    "UNKNOWN",
    "LigandRecord",
    "LigandIssue",
    "LigandBatch",
    "LigandPolicy",
    "frozen_counts",
]


class PreparationError(ValueError):
    """制备层所有可预期失败的根；reason 是稳定的原因码。"""

    reason = "preparation_error"

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason or self.reason


class SourceNotFound(PreparationError):
    """来源不存在或不是普通文件。"""

    reason = "source_not_found"


class SourceUnreadable(PreparationError):
    """来源存在但读不出来（编码、NUL、超限、空文件、权限）。"""

    reason = "source_unreadable"


class FormatError(PreparationError):
    """格式或结构不满足声明：后缀、表头、坐标文本。"""

    reason = "format_error"


class DependencyError(PreparationError):
    """可选依赖缺失或装坏。只在真正用到该功能时抛出。"""

    reason = "dependency_missing"

    def __init__(
        self, message: str, *, reason: str | None = None, missing: str | None = None
    ) -> None:
        super().__init__(message, reason=reason)
        self.missing = str(missing or "")


class ValueContractError(PreparationError):
    """值对象或参数不满足契约（类型不对、必填缺失、取值越界）。"""

    reason = "value_contract_error"


class InvalidRecord(PreparationError):
    """单条记录坏掉。记录级失败走 issues，不抛给调用方。"""

    reason = "invalid_record"


RECORD_FIELDS: tuple[str, ...] = (
    "source_id",
    "record_id",
    "source_index",
    "source_ref",
    "id",
    "name",
    "smiles",
    "pchembl_value",
    "unit",
    "relation",
    "status",
    "reason",
    "output_refs",
    "fields_missing",
    "flags",
)

BATCH_FIELDS: tuple[str, ...] = (
    "records",
    "issues",
    "counts",
    "files",
    "provenance",
)

COUNT_KEYS: tuple[str, ...] = (
    "raw",
    "accepted",
    "invalid",
    "excluded",
    "duplicate",
    "flagged",
    "derived",
)

STATUS_ACCEPTED = "accepted"
STATUS_INVALID = "invalid"

REASON_EMPTY_SMILES = "empty_smiles"
REASON_INVALID_SMILES = "invalid_smiles"
REASON_SDF_PARSE_FAILED = "sdf_parse_failed"
REASON_NON_FINITE_NUMBER = "non_finite_number"

UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class LigandRecord:
    """一条配体原始记录（或它的派生状态）。带来源位置，带去向。

    不变式：status == accepted 时 record_id 非空、reason 为空；
    status == invalid 时 record_id 为空、reason 非空。
    source_id 永远非空且在一次读取内唯一（来源名 + 源内序号）。
    """

    source_id: str
    record_id: str
    source_index: int
    source_ref: str
    id: str
    name: str
    smiles: str
    pchembl_value: float | None = None
    unit: str | None = None
    relation: str | None = None
    status: str = STATUS_ACCEPTED
    reason: str = ""
    output_refs: tuple[str, ...] = ()
    fields_missing: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == STATUS_ACCEPTED

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "record_id": self.record_id,
            "source_index": self.source_index,
            "source_ref": self.source_ref,
            "id": self.id,
            "name": self.name,
            "smiles": self.smiles,
            "pchembl_value": self.pchembl_value,
            "unit": self.unit,
            "relation": self.relation,
            "status": self.status,
            "reason": self.reason,
            "output_refs": list(self.output_refs),
            "fields_missing": list(self.fields_missing),
            "flags": list(self.flags),
        }

    def with_status(self, *, status: str, reason: str = "") -> "LigandRecord":
        """派生一份新记录（不改原记录）。"""
        if status == STATUS_ACCEPTED:
            return replace(self, status=status, reason="", record_id=self.source_id)
        return replace(self, status=status, reason=reason, record_id="")


@dataclass(frozen=True, slots=True)
class LigandIssue:
    """读不出来的一条原始记录。与 LigandRecord 的 invalid 一一对应。"""

    source_id: str
    record_id: str
    source_index: int
    source_ref: str
    id: str
    raw: str
    reason: str
    detail: str
    output_refs: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "record_id": self.record_id,
            "source_index": self.source_index,
            "source_ref": self.source_ref,
            "id": self.id,
            "raw": self.raw,
            "reason": self.reason,
            "detail": self.detail,
            "output_refs": list(self.output_refs),
        }


@dataclass(frozen=True, slots=True)
class LigandBatch:
    """一次读取/标记/筛除的完整结果。

    records 是全部原始记录（含 invalid）；issues 是其中失败的投影；
    counts 分开数原始与派生；files 是产物清单；provenance 记录来源、摘要与参数。
    """

    records: tuple[LigandRecord, ...] = ()
    issues: tuple[LigandIssue, ...] = ()
    counts: Mapping[str, Any] = field(default_factory=dict)
    files: tuple[Mapping[str, Any], ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)

    @property
    def accepted(self) -> tuple[LigandRecord, ...]:
        return tuple(record for record in self.records if record.ok)

    @property
    def invalid(self) -> tuple[LigandRecord, ...]:
        return tuple(record for record in self.records if not record.ok)

    def as_dict(self) -> dict[str, Any]:
        return {
            "records": [record.as_dict() for record in self.records],
            "issues": [issue.as_dict() for issue in self.issues],
            "counts": dict(self.counts),
            "files": [dict(item) for item in self.files],
            "provenance": dict(self.provenance),
        }


@dataclass(frozen=True, slots=True)
class LigandPolicy:
    """把「标什么」「删不删」「什么算等价」拆成三个独立参数。

    rules：要跑哪些规则（pains / brenk / windows / dedupe）。
    exclude：哪些命中真的排除；默认 ()，一条不删。
    equivalence：等价定义（canonical / inchikey / scaffold / none）。
    windows：性质窗口，闭区间；键是性质名，值是 (low, high)。
    """

    rules: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    equivalence: str = "none"
    windows: Mapping[str, tuple[float | None, float | None]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rules": list(self.rules),
            "exclude": list(self.exclude),
            "equivalence": self.equivalence,
            "windows": {name: list(bounds) for name, bounds in self.windows.items()},
        }


def frozen_counts(values: Mapping[str, Any]) -> dict[str, Any]:
    """把 counts 补齐到冻结的键集，缺的记 unknown（不是 0）。"""
    out: dict[str, Any] = {key: values.get(key, UNKNOWN) for key in COUNT_KEYS}
    out["not_observed"] = tuple(key for key in COUNT_KEYS if out.get(key) == UNKNOWN)
    return out
