"""配体与结构的读取/写入（PR-01A）。

只读接口（``read_ligand_records`` / ``read_ligands`` / ``read_structure``）不改来源、
不清洗、不去重、不筛除；每条原始记录保留在结果里，坏记录也是带来源位置的记录
（status="invalid" + reason），同时投影到 ``issues``。写入保留坏记录与原始编号，
目标已有不同内容时换名，不覆盖。

本模块不导入 Tool/SessionLedger/UI/模型/审批；RDKit、gemmi 在真正用到时延迟导入，
缺失抛 DependencyError。
"""

from __future__ import annotations

import csv
import hashlib
import io as _io
import json
import math
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .types import (
    DependencyError,
    FormatError,
    LigandBatch,
    LigandIssue,
    LigandRecord,
    STATUS_ACCEPTED,
    STATUS_INVALID,
    SourceNotFound,
    SourceUnreadable,
    ValueContractError,
)

__all__ = [
    "read_ligand_records",
    "read_ligands",
    "write_ligands",
    "read_structure",
    "ligand_value",
    "LigandSource",
    "LigandValue",
    "StructureSource",
    "StructureRead",
]

FORMATS = ("csv", "tsv", "smi", "sdf", "sd")
STRUCTURE_FORMATS = ("pdb", "cif", "mmcif")
SUFFIX_FORMAT = {
    ".csv": "csv",
    ".tsv": "tsv",
    ".smi": "smi",
    ".sdf": "sdf",
    ".sd": "sdf",
}
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "smiles": ("smiles", "canonical_smiles", "smiles_std"),
    "id": ("molecule_chembl_id", "chembl_id", "id", "ligand_id"),
    "name": ("molecule_pref_name", "name", "pref_name", "title"),
    "pchembl_value": ("pchembl_value", "pic50", "activity"),
    "unit": ("unit", "activity_unit"),
    "relation": ("relation", "activity_relation"),
}
MAX_BYTES = 64 * 1024 * 1024
MAX_RECORDS = 200_000
RECORD_FIELDS = frozenset(LigandRecord.__dataclass_fields__)


@dataclass(frozen=True, slots=True)
class LigandValue:
    """值对象形式的一条原始记录；额外自由字段放 ``fields``。"""

    id: str = ""
    name: str = ""
    smiles: str = ""
    pchembl_value: float | None = None
    unit: str | None = None
    relation: str | None = None
    source_ref: str = ""
    fields: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LigandSource:
    """值对象来源：source_id + 若干 LigandValue（或同形 Mapping）。"""

    source_id: str = "values"
    records: Sequence[Any] = ()
    fields: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StructureSource:
    """结构来源：路径，或直接给的坐标文本。"""

    path: str | Path | None = None
    text: str | None = None
    format: str | None = None
    label: str = ""


@dataclass(frozen=True, slots=True)
class StructureRead:
    """只读结构结果：records 是原子（带模型/链/残基/坐标），不选链、不删杂原子。"""

    status: str
    records: tuple[Any, ...]
    provenance: Mapping[str, Any]
    issues: tuple[Any, ...] = ()
    counts: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "records": [atom.as_dict() if hasattr(atom, "as_dict") else dict(atom)
                        for atom in self.records],
            "issues": list(self.issues),
            "counts": dict(self.counts),
            "provenance": dict(self.provenance),
        }


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _as_number(value: Any) -> tuple[float | None, str]:
    """返回 (数值, 失败原因)；空串/None 是缺失，不是失败。"""
    if value is None:
        return None, ""
    if isinstance(value, bool):
        return None, "non_finite_number"
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None, ""
        try:
            number = float(text)
        except ValueError:
            return None, "non_finite_number"
    else:
        return None, "non_finite_number"
    if not math.isfinite(number):
        return None, "non_finite_number"
    return number, ""


