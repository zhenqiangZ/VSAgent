"""参考活性数据集整理与选择（PR-01A）。

与配体读取分开：读取保留全部原始记录；参考集只做「同一分子取最强那条」的
选择，但**保留每条原始记录的去向**——被合并掉的弱记录不是消失，而是记在
``merged`` 里并带来源位置。

公开接口::

    activities_of(source) -> tuple[LigandRecord, ...]
        读活性来源（CSV 或目录），不清洗、不去重。
    choose_reference(records, *, floor=6.0, keep_max=500, pains=False)
        -> ReferenceSelection(records, merged, dropped, flagged, counts)
        按活性下限筛、同分子取最强、按活性排序截断；PAINS 只标不删。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .io import read_ligand_records
from .types import LigandRecord, ValueContractError

__all__ = ["ReferenceSelection", "activities_of", "choose_reference", "MIN_REFERENCE_SIZE"]

MIN_REFERENCE_SIZE = 10
DEFAULT_FLOOR = 6.0
DEFAULT_KEEP_MAX = 500


@dataclass(frozen=True, slots=True)
class ReferenceSelection:
    """参考集选择的结果。每条原始记录都有去向：kept / merged / dropped。"""

    records: tuple[LigandRecord, ...] = ()
    merged: tuple[Mapping[str, Any], ...] = ()
    dropped: tuple[Mapping[str, Any], ...] = ()
    flagged: int = 0
    counts: Mapping[str, Any] = field(default_factory=dict)
    too_small: bool = False


def activities_of(source: str | Path) -> tuple[LigandRecord, ...]:
    """读活性来源：CSV 文件，或含 ligands.csv 的配体集目录。不清洗、不去重。"""
    path = Path(source).expanduser()
    if path.is_dir():
        path = path / "ligands.csv"
    batch = read_ligand_records(path)
    return batch.records


def choose_reference(
    records: Sequence[LigandRecord],
    *,
    floor: float = DEFAULT_FLOOR,
    keep_max: int = DEFAULT_KEEP_MAX,
    pains: bool = False,
) -> ReferenceSelection:
    """从原始活性记录里选参考集。

    - 没有活性值 → dropped（``no_activity``）
    - 低于下限 → dropped（``below_floor``）
    - 同一分子（canonical SMILES 相同）只取最强那条；弱的那条进 ``merged``
      并带 ``merged_into``（指向被选中的 source_id），不消失。
    - 超出 ``keep_max`` 的 → dropped（``over_limit``）
    - PAINS 只标不删，计入 ``flagged``。
    """
    if isinstance(keep_max, bool) or not isinstance(keep_max, int) or keep_max < 1:
        raise ValueContractError(f"keep_max 必须是正整数，收到 {keep_max!r}")

    dropped: list[dict[str, Any]] = []
    merged: list[dict[str, Any]] = []
    best: dict[str, LigandRecord] = {}
    canonical: dict[str, str] = {}

    for record in records:
        if not record.ok:
            dropped.append({"source_id": record.source_id, "reason": "invalid_record",
                            "detail": record.reason})
            continue
        if record.pchembl_value is None:
            dropped.append({"source_id": record.source_id, "reason": "no_activity",
                            "detail": "没有活性值"})
            continue
        if record.pchembl_value < floor:
            dropped.append({"source_id": record.source_id, "reason": "below_floor",
                            "detail": f"{record.pchembl_value} < {floor}"})
            continue
        key = canonical.get(record.smiles)
        if key is None:
            from .curation import _rdkit  # 延迟：只有真要算 canonical 时才导入

            Chem, _ = _rdkit()
            mol = Chem.MolFromSmiles(record.smiles)
            if mol is None:
                dropped.append({"source_id": record.source_id, "reason": "invalid_smiles",
                                "detail": "SMILES 解析失败"})
                continue
            key = Chem.MolToSmiles(mol, isomericSmiles=True, canonical=True)
            canonical[record.smiles] = key
        current = best.get(key)
        if current is None:
            best[key] = record
        elif record.pchembl_value > current.pchembl_value:
            merged.append({"source_id": current.source_id, "merged_into": record.source_id,
                           "reason": "weaker_activity", "value": current.pchembl_value})
            best[key] = record
        else:
            merged.append({"source_id": record.source_id, "merged_into": current.source_id,
                           "reason": "weaker_activity", "value": record.pchembl_value})

    ordered = sorted(best.values(), key=lambda item: (-item.pchembl_value, item.id))
    kept = ordered[:keep_max]
    for record in ordered[keep_max:]:
        dropped.append({"source_id": record.source_id, "reason": "over_limit",
                        "detail": f"超出 keep_max={keep_max}"})

    flagged = 0
    if pains:
        from .curation import flag_records

        marked = flag_records(kept, pains=True)
        kept = list(marked)
        flagged = sum(1 for record in kept if any(flag.startswith("PAINS:") for flag in record.flags))

    counts = {
        "input": len(records),
        "kept": len(kept),
        "merged": len(merged),
        "dropped": len(dropped),
        "flagged": flagged,
        "pains": flagged,
        "pchembl_min": min((r.pchembl_value for r in kept), default=None),
        "pchembl_max": max((r.pchembl_value for r in kept), default=None),
    }
    return ReferenceSelection(
        records=tuple(kept),
        merged=tuple(merged),
        dropped=tuple(dropped),
        flagged=flagged,
        counts=counts,
        too_small=len(kept) < MIN_REFERENCE_SIZE,
    )
