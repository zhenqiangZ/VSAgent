from __future__ import annotations

import math


def validate_binding_ki(row: dict, pk: float, line: int) -> None:
    if not math.isfinite(pk):
        raise ValueError(f"配体表第 {line} 行 pchembl_value 非有限数")
    endpoint = (row.get("standard_type") or "").strip().lower()
    units = (row.get("standard_units") or "").strip()
    assay = (row.get("assay_type") or "").strip().upper()
    relation = (row.get("standard_relation", "=") or "").strip()
    if (endpoint, units, assay, relation) != ("ki", "nM", "B", "="):
        raise ValueError(
            f"配体表第 {line} 行不能确认为结合 Ki。要求 standard_type=Ki、"
            "standard_units=nM、assay_type=B，若有 standard_relation 须为等号。"
            "请核实原始测定，或用 chembl(action=actives, measure_types='Ki') 重新取数。"
        )


def score_page(records: list, offset: int, limit: int) -> tuple[list, dict]:
    total = len(records)
    if not 0 <= offset < total or limit <= 0:
        raise ValueError(f"offset={offset}、limit={limit} 超出可评分记录范围 0–{total - 1}")
    if len({item["id"] for item in records}) != total:
        raise ValueError("可评分记录的分子编号重复，请先按原始分子明确唯一输入。")
    end = min(total, offset + limit)
    return records[offset:end], {
        "requested": total, "offset": offset, "remaining": total - end,
        "next_offset": end if end < total else None,
    }