def _clean_str(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _missing_fields(id_: str, name: str, smiles: str, raw_value: Any) -> tuple[str, ...]:
    missing: list[str] = []
    if not id_:
        missing.append("id")
    if not name:
        missing.append("name")
    if not smiles:
        missing.append("smiles")
    if _is_blank(raw_value):
        missing.append("pchembl_value")
    return tuple(missing)


def _canonical(value: Any) -> str:
    def default(obj: Any) -> Any:
        if isinstance(obj, Path):
            return str(obj)
        if hasattr(obj, "as_dict"):
            return obj.as_dict()
        if hasattr(obj, "__dataclass_fields__"):
            return {f: getattr(obj, f) for f in obj.__dataclass_fields__}
        return str(obj)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=default)


# ---------------------------------------------------------------------------
# 记录构造
# ---------------------------------------------------------------------------
def _make_record(
    *,
    source_id: str,
    index: int,
    id_: str,
    name: str,
    smiles: str,
    pchembl_value: float | None,
    unit: str | None,
    relation: str | None,
    source_ref: str,
    raw_value: Any = None,
    status: str = STATUS_ACCEPTED,
    reason: str = "",
    detail: str = "",
) -> tuple[LigandRecord, LigandIssue | None]:
    """一条原始记录；accepted 与 invalid 都落在 records，invalid 另投影 issue。"""
    if status == STATUS_ACCEPTED:
        if not smiles.strip():
            status, reason, detail = STATUS_INVALID, "empty_smiles", "SMILES 为空"
        elif reason == "non_finite_number":
            status = STATUS_INVALID
    record_id = "" if status == STATUS_INVALID else source_id
    record = LigandRecord(
        source_id=source_id,
        record_id=record_id,
        source_index=index,
        source_ref=source_ref,
        id=id_,
        name=name,
        smiles=smiles,
        pchembl_value=pchembl_value,
        unit=unit,
        relation=relation,
        status=status,
        reason=reason,
        output_refs=(),
        fields_missing=_missing_fields(id_, name, smiles, raw_value),
        flags=(),
    )
    if status != STATUS_INVALID:
        return record, None
    issue = LigandIssue(
        source_id=source_id,
        record_id="",
        source_index=index,
        source_ref=source_ref,
        id=id_,
        raw=smiles,
        reason=reason,
        detail=detail or reason,
        output_refs=(),
    )
    return record, issue


def ligand_value(value: Any, *, index: int = 1, source_id: str = "values") -> LigandValue:
    """把 Mapping 规范成 LigandValue；不认识的键保留到 fields，不报错。"""
    if isinstance(value, LigandValue):
        return value
    if not isinstance(value, Mapping):
        raise ValueContractError(
            f"值对象必须是 Mapping 或 LigandValue，收到 {type(value).__name__}"
        )
    fields = dict(value.get("fields") or {})
    allowed = {"id", "name", "smiles", "pchembl_value", "unit", "relation",
               "source_ref", "fields"}
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ValueContractError(f"值对象里有不认识的字段：{unknown}")
    return LigandValue(
        id=_clean_str(value.get("id")),
        name=_clean_str(value.get("name")),
        smiles=_clean_str(value.get("smiles")),
        pchembl_value=value.get("pchembl_value"),
        unit=value.get("unit"),
        relation=value.get("relation"),
        source_ref=_clean_str(value.get("source_ref")) or f"值对象 #{index}",
        fields=fields,
    )


def _record_from_value(
    value: LigandValue, *, source_id: str, index: int
) -> tuple[LigandRecord, LigandIssue | None]:
    raw_value = value.pchembl_value
    number, bad = _as_number(raw_value)
    return _make_record(
        source_id=source_id,
        index=index,
        id_=value.id,
        name=value.name,
        smiles=value.smiles,
        pchembl_value=number,
        unit=None if _is_blank(value.unit) else str(value.unit).strip(),
        relation=None if _is_blank(value.relation) else str(value.relation).strip(),
        source_ref=value.source_ref or f"值对象 #{index}",
        raw_value=raw_value,
        reason=bad,
        detail=bad,
    )


# ---------------------------------------------------------------------------
# 文本 / 文件
# ---------------------------------------------------------------------------
def _decode(data: bytes, label: str) -> str:
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise SourceUnreadable(f"{label} 不是 UTF-8 或 GBK 编码的文本")


def _read_payload(path: Path) -> tuple[bytes, Path]:
    path = Path(path)
    if not path.exists():
        raise SourceNotFound(f"来源不存在：{path}")
    if not path.is_file():
        raise SourceNotFound(f"来源不是普通文件：{path}")
    try:
        payload = path.read_bytes()
    except PermissionError as error:
        raise SourceUnreadable(f"没有权限读取 {path}：{error}") from error
    except OSError as error:
        raise SourceUnreadable(f"读取 {path} 失败：{type(error).__name__}：{error}") from error
    return payload, path


def _check_payload(payload: bytes, path: Path) -> None:
    if not payload:
        raise SourceUnreadable(f"文件是空的：{path}")
    if len(payload) > MAX_BYTES:
        raise SourceUnreadable(f"文件超过 {MAX_BYTES // 1024 // 1024} MB 上限：{path}")
    if b"\x00" in payload:
        raise SourceUnreadable(f"文件含 NUL 字节，不是文本：{path}")


def _format_of(path: Path | None, fmt: str | None) -> str:
    if fmt:
        name = str(fmt).lower().lstrip(".")
        if name == "txt":
            name = "tsv"
        if name not in FORMATS:
            raise FormatError(f"不支持的配体格式 {fmt!r}；支持 {', '.join(FORMATS)}")
        return "sdf" if name == "sd" else name
    if path is None:
        raise ValueContractError("缺少 format：文本输入必须声明 csv/tsv/smi/sdf")
    suffix = path.suffix.lower()
    actual = SUFFIX_FORMAT.get(suffix)
    if actual is None:
        raise FormatError(
            f"不支持的配体文件格式：{suffix or '（没有扩展名）'}；支持 .csv/.tsv/.smi/.sdf"
        )
    return actual


def _pick(lookup: Mapping[str, str], candidates: Sequence[str]) -> str | None:
    for candidate in candidates:
        key = lookup.get(candidate.strip().lower())
        if key is not None:
            return key
    return None


def _parse_csv(
    text: str, *, fmt: str, smiles_column: str, source_id: str
) -> list[tuple[int, int, dict[str, str]]]:
    delimiter = "\t" if fmt == "tsv" else ","
    first = text.splitlines()[0] if text.splitlines() else ""
    if fmt == "csv" and "\t" in first and "," not in first:
        delimiter = "\t"
    reader = csv.DictReader(_io.StringIO(text), delimiter=delimiter)
    fieldnames = [name for name in (reader.fieldnames or []) if name and name.strip()]
    if not fieldnames:
        raise FormatError(f"{source_id} 没有表头")
    lookup = {name.strip().lower(): name for name in fieldnames}
    if smiles_column:
        smiles_key = lookup.get(smiles_column.strip().lower())
        if smiles_key is None:
            raise FormatError(
                f"{source_id} 里没有指定的 SMILES 列 {smiles_column!r}；实际表头：{', '.join(fieldnames)}"
            )
    else:
        smiles_key = _pick(lookup, COLUMN_ALIASES["smiles"])
        if smiles_key is None:
            raise FormatError(
                f"{source_id} 找不到 SMILES 列；实际表头：{', '.join(fieldnames)}"
            )
    keys = {name: _pick(lookup, COLUMN_ALIASES[name])
            for name in ("id", "name", "pchembl_value", "unit", "relation")}
    rows: list[tuple[int, int, dict[str, str]]] = []
    for index, row in enumerate(reader, start=1):
        if index > MAX_RECORDS:
            raise SourceUnreadable(f"{source_id} 超过 {MAX_RECORDS} 条记录；先拆分文件")
        data = {"smiles": str(row.get(smiles_key) or "")}
        for name, key in keys.items():
            data[name] = str(row.get(key) or "") if key else ""
        rows.append((index, index + 1, data))
    return rows


def _parse_smi(text: str, *, source_id: str) -> list[tuple[int, int, dict[str, str]]]:
    rows: list[tuple[int, int, dict[str, str]]] = []
    index = 0
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        index += 1
        if index > MAX_RECORDS:
            raise SourceUnreadable(f"{source_id} 超过 {MAX_RECORDS} 条记录；先拆分文件")
        parts = stripped.split(maxsplit=1)
        name = parts[1].strip() if len(parts) > 1 else ""
        rows.append((index, line_no, {
            "smiles": parts[0], "id": name or f"LIG-{index:04d}", "name": name,
            "pchembl_value": "", "unit": "", "relation": "",
        }))
    return rows


def _parse_sdf(path: Path, source_id: str) -> list[dict[str, Any]]:
    try:
        from rdkit import Chem
    except Exception as error:  # noqa: BLE001
        raise DependencyError(f"解析 SDF 需要 RDKit：{type(error).__name__}：{error}") from error

    payload = path.read_bytes()
    _check_payload(payload, path)
    text = _decode(payload, str(path))
    blocks = [part for part in text.split("$$$$") if part.strip()]
    out: list[dict[str, Any]] = []
    for index, block in enumerate(blocks, start=1):
        if index > MAX_RECORDS:
            raise SourceUnreadable(f"{source_id} 超过 {MAX_RECORDS} 条记录；先拆分文件")
        body = block.lstrip("\r\n")
        lines = body.splitlines()
        name = lines[0].strip() if lines else ""
        mol = None
        problem = ""
        try:
            mol = Chem.MolFromMolBlock(body, sanitize=True, removeHs=False)
        except Exception as error:  # noqa: BLE001
            problem = f"SDF 记录解析失败：{type(error).__name__}"
        if mol is None:
            problem = problem or "SDF 记录解析失败（坐标或结构不完整）"
        elif mol.GetNumAtoms() == 0:
            problem = problem or "SDF 记录解析失败（坐标或结构不完整）"
            mol = None
        smiles = ""
        props: dict[str, Any] = {}
        if mol is not None:
            try:
                smiles = Chem.MolToSmiles(mol, isomericSmiles=True)
                props = dict(mol.GetPropsAsDict(includePrivate=False, includeComputed=False))
            except Exception:  # noqa: BLE001
                problem = problem or "SDF 记录转不成 SMILES"
        identifier = ""
        for key in ("molecule_chembl_id", "chembl_id", "id"):
            if props.get(key):
                identifier = str(props[key]).strip()
                break
        identifier = identifier or name or f"LIG-{index:04d}"
        out.append({
            "index": index, "id": identifier, "name": name or identifier,
            "smiles": smiles, "pchembl_value": props.get("pchembl_value", ""),
            "unit": props.get("unit", ""), "relation": props.get("relation", ""),
            "problem": problem,
        })
    return out


# ---------------------------------------------------------------------------
# 公开读取
# ---------------------------------------------------------------------------
def _batch_of_pairs(
    pairs: Sequence[tuple[LigandRecord, LigandIssue | None]],
    provenance: Mapping[str, Any],
    *,
    limit: int | None = None,
) -> LigandBatch:
    all_records = [record for record, _ in pairs]
    issues = [issue for _, issue in pairs if issue is not None]
    returned = all_records if limit is None else all_records[:limit]
    accepted = sum(1 for r in all_records if r.ok)
    counts: dict[str, Any] = {
        "raw": len(all_records),
        "accepted": accepted,
        "invalid": len(all_records) - accepted,
        "excluded": 0,
        "duplicate": 0,
        "flagged": 0,
        "derived": accepted,
        "issues": len(issues),
    }
    if limit is not None:
        counts.update({"limit": limit, "returned": len(returned),
                       "truncated": len(all_records) - len(returned)})
    meta = dict(provenance)
    meta["parameters"] = {**dict(meta.get("parameters") or {}), "limit": limit}
    return LigandBatch(
        records=tuple(returned), issues=tuple(issues), counts=counts, files=(), provenance=meta
    )


def read_ligand_records(
    source: Path | str | LigandSource | Sequence[Any] | Mapping[str, Any] | LigandValue,
    *,
    smiles_column: str = "",
    format: str | None = None,
    limit: int | None = None,
) -> LigandBatch:
    """只读全部原始记录：不清洗、不去重、不筛除、不截断（除非显式给 ``limit``）。"""
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueContractError(f"limit 必须是正整数，收到 {limit!r}")
    provenance: dict[str, Any] = {"parameters": {"smiles_column": smiles_column, "format": format}}
    pairs: list[tuple[LigandRecord, LigandIssue | None]] = []

    if isinstance(source, (LigandSource, LigandValue)):
        if isinstance(source, LigandValue):
            values = (source,)
            sid = "values"
        else:
            values = tuple(source.records)
            sid = source.source_id or "values"
        for index, value in enumerate(values, start=1):
            normalized = ligand_value(value, index=index, source_id=sid)
            pairs.append(_record_from_value(normalized, source_id=f"{sid}#{index}", index=index))
        provenance.update({
            "source_type": "value_object", "source_id": sid, "format": "values",
            "raw_sha256": hashlib.sha256(
                _canonical([ligand_value(v, index=i, source_id=sid)
                            for i, v in enumerate(values, start=1)]).encode("utf-8")
            ).hexdigest(),
        })
        return _batch_of_pairs(pairs, provenance, limit=limit)

    if isinstance(source, Mapping):
        return read_ligand_records(LigandSource(records=(source,)), limit=limit)

    if isinstance(source, Sequence) and not isinstance(source, (str, bytes, bytearray)):
        return read_ligand_records(LigandSource(records=tuple(source)), limit=limit)

    if isinstance(source, Path):
        path = source.expanduser()
    elif isinstance(source, (str, bytes, bytearray)):
        if isinstance(source, bytes):
            raise ValueContractError("source 必须是文件路径或值对象，不接受字节串")
        candidate = Path(source).expanduser()
        if not candidate.exists():
            if source.endswith((".csv", ".tsv", ".smi", ".sdf", ".sd")) or "/" in source or "\\" in source:
                raise SourceNotFound(f"来源不存在：{source}")
            raise ValueContractError(f"source 必须是文件路径或值对象，收到 {source!r}")
        path = candidate
    else:
        raise ValueContractError(
            f"source 必须是文件路径或 LigandSource，收到 {type(source).__name__}"
        )

    payload, path = _read_payload(path)
    actual = _format_of(path, format)
    sid = path.name
    provenance.update({
        "source_type": "file", "source_path": str(path), "source_id": sid,
        "raw_sha256": hashlib.sha256(payload).hexdigest(), "format": actual,
    })
    if actual == "sdf":
        for row in _parse_sdf(path, sid):
            index = row["index"]
            raw_value = row.get("pchembl_value", "")
            number, bad = _as_number(raw_value)
            problem = row.get("problem") or ""
            if problem and not bad:
                bad = "sdf_parse_failed"
            pairs.append(_make_record(
                source_id=f"{sid}#{index}", index=index, source_ref=f"第 {index} 条记录",
                id_=_clean_str(row.get("id")), name=_clean_str(row.get("name")),
                smiles=_clean_str(row.get("smiles")), pchembl_value=number,
                unit=_clean_str(row.get("unit")) or None,
                relation=_clean_str(row.get("relation")) or None,
                raw_value=raw_value,
                status=STATUS_INVALID if problem else STATUS_ACCEPTED,
                reason="sdf_parse_failed" if problem else bad, detail=problem or bad,
            ))
        return _batch_of_pairs(pairs, provenance, limit=limit)

    _check_payload(payload, path)
    text = _decode(payload, str(path))
    rows = _parse_smi(text, source_id=sid) if actual == "smi" else _parse_csv(
        text, fmt=actual, smiles_column=smiles_column, source_id=sid
    )
    for index, line_no, data in rows:
        raw_value = data.get("pchembl_value", "")
        number, bad = _as_number(raw_value)
        pairs.append(_make_record(
            source_id=f"{sid}#{index}", index=index, source_ref=f"第 {line_no} 行",
            id_=data.get("id", "").strip() or f"LIG-{index:04d}",
            name=data.get("name", "").strip(), smiles=data.get("smiles", "").strip(),
            pchembl_value=number,
            unit=data.get("unit", "").strip() or None,
            relation=data.get("relation", "").strip() or None,
            raw_value=raw_value, reason=bad, detail=bad,
        ))
    return _batch_of_pairs(pairs, provenance, limit=limit)


def read_ligands(
    source: Path | str | LigandSource | Sequence[Any] | Mapping[str, Any] | LigandValue,
    *,
    smiles_column: str = "",
    format: str | None = None,
    limit: int | None = None,
) -> LigandBatch:
    """read_ligand_records 的稳定别名（语义相同：只读不删）。"""
    return read_ligand_records(
        source, smiles_column=smiles_column, format=format, limit=limit
    )


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
def _row_of(record: LigandRecord) -> dict[str, Any]:
    return {
        "source_id": record.source_id,
        "record_id": record.record_id,
        "source_index": record.source_index,
        "source_ref": record.source_ref,
        "id": record.id,
        "name": record.name,
        "smiles": record.smiles,
        "pchembl_value": "" if record.pchembl_value is None else record.pchembl_value,
        "unit": record.unit or "",
        "relation": record.relation or "",
        "status": record.status,
        "reason": record.reason,
        "flags": ";".join(record.flags),
    }


def _serialize(records: Sequence[LigandRecord], fmt: str) -> str:
    if fmt == "smi":
        lines = [f"{record.smiles or '*'} {record.id or record.name or record.source_id}"
                 for record in records]
        return "\n".join(lines) + ("\n" if lines else "")
    if fmt == "json":
        return json.dumps([_row_of(r) for r in records], ensure_ascii=False, indent=2)
    delimiter = "\t" if fmt == "tsv" else ","
    fieldnames = list(_row_of(LigandRecord(
        source_id="", record_id="", source_index=0, source_ref="", id="", name="", smiles=""
    )).keys())
    buffer = _io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, delimiter=delimiter, lineterminator="\n")
    writer.writeheader()
    for record in records:
        writer.writerow(_row_of(record))
    return buffer.getvalue()


def _free_name(target: Path) -> Path:
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    for n in range(2, 100_000):
        candidate = target.with_name(f"{stem}-{n}{suffix}")
        if not candidate.exists():
            return candidate
    raise SourceUnreadable(f"无法为 {target} 找到不冲突的文件名")


def write_ligands(
    records: LigandBatch | Sequence[LigandRecord],
    path: Path | str,
    *,
    format: str | None = None,
) -> LigandBatch:
    """写出一批记录（含 invalid 与重复编号）；目标已有不同内容时换名，不覆盖。"""
    if isinstance(records, LigandBatch):
        items = list(records.records)
        source_issues = tuple(records.issues)
    elif isinstance(records, Sequence) and not isinstance(records, (str, bytes)):
        items = list(records)
        source_issues = ()
    else:
        raise ValueContractError(
            f"records 必须是 LigandBatch 或记录序列，收到 {type(records).__name__}"
        )
    for item in items:
        if not isinstance(item, LigandRecord):
            raise ValueContractError(f"records 里只能有 LigandRecord，收到 {type(item).__name__}")
    target = Path(path).expanduser()
    if target.exists() and not target.is_file():
        raise ValueContractError(f"目标不是普通文件：{target}")
    fmt = (format or SUFFIX_FORMAT.get(target.suffix.lower(), "csv")).lower()
    if fmt not in ("csv", "tsv", "smi", "json"):
        raise FormatError(f"写出的格式只支持 csv/tsv/smi/json，收到 {fmt!r}")
    text = _serialize(items, fmt)
    target.parent.mkdir(parents=True, exist_ok=True)
    chosen = _free_name(target)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".pr01a-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp_name, chosen)
    except OSError as error:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise SourceUnreadable(f"写出 {chosen} 失败：{type(error).__name__}：{error}") from error
    payload = chosen.read_bytes()
    accepted = sum(1 for r in items if r.ok)
    counts: dict[str, Any] = {
        "raw": len(items), "accepted": accepted, "invalid": len(items) - accepted,
        "excluded": 0, "duplicate": 0, "flagged": 0, "derived": accepted,
        "written": len(items),
    }
    return LigandBatch(
        records=tuple(items),
        issues=source_issues,
        counts=counts,
        files=({
            "path": str(chosen), "kind": "ligands", "format": fmt,
            "records": len(items), "sha256": hashlib.sha256(payload).hexdigest(),
        },),
        provenance={
            "target": str(target), "written_to": str(chosen),
            "renamed": chosen != target, "format": fmt,
        },
    )


# ---------------------------------------------------------------------------
# 结构读取
# ---------------------------------------------------------------------------
def _structure_format(path: Path | None, fmt: str | None) -> str:
    if fmt:
        name = str(fmt).lower().lstrip(".")
        if name not in STRUCTURE_FORMATS:
            raise FormatError(f"不支持的结构格式 {fmt!r}；支持 {', '.join(STRUCTURE_FORMATS)}")
        return "cif" if name == "mmcif" else name
    if path is None:
        raise ValueContractError("缺少 format：坐标文本必须声明 pdb 或 cif")
    suffix = path.suffix.lower()
    if suffix == ".pdb":
        return "pdb"
    if suffix in (".cif", ".mmcif"):
        return "cif"
    raise FormatError(f"不支持的结构文件后缀：{suffix or '（没有扩展名）'}")


def read_structure(
    source: Path | str | StructureSource,
    *,
    format: str | None = None,
) -> StructureRead:
    """只读结构：保留全部原子、链、模型、残基、杂原子与坐标；原件不动。"""
    from vsagent.science import structure as science_structure

    text: str | None = None
    path: Path | None = None
    if isinstance(source, StructureSource):
        if source.path is not None:
            path = Path(source.path).expanduser()
        text = source.text
        format = format or source.format
    elif isinstance(source, Path):
        path = source.expanduser()
    elif isinstance(source, str):
        candidate = Path(source)
        looks_like_path = "\n" not in source and (
            "." in source or "/" in source or "\\" in source
        ) and not source.lstrip().startswith(("ATOM", "HETATM", "MODEL", "data_"))
        if looks_like_path and (candidate.exists() or format is None):
            path = candidate.expanduser()
        else:
            text = source
    else:
        raise ValueContractError(
            f"source 必须是路径、坐标文本或 StructureSource，收到 {type(source).__name__}"
        )
    provenance: dict[str, Any] = {"source_type": "file" if path is not None else "text"}
    if path is not None:
        payload, path = _read_payload(path)
        _check_payload(payload, path)
        provenance.update({"source_path": str(path), "source_id": path.name,
                           "raw_sha256": hashlib.sha256(payload).hexdigest()})
        actual = _structure_format(path, format)
        reader = path
    else:
        if text is None:
            raise ValueContractError("StructureSource 必须给 path 或 text")
        payload = text.encode("utf-8")
        actual = _structure_format(None, format)
        provenance.update({"source_id": "text",
                           "raw_sha256": hashlib.sha256(payload).hexdigest()})
        reader = text
    provenance["format"] = actual

    try:
        document = science_structure.read_structure(reader, format=actual)
    except science_structure.MissingCoordinateError as error:
        raise FormatError(f"结构缺少坐标：{error}") from error
    except science_structure.StructureError as error:
        raise FormatError(f"结构读不出来：{error}") from error
    except Exception as error:  # noqa: BLE001
        raise DependencyError(
            f"读取结构需要 gemmi：{type(error).__name__}：{error}"
        ) from error

    atoms = tuple(document.atoms)
    if not atoms:
        raise FormatError("结构读不出来：没有任何原子记录")
    provenance.update({
        "atoms": len(atoms),
        "models": document.models,
        "model_numbers": list(document.model_numbers),
        "chains": sorted({a.chain for a in atoms}),
        "hetero_atoms": sum(1 for a in atoms if a.hetero),
        "missing_coords": sum(1 for a in atoms if a.coord is None),
        "source_format": document.format,
    })
    counts = {
        "atoms": len(atoms), "residues": len(document.residues),
        "models": document.models, "hetero_atoms": provenance["hetero_atoms"],
    }
    return StructureRead(
        status=STATUS_ACCEPTED, records=atoms, provenance=provenance, issues=(), counts=counts
    )
